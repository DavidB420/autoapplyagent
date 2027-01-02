"""Poll employer job boards from the company registry (see companies.py).

One source, many boards: each run it
  1. checks a batch of queued careers pages for an embedded/linked job board,
  2. verifies newly found boards against their public API,
  3. polls the boards that are due, keeping jobs whose title matches a search.

Board APIs used (all public, no key):
  greenhouse       boards-api.greenhouse.io/v1/boards/{token}/jobs
  lever            api.lever.co/v0/postings/{slug}
  ashby            api.ashbyhq.com/posting-api/job-board/{org}
  workday          {host}/wday/cxs/{tenant}/{site}/jobs   (careers-site JSON)
  smartrecruiters  api.smartrecruiters.com/v1/companies/{id}/postings
"""
import html
import logging
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from ..models import Company, CompanyStatus
from . import companies as registry
from .base import (ACCESS_DENIED, CHALLENGE, RATE_LIMITED, SERVER_ERROR, DiscoveredJob,
                   PoliteClient, SearchQuery, classify_response, html_to_text, parse_epoch_ms,
                   parse_iso, too_old)

log = logging.getLogger(__name__)


class BoardGone(Exception):
    """The board doesn't exist (404 etc.) - mark it dead."""


class BoardRetryLater(Exception):
    """Rate limited / server error - try again on a later run."""


class BoardChallenged(BoardRetryLater):
    """A Cloudflare bot challenge (not a rate limit). We don't try to defeat it:
    the ATS is put on cooldown and we fall back to job-alert emails."""


def _check(resp: httpx.Response):
    kind = classify_response(resp)
    if kind == CHALLENGE:
        raise BoardChallenged("Cloudflare challenge (cf-mitigated)")
    if resp.status_code in (400, 404, 410, 422):
        raise BoardGone(f"HTTP {resp.status_code}")
    if kind in (RATE_LIMITED, SERVER_ERROR) or resp.status_code >= 500:
        raise BoardRetryLater(f"HTTP {resp.status_code}")
    if kind == ACCESS_DENIED:
        raise BoardRetryLater(f"HTTP {resp.status_code} (access denied)")
    resp.raise_for_status()


def _job_in_db(job: DiscoveredJob) -> bool:
    """Already saved? Used to stop paging a board once we reach known jobs."""
    from ..db import SessionLocal
    from ..models import Job
    from sqlalchemy import select
    with SessionLocal() as db:
        return db.scalar(select(Job.id).where(Job.external_id == job.external_id)) is not None


def _company_name(c: Company) -> str:
    if c.name:
        return c.name
    board = c.board.split("/")[0]
    return board.replace("-", " ").replace("_", " ").title()


# --------------------------------------------------------------------------- #
# Per-ATS adapters: verify(c) -> name|None, jobs(c, searches) -> [DiscoveredJob],
# enrich(job) -> job
# --------------------------------------------------------------------------- #

class Greenhouse:
    def __init__(self, client: PoliteClient):
        self.client = client

    def _api(self, c_host: str | None) -> str:
        return f"https://{c_host or 'boards-api.greenhouse.io'}/v1/boards"

    async def verify(self, c: Company) -> str | None:
        resp = await self.client.get(f"{self._api(c.host)}/{c.board}")
        _check(resp)
        return resp.json().get("name")

    async def jobs(self, c: Company, searches: list[SearchQuery], is_known=None) -> list[DiscoveredJob]:
        # Without content=true: ~10x smaller. Descriptions come from enrich()
        # for matching jobs only.
        resp = await self.client.get(f"{self._api(c.host)}/{c.board}/jobs")
        _check(resp)
        return [DiscoveredJob(
            source="greenhouse", source_id=str(j["id"]), title=j.get("title") or "",
            company=j.get("company_name") or _company_name(c), url=j["absolute_url"],
            location=(j.get("location") or {}).get("name"),
            posted_at=parse_iso(j.get("first_published") or j.get("updated_at")),
            extra={"ats": "greenhouse", "detail": f"{self._api(c.host)}/{c.board}/jobs/{j['id']}"},
        ) for j in resp.json().get("jobs", [])]

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        resp = await self.client.get(job.extra["detail"])
        if resp.is_success:
            job.description = html_to_text(html.unescape(resp.json().get("content") or ""))
        return job


class Lever:
    def __init__(self, client: PoliteClient):
        self.client = client

    def _url(self, c: Company) -> str:
        return f"https://{c.host or 'api.lever.co'}/v0/postings/{c.board}"

    async def verify(self, c: Company) -> str | None:
        _check(await self.client.get(self._url(c), params={"mode": "json", "limit": 1}))
        return None

    async def jobs(self, c: Company, searches: list[SearchQuery], is_known=None) -> list[DiscoveredJob]:
        resp = await self.client.get(self._url(c), params={"mode": "json"})
        _check(resp)
        out = []
        for j in resp.json():
            cats = j.get("categories") or {}
            parts = [j.get("descriptionPlain")]
            for lst in j.get("lists") or []:
                parts += [lst.get("text"), html_to_text(lst.get("content"))]
            parts.append(j.get("additionalPlain"))
            out.append(DiscoveredJob(
                source="lever", source_id=j["id"], title=j.get("text") or "",
                company=_company_name(c), url=j["hostedUrl"], location=cats.get("location"),
                description="\n".join(p for p in parts if p) or None,
                posted_at=parse_epoch_ms(j.get("createdAt")),
                extra={"ats": "lever", "apply_url": j.get("applyUrl")},
            ))
        return out

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        return job


class Ashby:
    def __init__(self, client: PoliteClient):
        self.client = client

    def _url(self, c: Company) -> str:
        return f"https://api.ashbyhq.com/posting-api/job-board/{c.board}"

    async def verify(self, c: Company) -> str | None:
        _check(await self.client.get(self._url(c)))
        return None

    async def jobs(self, c: Company, searches: list[SearchQuery], is_known=None) -> list[DiscoveredJob]:
        resp = await self.client.get(self._url(c), params={"includeCompensation": "true"})
        _check(resp)
        return [DiscoveredJob(
            source="ashby", source_id=j["id"], title=j.get("title") or "",
            company=_company_name(c),
            url=j.get("jobUrl") or f"https://jobs.ashbyhq.com/{c.board}/{j['id']}",
            location=j.get("location"),
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
            posted_at=parse_iso(j.get("publishedAt")),
            extra={"ats": "ashby", "apply_url": j.get("applyUrl"),
                   "compensation": (j.get("compensation") or {}).get("compensationTierSummary")},
        ) for j in resp.json().get("jobs", []) if j.get("isListed") is not False]

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        return job


class Workday:
    """Workday sits behind Cloudflare, which challenges clients that send too
    many requests: keep it slow, and stop entirely when challenged."""
    PAGE = 20
    MAX_PER_SEARCH = 40   # 2 pages per search

    def __init__(self, client: PoliteClient):
        self.client = client

    @staticmethod
    def _parts(c: Company) -> tuple[str, str, str]:
        tenant, site = c.board.split("/", 1)
        return c.host, tenant, site

    def _cxs(self, c: Company) -> str:
        host, tenant, site = self._parts(c)
        return f"https://{host}/wday/cxs/{tenant}/{site}"

    def _public(self, c: Company, external_path: str) -> str:
        host, tenant, site = self._parts(c)
        if host.endswith("myworkdaysite.com"):
            return f"https://{host}/recruiting/{tenant}/{site}{external_path}"
        return f"https://{host}/{site}{external_path}"

    async def _search(self, c: Company, text: str, offset: int, limit: int):
        # retries=0: a 429 here means back off (cooldown), not retry.
        resp = await self.client.post(f"{self._cxs(c)}/jobs", retries=0, json={
            "appliedFacets": {}, "limit": limit, "offset": offset, "searchText": text})
        _check(resp)
        return resp.json()

    async def verify(self, c: Company) -> str | None:
        await self._search(c, "", 0, 1)
        return None

    def posting_job(self, c: Company, p: dict) -> DiscoveredJob | None:
        """One entry of a cxs /jobs response -> DiscoveredJob (API and browser paths)."""
        path = p.get("externalPath")
        if not path:
            return None
        req = path.rsplit("_", 1)[1] if "_" in path else path
        return DiscoveredJob(
            source="workday", source_id=f"{c.board.split('/')[0]}:{req}",
            title=p.get("title") or "", company=_company_name(c),
            url=self._public(c, path), location=p.get("locationsText"),
            extra={"ats": "workday", "detail": f"{self._cxs(c)}{path}"},
        )

    def careers_url(self, c: Company) -> str:
        host, tenant, site = self._parts(c)
        if host.endswith("myworkdaysite.com"):
            return f"https://{host}/recruiting/{tenant}/{site}"
        return f"https://{host}/{site}"

    async def jobs(self, c: Company, searches: list[SearchQuery], is_known=None) -> list[DiscoveredJob]:
        jobs: dict[str, DiscoveredJob] = {}
        # Workday has server-side search, so use it instead of listing everything.
        for s in searches:
            offset, total = 0, None
            while offset < min(s.max_results, self.MAX_PER_SEARCH):
                data = await self._search(c, s.keywords, offset, self.PAGE)
                if total is None:  # only the first page reports the real total
                    total = data.get("total", 0)
                postings = data.get("jobPostings") or []
                new_on_page = 0
                for p in postings:
                    job = self.posting_job(c, p)
                    if job:
                        jobs[job.source_id] = job
                        if is_known is None or not is_known(job):
                            new_on_page += 1
                offset += self.PAGE
                # Workday's empty-search listing is newest-first: once a whole
                # page is already saved, the rest are older and known too, so
                # stop paging this board. (Only safe for the no-keyword listing;
                # keyword search is relevance-ordered.) This cuts request volume
                # on steady-state runs, which keeps us under Cloudflare's radar.
                if not postings or offset >= total:
                    break
                if is_known is not None and not s.keywords and new_on_page == 0:
                    break
        return list(jobs.values())

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        if registry.cooldown_until("workday"):
            return job  # keep the listing; the description can come later
        resp = await self.client.get(job.extra["detail"], retries=0,
                                     headers={"Accept": "application/json"})
        if resp.status_code == 429:
            registry.start_cooldown("workday")
            return job
        if resp.is_success:
            info = resp.json().get("jobPostingInfo") or {}
            job.description = html_to_text(info.get("jobDescription")) or job.description
            job.location = info.get("location") or job.location
            job.posted_at = parse_iso(info.get("startDate")) or job.posted_at
        return job


class SmartRecruiters:
    PAGE = 100

    def __init__(self, client: PoliteClient):
        self.client = client

    def _url(self, c: Company) -> str:
        return f"https://api.smartrecruiters.com/v1/companies/{c.board}/postings"

    async def verify(self, c: Company) -> str | None:
        resp = await self.client.get(self._url(c), params={"limit": 1})
        _check(resp)
        data = resp.json()
        if not data.get("totalFound"):
            # Unknown company IDs return 200 with no jobs, so an empty board
            # at verification time is treated as not found.
            raise BoardGone("no postings / unknown company id")
        content = data.get("content") or [{}]
        return (content[0].get("company") or {}).get("name")

    async def jobs(self, c: Company, searches: list[SearchQuery], is_known=None) -> list[DiscoveredJob]:
        jobs: dict[str, DiscoveredJob] = {}
        for s in searches:
            resp = await self.client.get(self._url(c), params={"q": s.keywords, "limit": self.PAGE})
            _check(resp)
            for j in resp.json().get("content", []):
                loc = j.get("location") or {}
                location = ", ".join(p for p in (loc.get("city"), loc.get("region"), loc.get("country")) if p)
                if loc.get("remote"):
                    location = f"{location} (Remote)" if location else "Remote"
                jobs[str(j["id"])] = DiscoveredJob(
                    source="smartrecruiters", source_id=str(j["id"]), title=j.get("name") or "",
                    company=(j.get("company") or {}).get("name") or _company_name(c),
                    url=f"https://jobs.smartrecruiters.com/{c.board}/{j['id']}",
                    location=location or None, posted_at=parse_iso(j.get("releasedDate")),
                    extra={"ats": "smartrecruiters", "detail": j.get("ref")},
                )
        return list(jobs.values())

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        if not job.extra.get("detail"):
            return job
        resp = await self.client.get(job.extra["detail"])
        if resp.is_success:
            sections = (resp.json().get("jobAd") or {}).get("sections") or {}
            texts = [html_to_text((s or {}).get("text")) for s in sections.values()]
            job.description = "\n\n".join(t for t in texts if t) or job.description
        return job


ADAPTERS = {"greenhouse": Greenhouse, "lever": Lever, "ashby": Ashby,
            "workday": Workday, "smartrecruiters": SmartRecruiters}


# --------------------------------------------------------------------------- #
# Careers pages -> boards
# --------------------------------------------------------------------------- #

_CAREERS_LINK_WORDS = ("career", "jobs", "join-us", "join us", "work-with-us", "openings", "hiring")


async def resolve_careers_page(client: PoliteClient, url: str, name: str | None = None):
    """Fetch a company site and look for a job board it embeds or links to.
    Follows at most one same-site "careers"/"jobs" link."""
    try:
        resp = await client.get(url, retries=1)
    except httpx.HTTPError:
        return []
    if not resp.is_success or "html" not in resp.headers.get("content-type", ""):
        return []
    refs = registry.find_board_refs(resp.text, name)
    if refs:
        return refs
    site = urlparse(str(resp.url)).hostname or ""
    soup = BeautifulSoup(resp.text, "html.parser")
    for a in soup.find_all("a", href=True):
        target = urljoin(str(resp.url), a["href"])
        label = f"{a.get_text(' ')} {a['href']}".lower()
        same_site = (urlparse(target).hostname or "").removeprefix("www.").endswith(site.removeprefix("www."))
        if target != str(resp.url) and any(w in label for w in _CAREERS_LINK_WORDS):
            direct = registry.board_from_url(target, name)
            if direct:
                return [direct]
            if same_site:
                try:
                    page = await client.get(target, retries=1)
                except httpx.HTTPError:
                    return []
                return registry.find_board_refs(page.text, name) if page.is_success else []
    return []


# --------------------------------------------------------------------------- #
# The discovery source
# --------------------------------------------------------------------------- #

class CompanyBoardsSource:
    """options: {"max_boards_per_run": 200, "verify_per_run": 100,
                 "careers_pages_per_run": 30, "max_enrich": 300}"""
    name = "company_boards"
    needs_enrich = True
    _seed_loaded = False

    def __init__(self, client: PoliteClient, searches: list[SearchQuery], options: dict):
        self.client = client
        self.searches = searches
        self.max_boards = int(options.get("max_boards_per_run", 200))
        # Per-ATS caps on boards polled per run (Workday is rate limited hard).
        self.per_ats_budget = {"workday": int(options.get("max_workday_boards_per_run", 20))}
        self.verify_per_run = int(options.get("verify_per_run", 100))
        self.careers_per_run = int(options.get("careers_pages_per_run", 30))
        self.max_enrich = int(options.get("max_enrich", 300))
        # Browser fallback: when httpx hits a Cloudflare challenge on Workday,
        # retry a few boards through a real headless browser (no stealth).
        self.workday_browser_fallback = bool(options.get("workday_browser_fallback", True))
        self.workday_browser_max = int(options.get("workday_browser_max", 6))
        self.adapters = {k: cls(client) for k, cls in ADAPTERS.items()}
        self.stats: dict[str, int] = {}

    def _matches(self, job: DiscoveredJob) -> bool:
        return any(s.matches(job.title) and not too_old(job.posted_at, s.posted_within_days)
                   for s in self.searches)

    def _paused(self, ats: str) -> bool:
        return registry.cooldown_until(ats) is not None

    def _rate_limited(self, ats: str, exc: Exception) -> bool:
        """A 429 or a Cloudflare challenge trips a cooldown for that whole ATS
        (e.g. all Workday sites share one Cloudflare edge per client)."""
        if isinstance(exc, BoardChallenged) or (isinstance(exc, BoardRetryLater) and "429" in str(exc)):
            registry.start_cooldown(ats)
            return True
        return False

    async def fetch(self) -> list[DiscoveredJob]:
        if not CompanyBoardsSource._seed_loaded:
            registry.load_seed()
            registry.revive_dead("workday", "fix:revive-rate-limited-workday-v1")
            CompanyBoardsSource._seed_loaded = True
        await self._resolve_careers_pages()
        # ATSes that challenged httpx this run (while verifying or polling).
        http_challenged = await self._verify_pending()

        out: list[DiscoveredJob] = []
        polled = 0
        used: dict[str, int] = {}
        browser_queue: list[Company] = []       # Workday boards to retry via browser
        # Fetch extra rows so per-ATS budgets don't leave the run short.
        for c in registry.due(self.max_boards * 3):
            if polled >= self.max_boards:
                break
            adapter = self.adapters.get(c.ats)
            if not adapter or self._paused(c.ats):
                continue
            if used.get(c.ats, 0) >= self.per_ats_budget.get(c.ats, self.max_boards):
                continue
            # Once httpx is challenged for an ATS, stop hammering it: route the
            # rest straight to the browser fallback instead of more 429s.
            if c.ats in http_challenged:
                self._queue_for_browser(c, browser_queue)
                continue
            used[c.ats] = used.get(c.ats, 0) + 1
            try:
                jobs = await adapter.jobs(c, self.searches, is_known=_job_in_db)
            except BoardChallenged as exc:
                http_challenged.add(c.ats)
                registry.record_poll(c.id, error=str(exc), retry_later=True)
                self._queue_for_browser(c, browser_queue)
                continue
            except BoardGone as exc:
                registry.record_poll(c.id, error=str(exc))
                continue
            except (BoardRetryLater, httpx.HTTPError, ValueError) as exc:
                limited = self._rate_limited(c.ats, exc)
                registry.record_poll(c.id, error=f"{type(exc).__name__}: {exc}",
                                     retry_later=limited or isinstance(exc, BoardRetryLater))
                continue
            registry.clear_cooldown(c.ats)
            matched = [j for j in jobs if self._matches(j)]
            registry.record_poll(c.id, job_count=len(jobs), matched=len(matched))
            out.extend(matched)
            polled += 1

        # No board to try in the browser (none due, or not eligible): back off.
        for ats in http_challenged - {c.ats for c in browser_queue}:
            registry.start_cooldown(ats)
        if browser_queue:
            out += await self._browser_fallback(browser_queue)
            polled += len(browser_queue)
        self.stats["boards_polled"] = polled
        self.stats["paused"] = sorted(a for a in ADAPTERS if self._paused(a))
        log.info("company boards: polled %d boards, %d matching jobs", polled, len(out))
        return out

    def _queue_for_browser(self, c: Company, queue: list[Company]):
        # Only Workday is browser-eligible, and only up to the per-run cap.
        if (self.workday_browser_fallback and c.ats == "workday"
                and len(queue) < self.workday_browser_max):
            queue.append(c)

    async def _browser_fallback(self, boards: list[Company]) -> list[DiscoveredJob]:
        """Retry challenged Workday boards through a real headless browser. If
        the browser is challenged too, put the ATS on cooldown (fall back to
        job-alert emails). This uses an UNMODIFIED browser - no stealth."""
        from .check import browse_workday, workday_browser  # here to avoid a cycle

        out: list[DiscoveredJob] = []
        any_ok = False
        try:
            async with workday_browser() as browser:
                for c in boards:
                    adapter = self.adapters[c.ats]
                    try:
                        jobs, status = await browse_workday(browser, adapter, c, self.searches)
                    except Exception as exc:
                        log.warning("browser fallback error on %s: %s", c.board, exc)
                        registry.record_poll(c.id, error=f"browser: {exc}", retry_later=True)
                        continue
                    if status == "challenged":
                        registry.record_poll(c.id, error="browser: challenged", retry_later=True)
                        continue
                    any_ok = True
                    for j in jobs:
                        j.extra["via"] = "browser"  # skip httpx enrich for these
                    matched = [j for j in jobs if self._matches(j)]
                    registry.record_poll(c.id, job_count=len(jobs), matched=len(matched))
                    out.extend(matched)
        except Exception as exc:  # no browser available (e.g. not installed)
            log.warning("browser fallback unavailable: %s", exc)
            registry.start_cooldown("workday")
            return out

        self.stats["workday_browser_boards"] = len(boards)
        self.stats["workday_browser_ok"] = int(any_ok)
        if any_ok:
            registry.clear_cooldown("workday")  # browser works: don't escalate
        else:
            # The browser was challenged on every board too: back off the ATS.
            registry.start_cooldown("workday")
        return out

    async def _verify_pending(self) -> set[str]:
        """Returns the ATSes that served a challenge. They aren't paused here, so
        fetch() can still try their due boards in the browser first."""
        verified = 0
        challenged: set[str] = set()
        for c in registry.pending(limit=self.verify_per_run):
            if c.ats in challenged or self._paused(c.ats):
                continue
            try:
                name = await self.adapters[c.ats].verify(c)
                registry.mark(c.id, CompanyStatus.ACTIVE, name)
                verified += 1
            except BoardGone:
                registry.mark(c.id, CompanyStatus.DEAD)
            except BoardChallenged as exc:
                challenged.add(c.ats)
                log.debug("verify %s/%s challenged: %s", c.ats, c.board, exc)
            except (BoardRetryLater, httpx.HTTPError) as exc:
                self._rate_limited(c.ats, exc)
                log.debug("verify %s/%s later: %s", c.ats, c.board, exc)
        self.stats["boards_verified"] = verified
        return challenged

    async def _resolve_careers_pages(self):
        found = 0
        for c in registry.pending(ats="careers_page", limit=self.careers_per_run):
            refs = await resolve_careers_page(self.client, c.careers_url, c.name)
            ref = registry.best_ref(refs)
            if ref:
                found += registry.add_refs(
                    [registry.BoardRef(ref.ats, ref.board, ref.host, c.name, c.careers_url)],
                    "careers_page")
            registry.mark(c.id, CompanyStatus.RESOLVED)
        self.stats["careers_pages_new_boards"] = found

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        # Don't spend httpx enrich calls on Workday when it's challenging us
        # (they'd all be challenged too). The listing is enough; the full
        # description can be fetched later when access works.
        if job.extra.get("ats") == "workday" and (job.extra.get("via") == "browser"
                                                   or registry.cooldown_until("workday")):
            return job
        return await self.adapters[job.extra["ats"]].enrich(job)
