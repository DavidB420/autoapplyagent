"""On-demand "check this company now", for a handful of top-target employers.

    POST /companies/check {"url": "https://adobe.wd5.myworkdayjobs.com/external_experienced"}

Uses the board's public API first. For Workday, if the API is cooling down
after being rate limited (or mode="browser"), it opens the company's public
careers page in the app's Playwright browser - one page per search, a few
seconds apart, like a person searching - and reads the job list the page
itself loads. There is deliberately no stealth/anti-detection here: if the
page shows a bot challenge, the check stops and reports "challenged".

Results go through the normal pipeline (title/location filters, dedup,
descriptions, saving).
"""
import asyncio
import json
import logging
import random
from contextlib import asynccontextmanager

import httpx

from ..db import SessionLocal
from ..models import Company, CompanyStatus
from . import companies as registry
from .base import DiscoveredJob, PoliteClient, SearchQuery, too_old
from .company_boards import ADAPTERS, BoardChallenged, BoardGone, BoardRetryLater, Workday

log = logging.getLogger(__name__)

MAX_BROWSER_SEARCHES = 3
PAGE_WAIT_SECONDS = 20


# Runs inside the loaded Workday page: POSTs to the same public JSON endpoint
# the page itself uses. Same-origin, so no CORS issue; the request rides on the
# real browser context that already loaded the page.
_FETCH_JS = """
async ([url, body]) => {
    try {
        const r = await fetch(url, {
            method: "POST",
            headers: {"Content-Type": "application/json", "Accept": "application/json"},
            body: JSON.stringify(body),
        });
        const text = await r.text();
        return {status: r.status, body: text};
    } catch (e) { return {status: -1, body: String(e)}; }
}
"""

MAX_BROWSER_PAGES = 2  # 40 jobs per search; browser work is expensive
SETTLE_TIMEOUT = 15_000  # ms to let the page (and any managed challenge) settle


def _looks_challenged(status: int, body: str) -> bool:
    if status in (429, 403, 503):
        return True
    low = body[:2000].lower()
    return any(m in low for m in ("just a moment", "cf-chl-", "challenge-platform", "<!doctype html"))


@asynccontextmanager
async def workday_browser():
    """A dedicated, plain headless Chromium (no persistent profile, no stealth).
    A fresh browser is more reliable against Workday than reusing the app's
    persistent profile, whose stale state tends to draw a challenge."""
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    browser = await pw.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
    try:
        yield browser
    finally:
        await browser.close()
        await pw.stop()


async def browse_workday(browser, adapter: Workday, c: Company,
                         searches: list[SearchQuery]) -> tuple[list[DiscoveredJob], str]:
    """Fetch a Workday board through a REAL browser (unmodified headless
    Chromium - no stealth/evasion). The browser legitimately loads the public
    careers page in a FRESH context and reads its JSON feed. Success is judged
    by the actual data fetch, not the goto/title (a managed Cloudflare check
    resolves itself and the page still works). If the fetch is still challenged
    after the page settles, we report "challenged" and stop - we never solve an
    interactive challenge/CAPTCHA. -> (jobs, status: "ok"|"challenged"|"no_results")."""
    context = await browser.new_context()
    page = await context.new_page()
    jobs: dict[str, DiscoveredJob] = {}
    status = "no_results"
    endpoint = f"{adapter._cxs(c)}/jobs"

    async def do_fetch(s, pg):
        body = {"appliedFacets": {}, "limit": adapter.PAGE,
                "offset": pg * adapter.PAGE, "searchText": s.keywords}
        return await page.evaluate(_FETCH_JS, [endpoint, body])

    try:
        await page.goto(adapter.careers_url(c), wait_until="domcontentloaded", timeout=60_000)
        # Let the page's JS load its job list and clear any invisible challenge.
        try:
            await page.wait_for_load_state("networkidle", timeout=SETTLE_TIMEOUT)
        except Exception:
            await asyncio.sleep(3)

        for i, s in enumerate(searches[:MAX_BROWSER_SEARCHES]):
            for pg in range(MAX_BROWSER_PAGES):
                if i or pg:
                    await asyncio.sleep(random.uniform(1.5, 3.5))  # human pace
                out = await do_fetch(s, pg)
                if _looks_challenged(out["status"], out["body"]):
                    # A managed challenge may still be resolving: wait once, retry.
                    if i == 0 and pg == 0:
                        await asyncio.sleep(5)
                        out = await do_fetch(s, pg)
                    if _looks_challenged(out["status"], out["body"]):
                        return list(jobs.values()), ("challenged" if status == "no_results" else status)
                try:
                    data = json.loads(out["body"])
                except (ValueError, TypeError):
                    break
                postings = data.get("jobPostings") or []
                for p in postings:
                    job = adapter.posting_job(c, p)
                    if job:
                        jobs[job.source_id] = job
                status = "ok"
                if len(postings) < adapter.PAGE:
                    break
    finally:
        await context.close()
    return list(jobs.values()), status


class _CheckedJobs:
    """Feeds one company's jobs through DiscoveryService._run_source."""
    name = "company_check"
    needs_enrich = True
    max_enrich = 50

    def __init__(self, jobs: list[DiscoveredJob], adapter):
        self.jobs = jobs
        self.adapter = adapter

    async def fetch(self) -> list[DiscoveredJob]:
        return self.jobs

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        return await self.adapter.enrich(job)


async def check_company(service, company_id: int, mode: str = "auto",
                        client: PoliteClient | None = None, browser=None) -> dict:
    """mode: "auto" (API, browser fallback for Workday), "api", or "browser".
    browser: an open Playwright Browser to reuse; if None, one is launched for
    the Workday browser path (and tests inject a fake)."""
    with SessionLocal() as db:
        c = db.get(Company, company_id)
    if c is None:
        raise LookupError(f"company {company_id} not found")
    if c.ats not in ADAPTERS:
        return {"company": c.name, "ats": c.ats, "status": "unsupported",
                "note": f"{c.ats} boards can't be checked yet"}

    from .service import load_config  # avoid import cycle
    config = load_config(service.config_path)
    searches = [SearchQuery(**q) for q in config.get("searches") or []] or [SearchQuery(keywords="")]
    own_client = client is None
    client = client or PoliteClient()
    adapter = ADAPTERS[c.ats](client)
    result = {"company": c.name or c.board, "ats": c.ats, "board": c.board}
    try:
        paused = registry.cooldown_until(c.ats) is not None
        jobs: list[DiscoveredJob] | None = None
        method = None

        if mode != "browser" and not paused:
            try:
                if c.status == CompanyStatus.UNVERIFIED.value:
                    name = await adapter.verify(c)
                    registry.mark(c.id, CompanyStatus.ACTIVE, name)
                jobs = await adapter.jobs(c, searches)
                method = "api"
            except BoardGone as exc:
                registry.mark(c.id, CompanyStatus.DEAD)
                return {**result, "status": "not_found", "note": str(exc)}
            except (BoardRetryLater, httpx.HTTPError) as exc:
                # A challenge or a 429 means this ATS won't let the API through:
                # cool it down and fall back (browser for Workday).
                if isinstance(exc, BoardChallenged) or "429" in str(exc):
                    registry.start_cooldown(c.ats)
                result["api_error"] = f"{type(exc).__name__}: {exc}"

        if jobs is None and c.ats == "workday" and mode != "api":
            method = "browser"
            if browser is not None:
                jobs, browser_status = await browse_workday(browser, adapter, c, searches)
            else:
                async with workday_browser() as b:
                    jobs, browser_status = await browse_workday(b, adapter, c, searches)
            if browser_status == "challenged":
                return {**result, "method": method, "status": "challenged",
                        "note": "Workday showed a bot challenge; try again later"}

        if jobs is None:
            return {**result, "status": "paused" if paused else "error",
                    "note": "Rate limited; this ATS is cooling down"}

        matched = [j for j in jobs if any(
            s.matches(j.title) and not too_old(j.posted_at, s.posted_within_days) for s in searches)]
        registry.record_poll(c.id, job_count=len(jobs), matched=len(matched))
        report = await service.run_adhoc(_CheckedJobs(matched, adapter))
        return {**result, "status": "ok", "method": method, "fetched": len(jobs),
                "matching_title": len(matched), "new": report.new,
                "skipped_location": report.skipped_location, "error": report.error}
    finally:
        if own_client:
            await client.aclose()
