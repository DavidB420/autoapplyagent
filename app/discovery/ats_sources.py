"""Discovery from employer ATS boards via their public JSON endpoints.

These endpoints exist specifically so companies can embed their job boards,
and are unauthenticated and intended for public consumption.
"""
import html
import logging

from .base import DiscoveredJob, PoliteClient, html_to_text, parse_epoch_ms, parse_iso
from .urls import parse_workday_url

log = logging.getLogger(__name__)


class GreenhouseSource:
    """boards-api.greenhouse.io/v1/boards/{token}/jobs"""
    name = "greenhouse"
    needs_enrich = False

    def __init__(self, client: PoliteClient, boards: list[dict]):
        # boards: [{"token": "stripe", "company": "Stripe"}]
        self.client = client
        self.boards = boards

    async def fetch(self) -> list[DiscoveredJob]:
        jobs = []
        for board in self.boards:
            try:
                jobs.extend(await self._fetch_one(board))
            except Exception as exc:
                log.warning("%s: skipping %r: %s: %s", self.name, board.get("token"), type(exc).__name__, exc)
        return jobs

    async def _fetch_one(self, board: dict) -> list[DiscoveredJob]:
        jobs: list[DiscoveredJob] = []
        token = board["token"]
        resp = await self.client.get(
            f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs",
            params={"content": "true"},
        )
        if resp.status_code == 404:
            log.warning("greenhouse board %r not found", token)
            return jobs
        resp.raise_for_status()
        company = board.get("company") or token
        for j in resp.json().get("jobs", []):
            jobs.append(DiscoveredJob(
                source=self.name,
                source_id=str(j["id"]),
                title=j["title"],
                company=j.get("company_name") or company,
                url=j["absolute_url"],
                location=(j.get("location") or {}).get("name"),
                # Greenhouse returns HTML-entity-escaped HTML in `content`.
                description=html_to_text(html.unescape(j.get("content") or "")),
                posted_at=parse_iso(j.get("first_published") or j.get("updated_at")),
            ))
        return jobs

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        return job


class LeverSource:
    """api.lever.co/v0/postings/{company}"""
    name = "lever"
    needs_enrich = False

    def __init__(self, client: PoliteClient, companies: list[dict]):
        # companies: [{"slug": "netflix", "company": "Netflix", "region": "us"|"eu"}]
        self.client = client
        self.companies = companies

    async def fetch(self) -> list[DiscoveredJob]:
        jobs = []
        for c in self.companies:
            try:
                jobs.extend(await self._fetch_one(c))
            except Exception as exc:
                log.warning("%s: skipping %r: %s: %s", self.name, c.get("slug"), type(exc).__name__, exc)
        return jobs

    async def _fetch_one(self, c: dict) -> list[DiscoveredJob]:
        jobs: list[DiscoveredJob] = []
        slug = c["slug"]
        api = "api.eu.lever.co" if c.get("region") == "eu" else "api.lever.co"
        resp = await self.client.get(f"https://{api}/v0/postings/{slug}", params={"mode": "json"})
        if resp.status_code == 404:
            log.warning("lever company %r not found", slug)
            return jobs
        resp.raise_for_status()
        for j in resp.json():
            cats = j.get("categories") or {}
            parts = [j.get("descriptionPlain")]
            for lst in j.get("lists") or []:
                parts.append(lst.get("text"))
                parts.append(html_to_text(lst.get("content")))
            parts.append(j.get("additionalPlain"))
            jobs.append(DiscoveredJob(
                source=self.name,
                source_id=j["id"],
                title=j["text"],
                company=c.get("company") or slug,
                url=j["hostedUrl"],
                location=cats.get("location"),
                description="\n".join(p for p in parts if p) or None,
                posted_at=parse_epoch_ms(j.get("createdAt")),
                extra={"apply_url": j.get("applyUrl"), "team": cats.get("team"),
                       "commitment": cats.get("commitment")},
            ))
        return jobs

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        return job


class AshbySource:
    """api.ashbyhq.com/posting-api/job-board/{org}"""
    name = "ashby"
    needs_enrich = False

    def __init__(self, client: PoliteClient, orgs: list[dict]):
        # orgs: [{"org": "openai", "company": "OpenAI"}]
        self.client = client
        self.orgs = orgs

    async def fetch(self) -> list[DiscoveredJob]:
        jobs = []
        for o in self.orgs:
            try:
                jobs.extend(await self._fetch_one(o))
            except Exception as exc:
                log.warning("%s: skipping %r: %s: %s", self.name, o.get("org"), type(exc).__name__, exc)
        return jobs

    async def _fetch_one(self, o: dict) -> list[DiscoveredJob]:
        jobs: list[DiscoveredJob] = []
        org = o["org"]
        resp = await self.client.get(
            f"https://api.ashbyhq.com/posting-api/job-board/{org}",
            params={"includeCompensation": "true"},
        )
        if resp.status_code == 404:
            log.warning("ashby org %r not found", org)
            return jobs
        resp.raise_for_status()
        for j in resp.json().get("jobs", []):
            if j.get("isListed") is False:
                continue
            jobs.append(DiscoveredJob(
                source=self.name,
                source_id=j["id"],
                title=j["title"],
                company=o.get("company") or org,
                url=j.get("jobUrl") or f"https://jobs.ashbyhq.com/{org}/{j['id']}",
                location=j.get("location"),
                description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
                posted_at=parse_iso(j.get("publishedAt")),
                extra={"apply_url": j.get("applyUrl"),
                       "remote": j.get("isRemote"),
                       "compensation": (j.get("compensation") or {}).get("compensationTierSummary")},
            ))
        return jobs

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        return job


class SmartRecruitersSource:
    """api.smartrecruiters.com/v1/companies/{id}/postings"""
    name = "smartrecruiters"
    needs_enrich = True
    PAGE = 100

    def __init__(self, client: PoliteClient, companies: list[dict]):
        # companies: [{"id": "Visa", "company": "Visa", "search": "engineer"}]
        self.client = client
        self.companies = companies

    async def fetch(self) -> list[DiscoveredJob]:
        jobs = []
        for c in self.companies:
            cid = c["id"]
            offset = 0
            while True:
                params = {"limit": self.PAGE, "offset": offset}
                if c.get("search"):
                    params["q"] = c["search"]
                resp = await self.client.get(
                    f"https://api.smartrecruiters.com/v1/companies/{cid}/postings", params=params)
                if resp.status_code == 404:
                    log.warning("smartrecruiters company %r not found", cid)
                    break
                resp.raise_for_status()
                data = resp.json()
                for j in data.get("content", []):
                    loc = j.get("location") or {}
                    location = ", ".join(p for p in (loc.get("city"), loc.get("region"), loc.get("country")) if p)
                    if loc.get("remote"):
                        location = f"{location} (Remote)" if location else "Remote"
                    jobs.append(DiscoveredJob(
                        source=self.name,
                        source_id=str(j["id"]),
                        title=j["name"],
                        company=(j.get("company") or {}).get("name") or c.get("company") or cid,
                        url=f"https://jobs.smartrecruiters.com/{cid}/{j['id']}",
                        location=location or None,
                        posted_at=parse_iso(j.get("releasedDate")),
                        extra={"detail_api": j.get("ref")},
                    ))
                offset += self.PAGE
                if offset >= data.get("totalFound", 0):
                    break
        return jobs

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        ref = job.extra.get("detail_api")
        if not ref:
            return job
        resp = await self.client.get(ref)
        if resp.is_success:
            sections = (resp.json().get("jobAd") or {}).get("sections") or {}
            texts = [html_to_text((s or {}).get("text")) for s in sections.values()]
            job.description = "\n\n".join(t for t in texts if t) or job.description
        return job


class WorkdaySource:
    """Workday's careers-site JSON ("cxs") endpoints.

    Undocumented but it's what every Workday careers page calls from the
    browser. Config needs host/tenant/site, e.g. from a URL like
    https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite
    """
    name = "workday"
    needs_enrich = True
    PAGE = 20  # Workday rejects larger page sizes on many tenants

    def __init__(self, client: PoliteClient, sites: list[dict], max_per_search: int = 200):
        # sites: [{"host": "nvidia.wd5.myworkdayjobs.com", "tenant": "nvidia",
        #          "site": "NVIDIAExternalCareerSite", "company": "NVIDIA",
        #          "searches": ["software engineer"]}]
        self.client = client
        self.sites = sites
        self.max_per_search = max_per_search

    async def fetch(self) -> list[DiscoveredJob]:
        jobs: dict[str, DiscoveredJob] = {}
        for s in self.sites:
            host, tenant, site = s["host"], s["tenant"], s["site"]
            endpoint = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
            for search in s.get("searches") or [""]:
                offset, total = 0, None
                while offset < self.max_per_search:
                    resp = await self.client.post(endpoint, json={
                        "appliedFacets": {}, "limit": self.PAGE,
                        "offset": offset, "searchText": search,
                    })
                    if resp.status_code in (404, 422):
                        log.warning("workday %s/%s rejected search: %s", tenant, site, resp.status_code)
                        break
                    resp.raise_for_status()
                    data = resp.json()
                    if total is None:  # only the first page reports the real total
                        total = data.get("total", 0)
                    postings = data.get("jobPostings") or []
                    for p in postings:
                        path = p.get("externalPath")
                        if not path:
                            continue
                        url = f"https://{host}/{site}{path}"
                        wd = parse_workday_url(url)
                        sid = f"{tenant}:{wd.req_id if wd and wd.req_id else path}"
                        jobs[sid] = DiscoveredJob(
                            source=self.name,
                            source_id=sid,
                            title=p.get("title", ""),
                            company=s.get("company") or tenant,
                            url=url,
                            location=p.get("locationsText"),
                            extra={"posted_on": p.get("postedOn")},
                        )
                    offset += self.PAGE
                    if not postings or offset >= total:
                        break
        return list(jobs.values())

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        wd = parse_workday_url(job.url)
        if not wd:
            return job
        resp = await self.client.get(wd.cxs_detail_url, headers={"Accept": "application/json"})
        if resp.is_success:
            info = resp.json().get("jobPostingInfo") or {}
            job.description = html_to_text(info.get("jobDescription")) or job.description
            job.location = info.get("location") or job.location
            job.posted_at = parse_iso(info.get("startDate")) or job.posted_at
        return job
