"""Discovery from job boards without an API (LinkedIn, Indeed), by parsing
their public pages.

!! Both sites' Terms of Service prohibit automated access/scraping. !!
These sources are gated behind LINKEDIN_ENABLED / INDEED_ENABLED (both default
False) and will refuse to construct unless enabled. Get sign-off before
turning them on.

Design constraints, on purpose:
  * Logged-out (guest) pages only - never uses your account cookies, so a
    block can't take your personal account down with it.
  * Low volume: a per-host delay, a hard cap on results per search, and the
    whole source stops on the first block (403/429/999) instead of retrying.
  * No evasion: no proxy rotation, fingerprint spoofing or CAPTCHA solving.
  * Primary goal is to find the *employer ATS URL* behind each listing, so
    applying happens on the employer's site, not on LinkedIn/Indeed.
"""
import json
import logging
import re
from urllib.parse import parse_qs, quote, unquote, urlparse

from bs4 import BeautifulSoup

from ..config import settings
from .base import (DiscoveredJob, PoliteClient, SearchQuery, SourceDisabled, html_to_text,
                   parse_epoch_ms, parse_iso)
from .urls import find_ats_url

log = logging.getLogger(__name__)

BLOCK_STATUSES = {403, 429, 999}  # LinkedIn uses 999 for bot blocks


class SourceBlocked(Exception):
    pass


def _check_block(resp, source: str):
    if resp.status_code in BLOCK_STATUSES:
        raise SourceBlocked(f"{source} blocked request ({resp.status_code}) - stopping this run")
    if "authwall" in str(resp.url) or "/checkpoint/" in str(resp.url):
        raise SourceBlocked(f"{source} redirected to auth wall - stopping this run")


# --------------------------------------------------------------------------- #
# LinkedIn
# --------------------------------------------------------------------------- #

class LinkedInSource:
    """LinkedIn guest job search + guest job detail pages. No options."""
    name = "linkedin"
    needs_enrich = True
    SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
    DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"
    PAGE = 25

    def __init__(self, client: PoliteClient, searches: list[SearchQuery], options: dict):
        if not settings.linkedin_enabled:
            raise SourceDisabled("LinkedIn discovery is disabled (set LINKEDIN_ENABLED=true)")
        self.client = client
        self.searches = searches

    async def fetch(self) -> list[DiscoveredJob]:
        jobs: dict[str, DiscoveredJob] = {}
        for s in self.searches:
            cap = min(s.max_results, settings.aggregator_max_results_per_search)
            params = {"keywords": s.keywords, "location": s.location}
            if s.posted_within_days:
                params["f_TPR"] = f"r{s.posted_within_days * 86400}"
            if s.remote:
                params["f_WT"] = "2"
            if s.radius_km and not s.remote:
                params["distance"] = str(max(5, round(s.radius_km * 0.621)))  # miles
            start = 0
            while start < cap:
                resp = await self.client.get(self.SEARCH_URL, params={**params, "start": start}, retries=0)
                _check_block(resp, self.name)
                if resp.status_code == 400 or not resp.text.strip():
                    break  # past the last page
                resp.raise_for_status()
                page = self.parse_search(resp.text)
                if not page:
                    break
                for job in page:
                    jobs.setdefault(job.source_id, job)
                start += self.PAGE
        return list(jobs.values())

    @classmethod
    def parse_search(cls, html: str) -> list[DiscoveredJob]:
        soup = BeautifulSoup(html, "html.parser")
        out = []
        for card in soup.select("[data-entity-urn]"):
            urn = card.get("data-entity-urn", "")
            m = re.search(r"jobPosting:(\d+)", urn)
            if not m:
                continue
            job_id = m.group(1)
            title = card.select_one(".base-search-card__title")
            company = card.select_one(".base-search-card__subtitle")
            location = card.select_one(".job-search-card__location")
            posted = card.select_one("time")
            listing = f"https://www.linkedin.com/jobs/view/{job_id}"
            out.append(DiscoveredJob(
                source=cls.name,
                source_id=job_id,
                title=title.get_text(strip=True) if title else "",
                company=company.get_text(strip=True) if company else "",
                location=location.get_text(strip=True) if location else None,
                posted_at=parse_iso(posted.get("datetime")) if posted else None,
                url=listing,  # replaced with employer ATS URL in enrich()
                listing_url=listing,
            ))
        return out

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        resp = await self.client.get(self.DETAIL_URL.format(id=job.source_id), retries=0)
        _check_block(resp, self.name)
        if not resp.is_success:
            return job
        description, apply_url = self.parse_detail(resp.text)
        job.description = description or job.description
        if apply_url:
            job.url = apply_url
            job.easy_apply = False
        else:
            job.easy_apply = True
        return job

    @staticmethod
    def parse_detail(html: str) -> tuple[str | None, str | None]:
        soup = BeautifulSoup(html, "html.parser")
        desc_el = soup.select_one(".show-more-less-html__markup") or soup.select_one(".description__text")
        description = html_to_text(str(desc_el)) if desc_el else None

        apply_url = None
        # External-apply jobs embed the offsite redirect in <code id="applyUrl"><!--"..."--></code>
        code = soup.find("code", id="applyUrl")
        if code:
            m = re.search(r"https?://[^\"\s<>]+", code.decode_contents())
            if m:
                redirect = m.group(0).replace("&amp;", "&")
                target = parse_qs(urlparse(redirect).query).get("url")
                apply_url = unquote(target[0]) if target else redirect
        if not apply_url:
            apply_url = find_ats_url(html)
        return description, apply_url


# --------------------------------------------------------------------------- #
# Indeed
# --------------------------------------------------------------------------- #

class IndeedSource:
    """Indeed public search results + viewjob pages.

    options: {"domain": "www.indeed.com"}  (e.g. "uk.indeed.com", "ca.indeed.com")

    Note: Indeed sits behind aggressive bot protection. Expect 403s from plain
    HTTP clients; this source simply stops when that happens.
    """
    name = "indeed"
    needs_enrich = True
    PAGE = 10
    _JOBCARDS_MARKER = 'window.mosaic.providerData["mosaic-provider-jobcards"]'

    def __init__(self, client: PoliteClient, searches: list[SearchQuery], options: dict):
        if not settings.indeed_enabled:
            raise SourceDisabled("Indeed discovery is disabled (set INDEED_ENABLED=true)")
        self.client = client
        self.searches = searches
        self.domain = options.get("domain", "www.indeed.com")

    async def fetch(self) -> list[DiscoveredJob]:
        jobs: dict[str, DiscoveredJob] = {}
        domain = self.domain
        for s in self.searches:
            cap = min(s.max_results, settings.aggregator_max_results_per_search)
            # Indeed treats "Remote" as a location; it can't be combined with another.
            params = {"q": s.keywords, "l": "Remote" if s.remote else s.location}
            if s.radius_km and not s.remote:
                params["radius"] = str(max(5, round(s.radius_km * 0.621)))  # miles
            if s.posted_within_days:
                params["fromage"] = str(s.posted_within_days)
            start = 0
            while start < cap:
                resp = await self.client.get(f"https://{domain}/jobs",
                                             params={**params, "start": start}, retries=0)
                _check_block(resp, self.name)
                resp.raise_for_status()
                page = self.parse_search(resp.text, domain)
                if not page:
                    break
                new = [j for j in page if j.source_id not in jobs]
                for job in new:
                    jobs[job.source_id] = job
                if not new:
                    break  # Indeed repeats the last page past the end
                start += self.PAGE
        return list(jobs.values())

    @classmethod
    def extract_jobcards(cls, html: str) -> list[dict]:
        idx = html.find(cls._JOBCARDS_MARKER)
        if idx < 0:
            return []
        eq = html.find("=", idx + len(cls._JOBCARDS_MARKER))
        brace = html.find("{", eq)
        try:
            data, _ = json.JSONDecoder().raw_decode(html, brace)
        except (ValueError, json.JSONDecodeError):
            log.warning("indeed: could not decode job cards JSON")
            return []
        return (((data.get("metaData") or {}).get("mosaicProviderJobCardsModel") or {})
                .get("results") or [])

    @classmethod
    def parse_search(cls, html: str, domain: str = "www.indeed.com") -> list[DiscoveredJob]:
        out = []
        for r in cls.extract_jobcards(html):
            jk = r.get("jobkey")
            if not jk:
                continue
            listing = f"https://{domain}/viewjob?jk={quote(jk)}"
            third_party = r.get("thirdPartyApplyUrl")
            out.append(DiscoveredJob(
                source=cls.name,
                source_id=jk,
                title=r.get("displayTitle") or r.get("title") or "",
                company=r.get("company") or r.get("truncatedCompany") or "",
                location=r.get("formattedLocation"),
                description=html_to_text(r.get("snippet")),
                posted_at=parse_epoch_ms(r.get("pubDate")),
                url=third_party if third_party and find_ats_url(third_party) else listing,
                listing_url=listing,
                easy_apply=bool(r.get("indeedApplyEnabled")),
                extra={"salary": (r.get("salarySnippet") or {}).get("text")},
            ))
        return out

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        resp = await self.client.get(job.listing_url or job.url, retries=0)
        _check_block(resp, self.name)
        if not resp.is_success:
            return job
        description, apply_url = self.parse_detail(resp.text)
        job.description = description or job.description
        if apply_url:
            job.url = apply_url
            job.easy_apply = False
        return job

    @staticmethod
    def parse_detail(html: str) -> tuple[str | None, str | None]:
        soup = BeautifulSoup(html, "html.parser")
        desc_el = soup.select_one("#jobDescriptionText")
        description = html_to_text(str(desc_el)) if desc_el else None
        # The employer apply link lives in embedded JSON with escaped slashes.
        unescaped = html.replace("\\u002F", "/").replace("\\/", "/")
        apply_url = find_ats_url(unescaped)
        return description, apply_url
