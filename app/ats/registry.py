"""Map an ATS name to its apply adapter.

detect_apply_ats() only recognises ATSs that have an adapter. The discovery
branch's app/discovery/urls.py:detect_ats covers more ATSs; once it is merged,
use it here instead and keep this module to the adapter lookup.
"""
from urllib.parse import parse_qs, urlparse

from playwright.async_api import Page

from .base import ATSAdapter
from .icims import ICIMSAdapter
from .successfactors import SuccessFactorsAdapter
from .workday import WorkdayAdapter

ADAPTERS = {
    "workday": WorkdayAdapter,
    "icims": ICIMSAdapter,
    "successfactors": SuccessFactorsAdapter,
}


def detect_apply_ats(url: str) -> str | None:
    host = urlparse(url).netloc.lower()
    if host.endswith("myworkdayjobs.com") or host.endswith("myworkdaysite.com"):
        return "workday"
    if host.endswith("icims.com"):
        return "icims"
    if (host.startswith("career") and "successfactors.com" in host
            or host.endswith("successfactors.com")
            or host.endswith("successfactors.eu")
            or host == "jobs.sap.com"):
        return "successfactors"
    path = urlparse(url).path.lower()
    query = urlparse(url).query.lower()
    if path.startswith("/career") and ("company=" in query or "career_job_req_id=" in query):
        return "successfactors"
    return None


def canonical_apply_job_id(url: str) -> str | None:
    """Return a stable SuccessFactors posting identity when the URL exposes it."""
    if detect_apply_ats(url) != "successfactors":
        return None
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    company = next(
        (values[0] for key, values in params.items()
         if key.lower() in {"company", "career_company"} and values),
        None,
    )
    requisition = next(
        (values[0] for key, values in params.items()
         if key.lower() in {"career_job_req_id", "job_req_id", "jobid"} and values),
        None,
    )
    if company and requisition:
        return f"successfactors:{company.lower()}:{requisition}"
    return None


def make_adapter(ats: str | None, page: Page, url: str, *, has_resume: bool = False) -> ATSAdapter:
    if ats == "workday":
        return WorkdayAdapter(page, url, use_resume_autofill=has_resume)
    if ats == "icims":
        return ICIMSAdapter(page, url)
    if ats == "successfactors":
        return SuccessFactorsAdapter(page, url)
    raise ValueError(f"No apply adapter for ATS {ats!r}")
