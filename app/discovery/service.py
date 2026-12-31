import asyncio
import dataclasses
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import or_, select

from ..config import settings
from ..db import SessionLocal
from ..models import Application, ApplicationStatus, Job
from .aggregators import IndeedSource, LinkedInSource, SourceBlocked
from . import companies as company_registry
from .base import DiscoveredJob, JobSource, PoliteClient, SearchQuery, SourceDisabled
from .boards import AdzunaSource, RemoteOKSource, RemotiveSource
from .company_boards import CompanyBoardsSource
from .email_alerts import EmailAlertsSource
from .geo import RANK, HomeArea
from .geo_llm import llm_configured, load_cached, resolve_unknown
from .hn import HNWhosHiringSource

log = logging.getLogger(__name__)

# config key under "sources" -> implementation. Runs in this order: sources
# that discover company boards go first so company_boards (last) can verify
# and poll newly found boards in the same run.
SOURCE_REGISTRY = {
    "hn_whos_hiring": HNWhosHiringSource,
    "linkedin": LinkedInSource,
    "indeed": IndeedSource,
    "adzuna": AdzunaSource,
    "remotive": RemotiveSource,
    "remoteok": RemoteOKSource,
    "email_alerts": EmailAlertsSource,
    "company_boards": CompanyBoardsSource,
}


@dataclass
class Filters:
    title_include: list[str] = field(default_factory=list)
    title_exclude: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    include_easy_apply: bool = False
    home: HomeArea | None = None  # from the top-level "home" config; replaces `locations`

    _AMBIGUOUS_LOCATION = re.compile(r"^\d+ locations?$", re.IGNORECASE)

    def matches_listing(self, job: DiscoveredJob) -> bool:
        title = job.title.lower()
        if self.title_include and not any(k.lower() in title for k in self.title_include):
            return False
        if any(k.lower() in title for k in self.title_exclude):
            return False
        return self.matches_location(job)

    def matches_location(self, job: DiscoveredJob) -> bool:
        """Unknown/ambiguous locations ("3 Locations") pass; re-checked after enrich."""
        if self.home:
            match = self.home.classify(job.location)
            job.location_match, job.distance_km = match.bucket, match.distance_km
            return self.home.keep(match)
        if not self.locations or not job.location:
            return True
        if self._AMBIGUOUS_LOCATION.match(job.location.strip()):
            return True
        loc = job.location.lower()
        return any(k.lower() in loc for k in self.locations)


@dataclass
class SourceReport:
    source: str
    fetched: int = 0
    matched: int = 0
    new: int = 0
    skipped_easy_apply: int = 0
    skipped_location: int = 0
    new_company_boards: int = 0  # boards learned from this source's job links
    details: dict = field(default_factory=dict)
    error: str | None = None


def load_config(path: str | Path | None = None) -> dict:
    p = Path(path or settings.discovery_config_path)
    if not p.is_file():
        log.warning("No discovery config file at %s; discovery has nothing to do", p)
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


class DiscoveryService:
    def __init__(self, config_path: str | None = None, client: PoliteClient | None = None):
        self.config_path = config_path
        self._client = client
        self._lock = asyncio.Lock()
        self.running = False
        self.last_reports: list[SourceReport] = []
        # (source, source_id) rejected after enrich; avoids re-fetching their
        # detail pages every run. In-memory, so it resets on restart.
        self._rejected: set[tuple[str, str]] = set()

    def build_sources(self, config: dict, client: PoliteClient, only: set[str] | None = None,
                      home: HomeArea | None = None) -> tuple[list[JobSource], list[SourceReport]]:
        """Config shape:
            "searches": [{"keywords": "...", "location": "...", ...}],   # shared
            "sources": {"linkedin": {"enabled": true, ...options,
                                     "searches": [...]}}             # optional override
        """
        def localize(q: SearchQuery) -> SearchQuery:
            # Searches without a location focus on the user's area by default.
            if home and not q.location and not q.remote:
                return dataclasses.replace(q, location=home.label, radius_km=home.radius_km)
            return q

        default_searches = [localize(SearchQuery(**q)) for q in config.get("searches") or []]
        sources, skipped = [], []
        for key, cls in SOURCE_REGISTRY.items():
            if only and key not in only:
                continue
            options = dict((config.get("sources") or {}).get(key) or {})
            if not options.pop("enabled", False):
                continue
            override = options.pop("searches", None)
            searches = [localize(SearchQuery(**q)) for q in override] if override else default_searches
            if key == "adzuna" and home and "country" not in options:
                options["country"] = home.country.lower()
            if not searches and getattr(cls, "uses_searches", True):
                skipped.append(SourceReport(source=key, error="no searches configured"))
                continue
            try:
                sources.append(cls(client, searches, options))
            except SourceDisabled as exc:
                skipped.append(SourceReport(source=key, error=str(exc)))
        return sources, skipped

    async def run_once(self, only: set[str] | None = None) -> list[SourceReport]:
        if self._lock.locked():
            raise RuntimeError("Discovery run already in progress")
        async with self._lock:
            config = load_config(self.config_path)
            filters = await self._filters(config)
            if filters.home:
                await self._reclassify(filters.home)
            client = self._client or PoliteClient()
            try:
                sources, reports = self.build_sources(config, client, only, filters.home)
                for source in sources:
                    reports.append(await self._run_source(source, filters))
            finally:
                if self._client is None:
                    await client.aclose()
            self.last_reports = reports
            for r in reports:
                log.info("discovery %s", r)
            return reports

    @staticmethod
    async def _filters(config: dict) -> Filters:
        filters = Filters(**(config.get("filters") or {}))
        # Loading the city data takes a moment; keep it off the event loop.
        filters.home = await asyncio.to_thread(HomeArea.from_config, config.get("home"))
        return filters

    @staticmethod
    async def _reclassify(home: HomeArea):
        """Re-check saved jobs: all of them when home settings changed; otherwise
        only retry ones still unknown (e.g. the LLM was unreachable last time)."""
        changed = reclassify_needed(home)
        stmt = select(Job.location).distinct()
        if not changed:
            stmt = stmt.where(Job.location_match.in_(["unknown", "remote_unspecified"]))
        with SessionLocal() as db:
            locations = list(db.scalars(stmt))
        sent = await resolve_unknown(home, locations)
        if changed or sent:
            await asyncio.to_thread(reclassify_saved_jobs, home, True)

    async def run_adhoc(self, source) -> SourceReport:
        """Run one ad-hoc source (e.g. an on-demand company check) through the
        normal filter/enrich/save pipeline."""
        if self._lock.locked():
            raise RuntimeError("Discovery run already in progress")
        async with self._lock:
            filters = await self._filters(load_config(self.config_path))
            return await self._run_source(source, filters)

    async def _run_source(self, source: JobSource, filters: Filters) -> SourceReport:
        report = SourceReport(source=source.name)
        seen_urls: list[str] = []  # every job link seen: feeds the company registry
        try:
            listings = await source.fetch()
            report.fetched = len(listings)
            seen_urls += [u for j in listings for u in (j.url, j.listing_url)]
            if filters.home:
                await resolve_unknown(filters.home, [j.location for j in listings])
            candidates = [j.normalized() for j in listings if filters.matches_listing(j)]
            report.matched = len(candidates)

            fresh = [j for j in candidates
                     if (j.source, j.source_id) not in self._rejected and not self._exists(j)]
            if getattr(source, "needs_enrich", True):
                # Each enrich() is an extra request; cap it. The rest are
                # picked up on later runs since they're still not in the DB.
                cap = getattr(source, "max_enrich", settings.discovery_max_enrich_per_source)
                fresh = fresh[:cap]
            for job in fresh:
                if getattr(source, "needs_enrich", True):
                    job = (await source.enrich(job)).normalized()
                    seen_urls.append(job.url)  # e.g. LinkedIn -> employer ATS URL
                    if filters.home and job.location:  # enrich may reveal the location
                        await resolve_unknown(filters.home, [job.location])
                if job.easy_apply and not filters.include_easy_apply:
                    report.skipped_easy_apply += 1
                    self._rejected.add((job.source, job.source_id))
                    continue
                if not filters.matches_location(job):
                    report.skipped_location += 1
                    self._rejected.add((job.source, job.source_id))
                    continue
                if self._insert(job):
                    report.new += 1
        except SourceBlocked as exc:
            report.error = str(exc)
        except Exception as exc:  # one bad source shouldn't kill the run
            log.exception("discovery source %s failed", source.name)
            report.error = f"{type(exc).__name__}: {exc}"
        finally:
            if source.name != "company_boards":
                try:
                    report.new_company_boards = company_registry.add_from_urls(seen_urls)
                except Exception:
                    log.exception("could not record company boards from %s", source.name)
            report.details = dict(getattr(source, "stats", {}) or {})
        return report

    @staticmethod
    def _exists(job: DiscoveredJob) -> bool:
        with SessionLocal() as db:
            return db.scalar(select(Job.id).where(or_(
                Job.external_id == job.external_id,
                (Job.source == job.source) & (Job.source_id == job.source_id),
            ))) is not None

    @staticmethod
    def _insert(job: DiscoveredJob) -> bool:
        with SessionLocal() as db:
            # Re-check: enrich() may have resolved an ATS URL we already have
            # from another source.
            if db.scalar(select(Job.id).where(Job.external_id == job.external_id)):
                return False
            row = Job(
                external_id=job.external_id,
                title=job.title[:500],
                company=(job.company or "Unknown")[:500],
                location=(job.location or None) and job.location[:500],
                url=job.url,
                ats=job.ats,
                description=job.description,
                source=job.source,
                source_id=job.source_id,
                listing_url=job.listing_url,
                posted_at=job.posted_at,
                location_match=job.location_match,
                location_rank=RANK.get(job.location_match) if job.location_match else None,
                distance_km=job.distance_km,
            )
            db.add(row)
            db.flush()
            if settings.discovery_auto_queue:
                db.add(Application(job_id=row.id, status=ApplicationStatus.DISCOVERED.value))
            db.commit()
            return True

    async def loop(self):
        self.running = True
        try:
            while self.running:
                try:
                    await self.run_once()
                except RuntimeError:
                    pass  # a manual run is in progress
                except Exception:
                    log.exception("discovery run failed")
                await asyncio.sleep(settings.discovery_interval_minutes * 60)
        finally:
            self.running = False

    def stop(self):
        self.running = False


GEO_VERSION = "3"  # bump when the classifier changes, so saved jobs get re-checked


def _reclassify_key(home: HomeArea) -> str:
    # Re-run when home, classifier, or LLM availability changes.
    return f"{GEO_VERSION}|{home.label}|{home.radius_km}|{home.remote}|llm={llm_configured()}"


def reclassify_needed(home: HomeArea) -> bool:
    return company_registry.state_get("home:classified") != _reclassify_key(home)


def reclassify_saved_jobs(home: HomeArea, force: bool = False) -> int:
    """Re-run the location check on every saved job when the home settings (or
    the classifier) changed, e.g. jobs saved before a home was set. Jobs that
    turn out to be "elsewhere" stay in the DB but are hidden from GET /jobs and
    never applied to."""
    key = _reclassify_key(home)
    if not force and company_registry.state_get("home:classified") == key:
        return 0
    changed = 0
    with SessionLocal() as db:
        jobs = list(db.scalars(select(Job)))
        load_cached(home, [j.location for j in jobs])
        for job in jobs:
            m = home.classify(job.location)
            bucket = m.bucket if home.keep(m) else "elsewhere"
            if (job.location_match, job.distance_km) != (bucket, m.distance_km):
                job.location_match = bucket
                job.location_rank = RANK[bucket]
                job.distance_km = m.distance_km
                changed += 1
        db.commit()
    company_registry.state_set("home:classified", key)
    log.info("re-checked saved jobs against home %s: %d updated", home.label, changed)
    return changed
