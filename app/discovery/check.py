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
import logging
import random
from urllib.parse import quote

import httpx

from ..db import SessionLocal
from ..models import Company, CompanyStatus
from . import companies as registry
from .base import DiscoveredJob, PoliteClient, SearchQuery, too_old
from .company_boards import ADAPTERS, BoardGone, BoardRetryLater, Workday

log = logging.getLogger(__name__)

MAX_BROWSER_SEARCHES = 3
PAGE_WAIT_SECONDS = 20


async def browse_workday(context, adapter: Workday, c: Company,
                         searches: list[SearchQuery]) -> tuple[list[DiscoveredJob], str]:
    """-> (jobs, status) with status "ok", "challenged" or "no_results"."""
    page = await context.new_page()
    captured: list[dict] = []
    challenged = False

    async def on_response(resp):
        nonlocal challenged
        if resp.headers.get("cf-mitigated") == "challenge":
            challenged = True
            return
        if "/wday/cxs/" in resp.url and resp.url.split("?")[0].endswith("/jobs") and resp.ok:
            try:
                captured.append(await resp.json())
            except Exception:
                pass

    page.on("response", on_response)
    jobs: dict[str, DiscoveredJob] = {}
    status = "no_results"
    try:
        for i, s in enumerate(searches[:MAX_BROWSER_SEARCHES]):
            if i:
                await asyncio.sleep(random.uniform(4, 8))  # human pace between searches
            before = len(captured)
            await page.goto(f"{adapter.careers_url(c)}?q={quote(s.keywords)}",
                            wait_until="domcontentloaded", timeout=60_000)
            for _ in range(PAGE_WAIT_SECONDS * 2):
                if len(captured) > before or challenged:
                    break
                if "just a moment" in (await page.title()).lower():
                    challenged = True
                    break
                await asyncio.sleep(0.5)
            if challenged:
                status = "challenged"
                break
            for data in captured[before:]:
                for p in data.get("jobPostings") or []:
                    job = adapter.posting_job(c, p)
                    if job:
                        jobs[job.source_id] = job
            if len(captured) > before:
                status = "ok"
    finally:
        await page.close()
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


async def check_company(service, company_id: int, browser_context=None, mode: str = "auto",
                        client: PoliteClient | None = None) -> dict:
    """mode: "auto" (API, browser fallback for Workday), "api", or "browser"."""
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
                if "429" in str(exc):
                    registry.start_cooldown(c.ats)
                result["api_error"] = f"{type(exc).__name__}: {exc}"

        if jobs is None and c.ats == "workday" and mode != "api":
            if browser_context is None:
                return {**result, "status": "unavailable",
                        "note": "API is paused/blocked and the browser isn't running"}
            jobs, browser_status = await browse_workday(browser_context, adapter, c, searches)
            method = "browser"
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
