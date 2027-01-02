import json
from datetime import timedelta

import httpx
import pytest

from app.config import settings
from app.db import SessionLocal
from app.discovery import companies as registry
from app.discovery.base import DiscoveredJob, PoliteClient, SearchQuery
from app.discovery.company_boards import CompanyBoardsSource, resolve_careers_page
from app.discovery.hn import HNWhosHiringSource, parse_post
from app.models import Company, CompanyStatus

SE = SearchQuery(keywords="software engineer")


def mock_client(handler) -> PoliteClient:
    return PoliteClient(min_delay=0, transport=httpx.MockTransport(handler))


# --------------------------- board_from_url ------------------------------- #

@pytest.mark.parametrize("url,expected", [
    ("https://boards.greenhouse.io/stripe/jobs/123", ("greenhouse", "stripe", None)),
    ("https://job-boards.greenhouse.io/Anthropic", ("greenhouse", "anthropic", None)),
    ("https://job-boards.eu.greenhouse.io/acme/jobs/1", ("greenhouse", "acme", None)),
    ("https://boards.greenhouse.io/embed/job_board?for=figma&b=x", ("greenhouse", "figma", None)),
    ("https://jobs.lever.co/palantir/0f1e2d3c-4b5a", ("lever", "palantir", None)),
    ("https://jobs.eu.lever.co/acme", ("lever", "acme", "api.eu.lever.co")),
    ("https://jobs.ashbyhq.com/openai/abc", ("ashby", "openai", None)),
    ("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/X_JR1",
     ("workday", "nvidia/NVIDIAExternalCareerSite", "nvidia.wd5.myworkdayjobs.com")),
    ("https://walmart.wd5.myworkdayjobs.com/WalmartExternal",
     ("workday", "walmart/WalmartExternal", "walmart.wd5.myworkdayjobs.com")),
    ("https://wd3.myworkdaysite.com/recruiting/Acme/Careers/job/1",
     ("workday", "acme/Careers", "wd3.myworkdaysite.com")),
    ("https://jobs.smartrecruiters.com/BoschGroup/7439", ("smartrecruiters", "BoschGroup", None)),
    ("https://career5.successfactors.eu/careers?company=SAP", ("successfactors", "career5.successfactors.eu/SAP", "career5.successfactors.eu")),
    ("https://boards.greenhouse.io/embed/job_app", None),
    ("https://example.com/careers", None),
])
def test_board_from_url(url, expected):
    ref = registry.board_from_url(url)
    assert (ref and (ref.ats, ref.board, ref.host)) == (expected or None)


def test_find_board_refs_in_page_scripts_and_iframes():
    page = """<iframe src="https://boards.greenhouse.io/embed/job_board?for=acme"></iframe>
              <script>window.x = {"url":"https:\\/\\/jobs.lever.co\\/acme\\/"}</script>"""
    assert {r.key for r in registry.find_board_refs(page)} == {("greenhouse", "acme"), ("lever", "acme")}


# ------------------------------ registry ---------------------------------- #

def test_registry_add_dedupes_and_marks_unsupported(fresh_db):
    refs = [registry.board_from_url("https://jobs.lever.co/acme"),
            registry.board_from_url("https://jobs.lever.co/acme/123"),
            registry.board_from_url("https://acme.taleo.net/careersection/2/jobsearch.ftl")]
    assert registry.add_refs(refs, "test") == 2
    assert registry.add_refs(refs, "test") == 0
    assert registry.stats() == {"lever": {"unverified": 1}, "taleo": {"unsupported": 1}}


def test_record_poll_backs_off_and_kills(fresh_db):
    registry.add_refs([registry.BoardRef("lever", "acme")], "test")
    cid = registry.pending()[0].id
    registry.mark(cid, CompanyStatus.ACTIVE)
    assert [c.id for c in registry.due(10)] == [cid]

    registry.record_poll(cid, job_count=5, matched=0)
    registry.record_poll(cid, job_count=5, matched=0)
    with SessionLocal() as db:
        c = db.get(Company, cid)
        wait = c.next_check_at - c.last_checked_at
    assert wait == timedelta(minutes=settings.discovery_interval_minutes) * 4
    assert registry.due(10) == []

    for _ in range(registry.MAX_FAILURES):
        registry.record_poll(cid, error="HTTP 500")
    with SessionLocal() as db:
        assert db.get(Company, cid).status == CompanyStatus.DEAD.value


# --------------------------- careers pages -------------------------------- #

async def test_resolve_careers_page_follows_one_careers_link():
    def handler(req):
        if req.url.path == "/":
            return httpx.Response(200, html='<a href="/about">About</a><a href="/careers">Careers</a>')
        if req.url.path == "/careers":
            return httpx.Response(200, html='<a href="https://jobs.ashbyhq.com/acme">Open roles</a>')
        return httpx.Response(404)
    refs = await resolve_careers_page(mock_client(handler), "https://acme.com/", "Acme")
    assert [(r.ats, r.board, r.name) for r in refs] == [("ashby", "acme", "Acme")]


# ------------------------- company boards source --------------------------- #

def board_api(req: httpx.Request) -> httpx.Response:
    host, path = req.url.host, req.url.path
    if host == "boards-api.greenhouse.io":
        if path == "/v1/boards/acme":
            return httpx.Response(200, json={"name": "Acme Inc"})
        if path == "/v1/boards/acme/jobs":
            return httpx.Response(200, json={"jobs": [
                {"id": 1, "title": "Senior Software Engineer",
                 "absolute_url": "https://boards.greenhouse.io/acme/jobs/1", "location": {"name": "Remote"}},
                {"id": 2, "title": "Account Executive",
                 "absolute_url": "https://boards.greenhouse.io/acme/jobs/2", "location": {"name": "NYC"}},
            ]})
        if path == "/v1/boards/acme/jobs/1":
            return httpx.Response(200, json={"content": "&lt;p&gt;Build things&lt;/p&gt;"})
        return httpx.Response(404, json={"error": "Job board not found"})
    if host == "nvidia.wd5.myworkdayjobs.com":
        if req.method == "POST":
            body = json.loads(req.content)
            postings = [] if body["offset"] else [{
                "title": "Software Engineer, CUDA",
                "externalPath": "/job/US-CA/Software-Engineer--CUDA_JR777", "locationsText": "US, CA"}]
            return httpx.Response(200, json={"total": 1, "jobPostings": postings})
        return httpx.Response(200, json={"jobPostingInfo": {"jobDescription": "<p>GPUs</p>"}})
    return httpx.Response(404)


async def test_company_boards_verify_poll_enrich(fresh_db, monkeypatch):
    monkeypatch.setattr(registry, "SEED_PATH", registry.SEED_PATH.with_name("does-not-exist.json"))
    registry.add_from_urls([
        "https://boards.greenhouse.io/acme/jobs/9",
        "https://boards.greenhouse.io/ghost",
        "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
    ])
    src = CompanyBoardsSource(mock_client(board_api), [SE], {})
    jobs = await src.fetch()

    assert sorted(j.title for j in jobs) == ["Senior Software Engineer", "Software Engineer, CUDA"]
    assert src.stats["boards_verified"] == 2 and src.stats["boards_polled"] == 2
    assert registry.stats() == {"greenhouse": {"active": 1, "dead": 1}, "workday": {"active": 1}}

    gh = next(j for j in jobs if j.source == "greenhouse")
    assert gh.company == "Acme Inc" and gh.external_id == "greenhouse:1"
    assert (await src.enrich(gh)).description == "Build things"
    wd = next(j for j in jobs if j.source == "workday")
    assert wd.url == "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/US-CA/Software-Engineer--CUDA_JR777"
    assert wd.external_id == "workday:nvidia:JR777"
    assert (await src.enrich(wd)).description == "GPUs"

    # Polled boards aren't due again until their next check.
    assert await src.fetch() == []


# --------------------------------- HN -------------------------------------- #

HN_POSTS = [
    {"id": 101, "created_at": "2026-12-01T16:00:00Z",
     "text": 'Acme (YC W22) | Senior Software Engineer | REMOTE (US) | Full-time<p>Python, Go. '
             'Apply: <a href="https:&#x2F;&#x2F;jobs.ashbyhq.com&#x2F;acme">jobs.ashbyhq.com/acme</a>'},
    {"id": 102, "created_at": "2026-12-01T16:05:00Z",
     "text": 'Globex | Account Manager | NYC | Onsite<p>Sales role. '
             '<a href="https:&#x2F;&#x2F;globex.example&#x2F;careers">globex.example/careers</a>'},
    {"id": 103, "created_at": "2026-12-01T16:06:00Z", "text": "Not a job post, just a question."},
]


def test_parse_post():
    info = parse_post(HN_POSTS[0])
    assert (info["company"], info["title"], info["location"]) == ("Acme", "Senior Software Engineer", "REMOTE (US)")
    assert info["links"] == ["https://jobs.ashbyhq.com/acme"]
    assert parse_post(HN_POSTS[2]) is None


async def test_hn_source_jobs_and_harvest(fresh_db):
    def handler(req):
        if req.url.path == "/api/v1/search_by_date":
            return httpx.Response(200, json={"hits": [
                {"objectID": "900", "title": "Ask HN: Who is hiring? (December 2026)"},
                {"objectID": "899", "title": "Ask HN: Who wants to be hired? (December 2026)"},
                {"objectID": "800", "title": "Ask HN: Who is hiring? (November 2026)"},
            ]})
        if req.url.path == "/api/v1/items/900":
            return httpx.Response(200, json={"children": HN_POSTS})
        if req.url.path == "/api/v1/items/800":
            return httpx.Response(200, json={"children": [
                {"id": 50, "text": 'Initech | Backend Engineer | Remote<p><a href="https://jobs.lever.co/initech">x</a>'}]})
        return httpx.Response(404)

    src = HNWhosHiringSource(mock_client(handler), [SE], {"backfill_months": 2})
    jobs = await src.fetch()
    assert [(j.company, j.url) for j in jobs] == [("Acme", "https://jobs.ashbyhq.com/acme")]
    assert src.stats == {"threads": 2, "new_boards": 2, "new_careers_pages": 1}
    assert registry.stats() == {"ashby": {"unverified": 1}, "lever": {"unverified": 1},
                                "careers_page": {"unverified": 1}}
    # The November thread is harvested once; only the current thread is re-read.
    await src.fetch()
    assert registry.state_get("hn:harvested:800") and not registry.state_get("hn:harvested:900")


def test_shipped_seed_file_is_valid():
    entries = json.loads(registry.SEED_PATH.read_text(encoding="utf-8"))
    keys = [(e["ats"], e["board"]) for e in entries]
    assert len(keys) == len(set(keys)), "duplicate seed entries"
    for e in entries:
        assert e["ats"] and e["board"] and e.get("name"), e
        if e["ats"] == "workday":
            assert e["host"].endswith((".myworkdayjobs.com", ".myworkdaysite.com")) and "/" in e["board"], e


async def test_workday_challenge_pauses_workday_without_killing_boards(fresh_db, monkeypatch):
    monkeypatch.setattr(registry, "SEED_PATH", registry.SEED_PATH.with_name("does-not-exist.json"))
    registry.add_from_urls([
        "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
        "https://adobe.wd5.myworkdayjobs.com/external_experienced",
        "https://boards.greenhouse.io/acme",
    ])
    for c in registry.pending():
        registry.mark(c.id, CompanyStatus.ACTIVE)
    calls = []

    def handler(req):
        calls.append(req.url.host)
        if req.url.host.endswith("myworkdayjobs.com"):
            return httpx.Response(429, headers={"cf-mitigated": "challenge"}, text="<html>challenge</html>")
        return board_api(req)

    src = CompanyBoardsSource(mock_client(handler), [SE], {})
    for _ in range(registry.MAX_FAILURES + 1):
        await src.fetch()
        with SessionLocal() as db:
            for c in db.query(Company).filter(Company.ats == "workday"):
                c.next_check_at = None  # force "due" again
            db.commit()

    # Only ONE Workday request in total: the first challenge paused all Workday sites.
    assert sum(h.endswith("myworkdayjobs.com") for h in calls) == 1
    assert registry.cooldown_until("workday") is not None
    assert src.stats["paused"] == ["workday"]
    # Rate limiting never counts as a board failure.
    assert registry.stats()["workday"] == {"active": 2}
    # Other ATSes keep working.
    assert "boards-api.greenhouse.io" in calls


def test_revive_wrongly_dead_workday_boards_once(fresh_db):
    registry.add_refs([registry.BoardRef("workday", "bmo/External", "bmo.wd3.myworkdayjobs.com")], "seed")
    cid = registry.pending()[0].id
    registry.mark(cid, CompanyStatus.DEAD)
    assert registry.revive_dead("workday", "fix:test") == 1
    assert registry.stats()["workday"] == {"unverified": 1}
    registry.mark(cid, CompanyStatus.DEAD)
    assert registry.revive_dead("workday", "fix:test") == 0  # one-time only


# --- response classification & Workday request hardening -------------------- #

import app.discovery.base as base
from app.discovery.company_boards import BoardChallenged, BoardGone, BoardRetryLater, Workday, _check


def _resp(status, headers=None, text="", ctype="application/json"):
    h = {"content-type": ctype, **(headers or {})}
    return httpx.Response(status, headers=h, text=text)


def test_classify_response_distinguishes_challenge_from_rate_limit():
    assert base.classify_response(_resp(200)) == base.SUCCESS
    assert base.classify_response(_resp(429)) == base.RATE_LIMITED
    # A 429 carrying the Cloudflare marker is a challenge, not a rate limit.
    assert base.classify_response(_resp(429, {"cf-mitigated": "challenge"})) == base.CHALLENGE
    # A 403 challenge HTML page served by Cloudflare.
    cf = _resp(403, {"server": "cloudflare"}, "<html>cf-chl-bypass just a moment</html>", "text/html")
    assert base.classify_response(cf) == base.CHALLENGE
    # A plain 403 from a normal server is access-denied, not a challenge.
    assert base.classify_response(_resp(403)) == base.ACCESS_DENIED
    assert base.classify_response(_resp(503)) == base.SERVER_ERROR


def test_check_raises_board_challenged_for_cloudflare():
    with pytest.raises(BoardChallenged):
        _check(_resp(429, {"cf-mitigated": "challenge"}))
    with pytest.raises(BoardRetryLater):
        _check(_resp(429))
    with pytest.raises(BoardGone):
        _check(_resp(404))


async def test_workday_stops_paging_once_jobs_are_known(fresh_db):
    # Two full pages (20 each). All of page 1 is "known"; paging must stop so
    # page 2 is never requested.
    page1 = {"total": 40, "jobPostings": [
        {"title": f"Engineer {i}", "externalPath": f"/job/x/E_{i}"} for i in range(20)]}
    calls = []

    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(200, json=page1)  # same page; page-2 call would differ

    registry.add_refs([registry.BoardRef("workday", "acme/Careers", "acme.wd1.myworkdayjobs.com")], "test")
    with SessionLocal() as db:
        c = db.query(Company).filter(Company.ats == "workday").one()
        c.status = CompanyStatus.ACTIVE.value
        db.commit()
        c = db.query(Company).filter(Company.ats == "workday").one()
    wd = Workday(mock_client(handler))
    # Empty-keyword search + everything known -> only the first page is fetched.
    jobs = await wd.jobs(c, [SearchQuery(keywords="")], is_known=lambda j: True)
    assert len(calls) == 1 and len(jobs) == 20


# --- browser fallback when httpx is Cloudflare-challenged ------------------- #

import contextlib


@contextlib.asynccontextmanager
async def _fake_workday_browser():
    yield object()  # a stand-in "browser"; fake_browse ignores it


def _setup_two_workday_boards():
    registry.add_refs([
        registry.BoardRef("workday", "adobe/external", "adobe.wd5.myworkdayjobs.com"),
        registry.BoardRef("workday", "bmo/External", "bmo.wd3.myworkdayjobs.com"),
    ], "test")
    with SessionLocal() as db:
        for c in db.query(Company).filter(Company.ats == "workday"):
            c.status = CompanyStatus.ACTIVE.value
        db.commit()


async def test_browser_fallback_runs_when_httpx_is_challenged(fresh_db, monkeypatch):
    _setup_two_workday_boards()
    # httpx always challenged; other hosts 404 (none here).
    def handler(req):
        return httpx.Response(429, headers={"cf-mitigated": "challenge"})

    seen = []
    async def fake_browse(browser, adapter, c, searches):
        seen.append(c.board)
        job = DiscoveredJob(source="workday", source_id=f"{c.board}:1",
                            title="Software Engineer", company=c.name or c.board,
                            url=f"https://x/{c.board}", extra={"ats": "workday"})
        return [job], "ok"

    import app.discovery.check as check_mod
    monkeypatch.setattr(check_mod, "browse_workday", fake_browse)
    monkeypatch.setattr(check_mod, "workday_browser", _fake_workday_browser)

    src = CompanyBoardsSource(mock_client(handler), [SE], {})
    jobs = await src.fetch()
    # httpx got challenged, so BOTH boards were retried via the browser.
    assert sorted(seen) == ["adobe/external", "bmo/External"]
    assert len(jobs) == 2
    # Browser worked -> Workday is NOT put on cooldown.
    assert registry.cooldown_until("workday") is None
    # Browser-sourced jobs skip httpx enrich.
    enriched = await src.enrich(jobs[0])
    assert enriched is jobs[0]


async def test_browser_fallback_challenged_too_starts_cooldown(fresh_db, monkeypatch):
    _setup_two_workday_boards()
    def handler(req):
        return httpx.Response(429, headers={"cf-mitigated": "challenge"})

    async def fake_browse(browser, adapter, c, searches):
        return [], "challenged"

    import app.discovery.check as check_mod
    monkeypatch.setattr(check_mod, "browse_workday", fake_browse)
    monkeypatch.setattr(check_mod, "workday_browser", _fake_workday_browser)

    src = CompanyBoardsSource(mock_client(handler), [SE], {})
    jobs = await src.fetch()
    assert jobs == []
    # Browser challenged on every board too -> cooldown, and no board retired.
    assert registry.cooldown_until("workday") is not None
    assert registry.stats()["workday"] == {"active": 2}


async def test_challenge_while_verifying_still_tries_browser(fresh_db, monkeypatch):
    monkeypatch.setattr(registry, "SEED_PATH", registry.SEED_PATH.with_name("does-not-exist.json"))
    _setup_two_workday_boards()
    registry.add_refs([  # two new, unverified boards
        registry.BoardRef("workday", "nvidia/Site", "nvidia.wd5.myworkdayjobs.com"),
        registry.BoardRef("workday", "visa/Site", "visa.wd5.myworkdayjobs.com"),
    ], "test")
    calls, seen = [], []

    def handler(req):
        calls.append(req.url.host)
        return httpx.Response(429, headers={"cf-mitigated": "challenge"})

    async def fake_browse(browser, adapter, c, searches):
        seen.append(c.board)
        return [], "ok"

    import app.discovery.check as check_mod
    monkeypatch.setattr(check_mod, "browse_workday", fake_browse)
    monkeypatch.setattr(check_mod, "workday_browser", _fake_workday_browser)

    await CompanyBoardsSource(mock_client(handler), [SE], {}).fetch()
    assert sorted(seen) == ["adobe/external", "bmo/External"]
    assert len(calls) == 1  # no more plain HTTP after the first challenge
    assert registry.cooldown_until("workday") is None
    assert registry.stats()["workday"] == {"active": 2, "unverified": 2}


@pytest.mark.parametrize("due_boards,options", [(False, {}), (True, {"workday_browser_fallback": False})])
async def test_challenge_while_verifying_pauses_without_browser_work(fresh_db, monkeypatch, due_boards, options):
    monkeypatch.setattr(registry, "SEED_PATH", registry.SEED_PATH.with_name("does-not-exist.json"))
    if due_boards:
        _setup_two_workday_boards()
    registry.add_refs([registry.BoardRef("workday", "nvidia/Site", "nvidia.wd5.myworkdayjobs.com")], "test")
    client = mock_client(lambda req: httpx.Response(429, headers={"cf-mitigated": "challenge"}))
    await CompanyBoardsSource(client, [SE], options).fetch()
    assert registry.cooldown_until("workday") is not None
    assert registry.cooldown_trips("workday") == 1
