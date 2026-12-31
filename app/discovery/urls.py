"""URL helpers: ATS detection, tracking-param stripping, canonical job IDs.

Canonical IDs let the same posting found via different sources (e.g. a
LinkedIn listing that links to Greenhouse, and the Greenhouse board itself)
dedupe to a single Job row.
"""
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

TRACKING_PARAMS = {
    "source", "src", "ref", "referrer", "trk", "trackingid", "refid",
    "gclid", "fbclid", "mc_cid", "mc_eid", "lever-source", "lever-origin",
    "jobpipeline", "codes", "iis", "iisn",
}
# Query params that identify the job itself and must survive normalization.
KEEP_PARAMS = {"gh_jid", "jk", "jobid", "job_id", "id"}


def normalize_url(url: str) -> str:
    """Strip tracking/query noise and fragments; keep job-identifying params."""
    parsed = urlparse(url.strip())
    query = parse_qs(parsed.query, keep_blank_values=False)
    kept = {
        k: v for k, v in query.items()
        if k.lower() in KEEP_PARAMS
        or (k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_"))
    }
    return urlunparse(parsed._replace(
        scheme="https",
        netloc=parsed.netloc.lower(),
        query=urlencode(kept, doseq=True),
        fragment="",
    ))


def detect_ats(url: str) -> str | None:
    host = urlparse(url).netloc.lower()
    query = parse_qs(urlparse(url).query)
    if "greenhouse.io" in host or "gh_jid" in query:
        return "greenhouse"
    if "lever.co" in host:
        return "lever"
    if "ashbyhq.com" in host:
        return "ashby"
    if "myworkdayjobs.com" in host or "myworkdaysite.com" in host:
        return "workday"
    if "smartrecruiters.com" in host:
        return "smartrecruiters"
    if "icims.com" in host:
        return "icims"
    if "linkedin.com" in host:
        return "linkedin"
    if "indeed.com" in host:
        return "indeed"
    return None


@dataclass
class WorkdayUrl:
    host: str       # e.g. nvidia.wd5.myworkdayjobs.com
    tenant: str     # e.g. nvidia
    site: str       # e.g. NVIDIAExternalCareerSite
    job_path: str   # e.g. /job/US-CA-Santa-Clara/Senior-Engineer_JR123456
    req_id: str | None

    @property
    def cxs_detail_url(self) -> str:
        return f"https://{self.host}/wday/cxs/{self.tenant}/{self.site}{self.job_path}"

    @property
    def public_url(self) -> str:
        return f"https://{self.host}/{self.site}{self.job_path}"

    @property
    def apply_url(self) -> str:
        return f"{self.public_url}/apply"


_LOCALE = re.compile(r"^[a-z]{2}-[A-Z]{2}$")


def parse_workday_url(url: str) -> WorkdayUrl | None:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if "myworkdayjobs.com" not in host:
        return None
    tenant = host.split(".")[0]
    parts = [p for p in parsed.path.split("/") if p]
    if parts and _LOCALE.match(parts[0]):
        parts = parts[1:]
    if parts[:2] == ["wday", "cxs"]:
        parts = parts[3:]  # drop wday/cxs/{tenant}
    # Job links use either .../job/<location>/<slug>_<req> or .../details/<slug>_<req>
    marker = next((m for m in ("job", "details") if m in parts), None)
    if len(parts) < 2 or not marker:
        return None
    site = parts[0]
    job_idx = parts.index(marker)
    job_path = "/" + "/".join(["job", *parts[job_idx + 1:]])
    last = parts[-1]
    req_id = last.rsplit("_", 1)[1] if "_" in last else None
    return WorkdayUrl(host, tenant, site, job_path, req_id)


_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def canonical_job_id(url: str) -> str | None:
    """Return a source-independent ID for postings on known ATSes."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path
    query = parse_qs(parsed.query)

    if "gh_jid" in query:
        return f"greenhouse:{query['gh_jid'][0]}"
    if "greenhouse.io" in host:
        m = re.search(r"/jobs/(\d+)", path)
        if m:
            return f"greenhouse:{m.group(1)}"
    if "lever.co" in host:
        m = re.search(_UUID, path)
        if m:
            return f"lever:{m.group(0)}"
    if "ashbyhq.com" in host:
        m = re.search(_UUID, path)
        if m:
            return f"ashby:{m.group(0)}"
    if "myworkdayjobs.com" in host:
        wd = parse_workday_url(url)
        if wd and wd.req_id:
            return f"workday:{wd.tenant}:{wd.req_id}"
    if "smartrecruiters.com" in host:
        m = re.search(r"/(\d{6,})", path)
        if m:
            return f"smartrecruiters:{m.group(1)}"
    return None


# Used to fish employer ATS links out of aggregator pages (LinkedIn, Indeed).
ATS_URL_RE = re.compile(
    r"https?://[^\s\"'<>\\]*(?:greenhouse\.io|lever\.co|ashbyhq\.com|"
    r"myworkdayjobs\.com|smartrecruiters\.com|icims\.com)[^\s\"'<>\\]*",
    re.IGNORECASE,
)


def find_ats_url(text: str) -> str | None:
    m = ATS_URL_RE.search(text)
    return m.group(0) if m else None
