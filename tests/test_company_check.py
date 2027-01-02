import json
from email.message import EmailMessage

import httpx
import pytest

from app.db import SessionLocal
from app.discovery import check as check_mod
from app.discovery import companies as registry
from app.discovery.base import PoliteClient
from app.discovery.email_alerts import jobs_from_message
from app.discovery.service import DiscoveryService
from app.models import Company, Job

WD_POSTINGS = {"total": 2, "jobPostings": [
    {"title": "Sr. Software Development Engineer", "locationsText": "Toronto",
     "externalPath": "/job/Toronto/Sr-Software-Development-Engineer_R173872"},
    {"title": "Payroll Analyst", "locationsText": "Dublin", "externalPath": "/job/Dublin/Payroll-Analyst_R173879"},
]}


# ------------------------------ Workday alert email ------------------------ #

def test_workday_alert_email():
    msg = EmailMessage()
    msg["From"] = "Adobe <adobe@myworkday.com>"
    msg["Subject"] = "New jobs matching your alert"
    msg["Date"] = "Mon, 21 Dec 2026 09:00:00 +0000"
    msg.set_content("plain")
    msg.add_alternative("""<table><tr><td>
      <a href="https://adobe.wd5.myworkdayjobs.com/en-US/external_experienced/details/Sr-Software-Development-Engineer_R173872?source=alert">
        Sr. Software Development Engineer</a><div>Toronto</div></td></tr></table>""", subtype="html")
    jobs = jobs_from_message(msg)
    assert len(jobs) == 1
    j = jobs[0]
    # Same source/id as the company_boards Workday adapter -> dedupes with it.
    assert (j.source, j.source_id, j.company) == ("workday", "adobe:R173872", "Adobe")
    assert j.external_id == "workday:adobe:R173872"
    assert j.location == "Toronto"
    assert "source=" not in j.url


# ------------------------------ fake browser ------------------------------- #

class FakeGotoResponse:
    def __init__(self, headers=None):
        self.headers = headers or {}


class FakePage:
    """Models the new browse_workday flow: goto() loads the page, then
    evaluate() runs the in-page fetch against the cxs/jobs endpoint."""
    def __init__(self, fetch_result, goto_headers=None, title="Careers"):
        self.fetch_result = fetch_result   # {"status":.., "body":..} or a challenge
        self.goto_headers = goto_headers or {}
        self._title, self.visited, self.evaluated, self.closed = title, [], [], False

    async def goto(self, url, **kw):
        self.visited.append(url)
        return FakeGotoResponse(self.goto_headers)

    async def wait_for_load_state(self, *a, **kw):
        return None

    async def evaluate(self, js, arg):
        self.evaluated.append(arg)
        return self.fetch_result

    async def title(self):
        return self._title

    async def close(self):
        self.closed = True


class FakeBrowserContext:
    def __init__(self, page):
        self.page, self.closed = page, False

    async def new_page(self):
        return self.page

    async def close(self):
        self.closed = True


class FakeBrowser:
    """Models a Playwright Browser: new_context() -> fresh context -> page."""
    def __init__(self, page):
        self.page = page
        self.context = FakeBrowserContext(page)

    async def new_context(self, **kw):
        return self.context


def ok_fetch(postings):
    return {"status": 200, "body": json.dumps({"total": len(postings), "jobPostings": postings})}


POSTINGS = [{"title": "Sr. Software Development Engineer", "locationsText": "Toronto",
             "externalPath": "/job/Toronto/Sr-Software-Development-Engineer_R173872"}]


CXS = "https://adobe.wd5.myworkdayjobs.com/wday/cxs/adobe/external_experienced/jobs"


@pytest.fixture
def service(tmp_path):
    cfg = tmp_path / "discovery.json"
    cfg.write_text(json.dumps({"searches": [{"keywords": "software engineer"},
                                            {"keywords": "software development engineer"}]}))
    return DiscoveryService(str(cfg))


@pytest.fixture
def adobe(fresh_db, monkeypatch):
    monkeypatch.setattr(check_mod.asyncio, "sleep", _no_sleep)
    registry.add_from_urls(["https://adobe.wd5.myworkdayjobs.com/external_experienced"], found_via="manual")
    with SessionLocal() as db:
        return db.query(Company).one().id


async def _no_sleep(_):
    return None


def api_client(handler):
    return PoliteClient(min_delay=0, transport=httpx.MockTransport(handler))


async def test_check_uses_api_first(service, adobe):
    def handler(req):
        if req.url.path.endswith("/jobs"):
            return httpx.Response(200, json=WD_POSTINGS)
        return httpx.Response(200, json={"jobPostingInfo": {"jobDescription": "<p>Build</p>"}})
    out = await check_mod.check_company(service, adobe, "auto", client=api_client(handler))
    assert (out["status"], out["method"], out["matching_title"], out["new"]) == ("ok", "api", 1, 1)
    with SessionLocal() as db:
        job = db.query(Job).one()
    assert job.title == "Sr. Software Development Engineer" and job.description == "Build"


async def test_check_falls_back_to_browser_when_workday_is_paused(service, adobe):
    registry.start_cooldown("workday")
    page = FakePage(ok_fetch(POSTINGS))
    api = api_client(lambda req: pytest.fail("API must not be called while paused"))
    out = await check_mod.check_company(service, adobe, "auto", client=api, browser=FakeBrowser(page))
    assert (out["status"], out["method"], out["new"]) == ("ok", "browser", 1)
    # Loads the public careers page (not a challenge path), then fetches jobs.
    assert page.visited == ["https://adobe.wd5.myworkdayjobs.com/external_experienced"]
    assert page.evaluated  # fetched via the in-page JS fetch


async def test_check_stops_on_browser_challenge(service, adobe):
    # The in-page fetch is challenged (HTTP 429), even after the one retry:
    # success is judged by the fetch, not the goto/title.
    page = FakePage({"status": 429, "body": "<!doctype html>just a moment"})
    out = await check_mod.check_company(service, adobe, "browser",
                                        client=api_client(lambda r: httpx.Response(500)), browser=FakeBrowser(page))
    assert out["status"] == "challenged"
    assert len(page.evaluated) == 2  # first fetch + one retry, both challenged


async def test_api_challenge_starts_cooldown_then_uses_browser(service, adobe):
    page = FakePage(ok_fetch(POSTINGS))
    api = api_client(lambda req: httpx.Response(429, headers={"cf-mitigated": "challenge"}))
    out = await check_mod.check_company(service, adobe, "auto", client=api, browser=FakeBrowser(page))
    # A 429 carrying cf-mitigated is a Cloudflare challenge, not a rate limit.
    assert out["method"] == "browser" and "Challenged" in out["api_error"]
    assert registry.cooldown_until("workday") is not None


async def test_api_plain_429_starts_cooldown(service, adobe):
    page = FakePage(ok_fetch(POSTINGS))
    api = api_client(lambda req: httpx.Response(429))  # real rate limit, no CF marker
    out = await check_mod.check_company(service, adobe, "auto", client=api, browser=FakeBrowser(page))
    assert out["method"] == "browser" and "429" in out["api_error"]
    assert registry.cooldown_until("workday") is not None
