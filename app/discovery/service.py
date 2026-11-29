import asyncio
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
from .ats_sources import AshbySource, GreenhouseSource, LeverSource, SmartRecruitersSource, WorkdaySource
from .base import DiscoveredJob, JobSource, PoliteClient, SourceDisabled

log = logging.getLogger(__name__)

# config key -> (source class, kwarg name)
SOURCE_REGISTRY = {
    "greenhouse": (GreenhouseSource, "boards"),
    "lever": (LeverSource, "companies"),
    "ashby": (AshbySource, "orgs"),
    "smartrecruiters": (SmartRecruitersSource, "companies"),
    "workday": (WorkdaySource, "sites"),
    "linkedin": (LinkedInSource, "searches"),
    "indeed": (IndeedSource, "searches"),
}


@dataclass
class Filters:
    title_include: list[str] = field(default_factory=list)
    title_exclude: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    include_easy_apply: bool = False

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

    def build_sources(self, config: dict, client: PoliteClient,
                      only: set[str] | None = None) -> tuple[list[JobSource], list[SourceReport]]:
        sources, skipped = [], []
        for key, (cls, kwarg) in SOURCE_REGISTRY.items():
            if only and key not in only:
                continue
            entries = (config.get("sources") or {}).get(key)
            if not entries:
                continue
            try:
                sources.append(cls(client, **{kwarg: entries}))
            except SourceDisabled as exc:
                skipped.append(SourceReport(source=key, error=str(exc)))
        return sources, skipped

    async def run_once(self, only: set[str] | None = None) -> list[SourceReport]:
        if self._lock.locked():
            raise RuntimeError("Discovery run already in progress")
        async with self._lock:
            config = load_config(self.config_path)
            filters = Filters(**(config.get("filters") or {}))
            client = self._client or PoliteClient()
            try:
                sources, reports = self.build_sources(config, client, only)
                for source in sources:
                    reports.append(await self._run_source(source, filters))
            finally:
                if self._client is None:
                    await client.aclose()
            self.last_reports = reports
            for r in reports:
                log.info("discovery %s", r)
            return reports

    async def _run_source(self, source: JobSource, filters: Filters) -> SourceReport:
        report = SourceReport(source=source.name)
        try:
            listings = await source.fetch()
            report.fetched = len(listings)
            candidates = [j.normalized() for j in listings if filters.matches_listing(j)]
            report.matched = len(candidates)

            fresh = [j for j in candidates
                     if (j.source, j.source_id) not in self._rejected and not self._exists(j)]
            if getattr(source, "needs_enrich", True):
                # Each enrich() is an extra request; cap it. The rest are
                # picked up on later runs since they're still not in the DB.
                fresh = fresh[: settings.discovery_max_enrich_per_source]
            for job in fresh:
                if getattr(source, "needs_enrich", True):
                    job = (await source.enrich(job)).normalized()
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
