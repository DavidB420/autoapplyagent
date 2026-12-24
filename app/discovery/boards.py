"""General job boards that publish an official API for job search.

Unlike LinkedIn/Indeed these allow programmatic access, so they're usable
without the scraping gates. Each one honors the shared `searches` list.
"""
import logging
from datetime import datetime, timezone

from ..config import settings
from .base import (DiscoveredJob, PoliteClient, SearchQuery, SourceDisabled, html_to_text,
                   inline_text, parse_iso)

log = logging.getLogger(__name__)


def _too_old(posted: datetime | None, days: int | None) -> bool:
    if not days or not posted:
        return False
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - posted).days > days


class AdzunaSource:
    """Adzuna job search API - a broad general aggregator (US, UK, CA, DE, ...).

    Needs a free key from https://developer.adzuna.com (ADZUNA_APP_ID / ADZUNA_APP_KEY).
    options: {"country": "us"}
    """
    name = "adzuna"
    needs_enrich = False
    PAGE = 50
    COUNTRIES = {"gb", "us", "at", "au", "be", "br", "ca", "ch", "de", "es", "fr", "in",
                 "it", "mx", "nl", "nz", "pl", "sg", "za"}

    def __init__(self, client: PoliteClient, searches: list[SearchQuery], options: dict):
        if not (settings.adzuna_app_id and settings.adzuna_app_key):
            raise SourceDisabled("Adzuna needs ADZUNA_APP_ID and ADZUNA_APP_KEY "
                                 "(free at https://developer.adzuna.com)")
        self.client = client
        self.searches = searches
        self.country = options.get("country", "us").lower()
        if self.country not in self.COUNTRIES:
            raise SourceDisabled(f"Adzuna doesn't cover country {self.country!r}")

    async def fetch(self) -> list[DiscoveredJob]:
        jobs: dict[str, DiscoveredJob] = {}
        for s in self.searches:
            page = 1
            while (page - 1) * self.PAGE < s.max_results:
                params = {
                    "app_id": settings.adzuna_app_id,
                    "app_key": settings.adzuna_app_key,
                    "results_per_page": self.PAGE,
                    "what": s.keywords,
                    "sort_by": "date",
                }
                where = "remote" if s.remote and not s.location else s.location
                if where:
                    params["where"] = where
                if s.remote and s.location:
                    params["what_or"] = "remote"
                if s.posted_within_days:
                    params["max_days_old"] = s.posted_within_days
                if s.radius_km and where and where != "remote":
                    params["distance"] = round(s.radius_km)
                resp = await self.client.get(
                    f"https://api.adzuna.com/v1/api/jobs/{self.country}/search/{page}", params=params)
                if resp.status_code in (401, 403):
                    raise SourceDisabled(f"Adzuna rejected the API key ({resp.status_code})")
                resp.raise_for_status()
                results = resp.json().get("results") or []
                for job in map(self.parse_result, results):
                    jobs.setdefault(job.source_id, job)
                if len(results) < self.PAGE:
                    break
                page += 1
        return list(jobs.values())

    @classmethod
    def parse_result(cls, r: dict) -> DiscoveredJob:
        salary = None
        if r.get("salary_min"):
            salary = f"{r['salary_min']:,.0f}-{r.get('salary_max') or r['salary_min']:,.0f}"
        return DiscoveredJob(
            source=cls.name,
            source_id=str(r["id"]),
            title=inline_text(r.get("title")) or "",
            company=(r.get("company") or {}).get("display_name") or "",
            location=(r.get("location") or {}).get("display_name"),
            # Adzuna only returns a ~500 char snippet.
            description=inline_text(r.get("description")),
            posted_at=parse_iso(r.get("created")),
            url=r["redirect_url"],
            extra={"salary": salary, "contract_time": r.get("contract_time")},
        )

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        return job


class RemotiveSource:
    """Remotive remote-jobs API. Remote roles only; no key needed.

    Remotive asks clients to keep it to a few requests per day and to link
    back to the listing (we store the Remotive URL). No options.
    """
    name = "remotive"
    needs_enrich = False

    def __init__(self, client: PoliteClient, searches: list[SearchQuery], options: dict):
        self.client = client
        self.searches = searches

    async def fetch(self) -> list[DiscoveredJob]:
        jobs: dict[str, DiscoveredJob] = {}
        for s in self.searches:
            resp = await self.client.get("https://remotive.com/api/remote-jobs",
                                         params={"search": s.keywords, "limit": s.max_results})
            resp.raise_for_status()
            for r in resp.json().get("jobs") or []:
                job = self.parse_result(r)
                if not _too_old(job.posted_at, s.posted_within_days):
                    jobs.setdefault(job.source_id, job)
        return list(jobs.values())

    @classmethod
    def parse_result(cls, r: dict) -> DiscoveredJob:
        where = r.get("candidate_required_location")
        return DiscoveredJob(
            source=cls.name,
            source_id=str(r["id"]),
            title=r.get("title") or "",
            company=r.get("company_name") or "",
            location=f"Remote ({where})" if where else "Remote",
            description=html_to_text(r.get("description")),
            posted_at=parse_iso(r.get("publication_date")),
            url=r["url"],
            extra={"salary": r.get("salary") or None, "job_type": r.get("job_type")},
        )

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        return job


class RemoteOKSource:
    """RemoteOK public API. Returns the latest ~100 remote jobs in one feed
    (no server-side search), so searches are matched locally against the
    title and tags. Their terms require linking back to the listing. No options.
    """
    name = "remoteok"
    needs_enrich = False

    def __init__(self, client: PoliteClient, searches: list[SearchQuery], options: dict):
        self.client = client
        self.searches = searches

    async def fetch(self) -> list[DiscoveredJob]:
        resp = await self.client.get("https://remoteok.com/api")
        resp.raise_for_status()
        jobs: dict[str, DiscoveredJob] = {}
        for r in resp.json():
            if not isinstance(r, dict) or "id" not in r:
                continue  # first element is a legal notice
            haystack = " ".join([r.get("position") or "", *(r.get("tags") or [])])
            job = self.parse_result(r)
            if any(s.matches(haystack) and not _too_old(job.posted_at, s.posted_within_days)
                   for s in self.searches):
                jobs.setdefault(job.source_id, job)
        return list(jobs.values())

    @classmethod
    def parse_result(cls, r: dict) -> DiscoveredJob:
        where = r.get("location")
        salary = None
        if r.get("salary_min"):
            salary = f"{int(r['salary_min']):,}-{int(r.get('salary_max') or r['salary_min']):,}"
        return DiscoveredJob(
            source=cls.name,
            source_id=str(r["id"]),
            title=r.get("position") or "",
            company=r.get("company") or "",
            location=f"Remote ({where})" if where else "Remote",
            description=html_to_text(r.get("description")),
            posted_at=parse_iso(r.get("date")),
            url=r.get("url") or r.get("apply_url"),
            extra={"salary": salary, "tags": r.get("tags")},
        )

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        return job
