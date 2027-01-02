import json

import httpx
import pytest

from app.config import settings
from app.discovery.aggregators import IndeedSource, LinkedInSource
from app.discovery.base import PoliteClient, SearchQuery, SourceDisabled
from app.discovery.boards import AdzunaSource, RemoteOKSource, RemotiveSource
from app.discovery.service import DiscoveryService
from app.discovery.urls import canonical_job_id, detect_ats, normalize_url, parse_workday_url

WD_URL = ("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/"
          "US-CA-Santa-Clara/Senior-Software-Engineer_JR1990001?source=LinkedIn&utm_medium=x")


SE = SearchQuery(keywords="software engineer")


def mock_client(handler) -> PoliteClient:
    return PoliteClient(min_delay=0, transport=httpx.MockTransport(handler))


# ----------------------------- URL helpers -------------------------------- #

def test_normalize_strips_tracking_keeps_ids():
    assert normalize_url(WD_URL).endswith("Senior-Software-Engineer_JR1990001")
    assert "gh_jid=123" in normalize_url("https://acme.com/careers?gh_jid=123&utm_source=li")


def test_parse_workday_url():
    wd = parse_workday_url(WD_URL)
    assert wd.tenant == "nvidia"
    assert wd.site == "NVIDIAExternalCareerSite"
    assert wd.req_id == "JR1990001"
    assert wd.cxs_detail_url == (
        "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite"
        "/job/US-CA-Santa-Clara/Senior-Software-Engineer_JR1990001")
    assert wd.apply_url.endswith("_JR1990001/apply")


@pytest.mark.parametrize("url,ats,cid", [
    ("https://boards.greenhouse.io/stripe/jobs/5551234", "greenhouse", "greenhouse:5551234"),
    ("https://stripe.com/jobs?gh_jid=5551234", "greenhouse", "greenhouse:5551234"),
    ("https://jobs.lever.co/palantir/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b", "lever",
     "lever:0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"),
    ("https://jobs.ashbyhq.com/openai/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b", "ashby",
     "ashby:0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"),
    (WD_URL, "workday", "workday:nvidia:JR1990001"),
    ("https://adobe.wd5.myworkdayjobs.com/en-US/external_experienced/details/Sr-Software-Development-Engineer_R173872",
     "workday", "workday:adobe:R173872"),
    ("https://www.linkedin.com/jobs/view/123", "linkedin", None),
])
def test_detect_and_canonical(url, ats, cid):
    assert detect_ats(url) == ats
    assert canonical_job_id(url) == cid


# ------------------------ Aggregators (gated) ----------------------------- #

def test_aggregators_disabled_by_default(monkeypatch):
    from app.config import Settings
    assert Settings.model_fields["linkedin_enabled"].default is False
    assert Settings.model_fields["indeed_enabled"].default is False
    monkeypatch.setattr(settings, "linkedin_enabled", False)
    monkeypatch.setattr(settings, "indeed_enabled", False)
    with pytest.raises(SourceDisabled):
        LinkedInSource(mock_client(lambda r: httpx.Response(200)), [SE], {})
    with pytest.raises(SourceDisabled):
        IndeedSource(mock_client(lambda r: httpx.Response(200)), [SE], {})


LINKEDIN_SEARCH_HTML = """
<li><div class="base-card" data-entity-urn="urn:li:jobPosting:4012345678">
  <a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/x-4012345678?trk=abc"></a>
  <h3 class="base-search-card__title"> Software Engineer </h3>
  <h4 class="base-search-card__subtitle"><a>NVIDIA</a></h4>
  <span class="job-search-card__location">Santa Clara, CA</span>
  <time datetime="2026-11-27">1 day ago</time>
</div></li>
"""

LINKEDIN_DETAIL_HTML = """
<div class="show-more-less-html__markup"><p>Write <b>fast</b> code.</p></div>
<code id="applyUrl" style="display: none"><!--"https://www.linkedin.com/jobs/view/externalApply/4012345678?url=https%3A%2F%2Fnvidia%2Ewd5%2Emyworkdayjobs%2Ecom%2Fen-US%2FNVIDIAExternalCareerSite%2Fjob%2FUS-CA-Santa-Clara%2FSoftware-Engineer_JR1990002%3Fsource%3Djb-linkedin&amp;urlHash=AbCd"--></code>
"""


def test_linkedin_parsers():
    jobs = LinkedInSource.parse_search(LINKEDIN_SEARCH_HTML)
    assert len(jobs) == 1
    assert (jobs[0].source_id, jobs[0].title, jobs[0].company) == ("4012345678", "Software Engineer", "NVIDIA")

    desc, apply_url = LinkedInSource.parse_detail(LINKEDIN_DETAIL_HTML)
    assert desc == "Write\nfast\ncode."
    assert apply_url.startswith("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/")
    assert canonical_job_id(apply_url) == "workday:nvidia:JR1990002"

    desc, apply_url = LinkedInSource.parse_detail('<div class="description__text">Easy</div>')
    assert apply_url is None  # Easy Apply -> no external ATS


def test_indeed_parsers():
    cards = {"metaData": {"mosaicProviderJobCardsModel": {"results": [{
        "jobkey": "abc123", "displayTitle": "Python Developer", "company": "Acme",
        "formattedLocation": "Remote", "snippet": "<li>Django</li>",
        "pubDate": 1764200000000, "indeedApplyEnabled": False,
    }]}}}
    html = ('<script>window.mosaic.providerData["mosaic-provider-jobcards"]='
            + json.dumps(cards) + ';\nwindow.other = 1;</script>')
    jobs = IndeedSource.parse_search(html)
    assert len(jobs) == 1 and jobs[0].source_id == "abc123"
    assert jobs[0].url == "https://www.indeed.com/viewjob?jk=abc123"

    detail = ('<div id="jobDescriptionText"><p>Do things</p></div><script>'
              '{"applyUrl":"https:\\u002F\\u002Fboards.greenhouse.io\\u002Facme\\u002Fjobs\\u002F777"}'
              '</script>')
    desc, apply_url = IndeedSource.parse_detail(detail)
    assert desc == "Do things"
    assert canonical_job_id(apply_url) == "greenhouse:777"


async def test_transport_errors_are_retried(monkeypatch):
    monkeypatch.setattr("app.discovery.base.asyncio.sleep", _no_sleep)
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ReadTimeout("stalled", request=req)
        return httpx.Response(200, json={"jobs": []})

    jobs = await RemotiveSource(mock_client(handler), [SE], {}).fetch()
    assert jobs == [] and calls["n"] == 3


async def _no_sleep(_seconds):
    return None


# --------------------------- API job boards ------------------------------- #

async def test_linkedin_builds_search_params(monkeypatch):
    monkeypatch.setattr(settings, "linkedin_enabled", True)
    seen = []

    def handler(req):
        seen.append(dict(req.url.params))
        return httpx.Response(200, text=LINKEDIN_SEARCH_HTML if req.url.params["start"] == "0" else "")

    q = SearchQuery(keywords="software engineer", location="United States",
                    remote=True, posted_within_days=2, max_results=50)
    jobs = await LinkedInSource(mock_client(handler), [q], {}).fetch()
    assert [j.source_id for j in jobs] == ["4012345678"]
    assert seen[0] == {"keywords": "software engineer", "location": "United States",
                       "f_TPR": "r172800", "f_WT": "2", "start": "0"}


async def test_remotive_fetch():
    def handler(req):
        assert req.url.params["search"] == "software engineer"
        return httpx.Response(200, json={"jobs": [{
            "id": 7, "url": "https://remotive.com/remote-jobs/software-dev/backend-7",
            "title": "Backend Engineer", "company_name": "Acme",
            "candidate_required_location": "USA", "publication_date": "2099-01-01T00:00:00",
            "description": "<p>Go &amp; Postgres</p>", "salary": "", "job_type": "full_time",
        }]})
    jobs = await RemotiveSource(mock_client(handler), [SE], {}).fetch()
    assert len(jobs) == 1
    j = jobs[0]
    assert (j.title, j.company, j.location, j.description) == (
        "Backend Engineer", "Acme", "Remote (USA)", "Go & Postgres")
    assert j.external_id == "remotive:7"


async def test_remoteok_filters_locally_and_skips_legal_notice():
    def handler(req):
        return httpx.Response(200, json=[
            {"legal": "API terms"},
            {"id": "1", "position": "Senior Software Engineer", "company": "A", "tags": ["python"],
             "date": "2099-01-01T00:00:00+00:00", "url": "https://remoteok.com/remote-jobs/1",
             "location": "US Only", "salary_min": 150000, "salary_max": 180000},
            {"id": "2", "position": "Customer Success Manager", "company": "B", "tags": [],
             "date": "2099-01-01T00:00:00+00:00", "url": "https://remoteok.com/remote-jobs/2"},
        ])
    jobs = await RemoteOKSource(mock_client(handler), [SE], {}).fetch()
    assert [j.source_id for j in jobs] == ["1"]
    assert jobs[0].extra["salary"] == "150,000-180,000"


async def test_adzuna_requires_keys_and_paginates(monkeypatch):
    monkeypatch.setattr(settings, "adzuna_app_id", None)
    monkeypatch.setattr(settings, "adzuna_app_key", None)
    with pytest.raises(SourceDisabled):
        AdzunaSource(mock_client(lambda r: httpx.Response(200)), [SE], {})

    monkeypatch.setattr(settings, "adzuna_app_id", "id")
    monkeypatch.setattr(settings, "adzuna_app_key", "key")
    pages = []

    def handler(req):
        page = int(req.url.path.rsplit("/", 1)[1])
        pages.append(page)
        assert req.url.path.startswith("/v1/api/jobs/gb/search/")
        assert req.url.params["what"] == "software engineer"
        n = 50 if page == 1 else 3
        return httpx.Response(200, json={"results": [{
            "id": f"{page}-{i}", "title": "<strong>Software</strong> Engineer",
            "company": {"display_name": "Acme"}, "location": {"display_name": "London"},
            "redirect_url": f"https://www.adzuna.co.uk/jobs/land/ad/{page}-{i}",
            "created": "2026-11-30T10:00:00Z", "salary_min": 60000, "salary_max": 80000,
        } for i in range(n)]})

    jobs = await AdzunaSource(mock_client(handler), [SE], {"country": "GB"}).fetch()
    assert pages == [1, 2] and len(jobs) == 53
    assert jobs[0].title == "Software Engineer" and jobs[0].extra["salary"] == "60,000-80,000"


def test_build_sources_respects_enabled_gates_and_overrides(monkeypatch):
    monkeypatch.setattr(settings, "linkedin_enabled", False)
    config = {
        "searches": [{"keywords": "software engineer"}],
        "sources": {
            "remotive": {"enabled": True},
            "remoteok": {"enabled": False},
            "linkedin": {"enabled": True},
            "indeed": {"enabled": True, "domain": "uk.indeed.com",
                       "searches": [{"keywords": "python"}]},
        },
    }
    monkeypatch.setattr(settings, "indeed_enabled", True)
    sources, skipped = DiscoveryService().build_sources(config, mock_client(lambda r: None))
    by_name = {s.name: s for s in sources}
    assert set(by_name) == {"remotive", "indeed"}
    assert by_name["indeed"].domain == "uk.indeed.com"
    assert [q.keywords for q in by_name["indeed"].searches] == ["python"]
    assert [r.source for r in skipped] == ["linkedin"]
