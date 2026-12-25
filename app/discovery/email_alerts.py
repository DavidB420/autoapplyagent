"""Discovery from job-alert emails (LinkedIn, Indeed, JobLeads) via IMAP.

You set up saved-search alerts on each site; they email you matching jobs;
this source reads those emails from your inbox and extracts the jobs. Nothing
is scraped from the job sites themselves.

Each run re-reads the last `EMAIL_ALERTS_LOOKBACK_DAYS` of alert emails.
Already-seen jobs are dropped by the normal dedup, so no "processed" state is
kept and the mailbox is opened read-only (emails are not marked as read).

Parsing is heuristic: alert email layouts change and aren't documented. Use
`python -m app.discovery.email_alerts` to see what's extracted from your
real inbox before relying on it.
"""
import asyncio
import email
import imaplib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from hashlib import sha1
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup, Tag

from ..config import settings
from .base import DiscoveredJob, PoliteClient, SearchQuery, SourceDisabled
from .urls import canonical_job_id, normalize_url

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Providers: who sends the alerts and how to recognize a job link
# --------------------------------------------------------------------------- #

@dataclass
class JobLink:
    provider: str
    job_id: str
    url: str  # clean, canonical listing URL


def _decoded(url: str) -> str:
    """Alert links are wrapped in tracking redirects with the real URL
    percent-encoded inside, sometimes twice."""
    for _ in range(3):
        nxt = unquote(url)
        if nxt == url:
            break
        url = nxt
    return url


_LINKEDIN_JOB = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(?:[^/?#]*-)?(\d{6,})")
_INDEED_JK = re.compile(r"[?&]jk=([0-9a-f]{16})")
# Regional site hosts only (ca., uk., www.) - not tracking hosts like cts.indeed.com.
_INDEED_HOST = re.compile(r"https?://((?:[a-z]{2}|www)\.)?indeed\.com", re.I)
_JOBLEADS_JOB = re.compile(r"https?://(?:www\.)?jobleads\.[a-z.]+/[^\s\"'<>]*?/job/[^\s\"'<>?#]+", re.I)


def classify_link(href: str) -> JobLink | None:
    url = _decoded(href)

    m = _LINKEDIN_JOB.search(url)
    if m:
        return JobLink("linkedin", m.group(1), f"https://www.linkedin.com/jobs/view/{m.group(1)}")

    if "indeed." in url:
        m = _INDEED_JK.search(url)
        if m:
            # The site host nearest before the jk= param is the real one.
            hosts = [h for h in _INDEED_HOST.finditer(url) if h.start() < m.start()]
            sub = (hosts[-1].group(1) if hosts else None) or "www."
            domain = f"{sub.lower()}indeed.com"
            return JobLink("indeed", m.group(1), f"https://{domain}/viewjob?jk={m.group(1)}")

    m = _JOBLEADS_JOB.search(url)
    if m:
        clean = m.group(0)
        tail = urlparse(clean).path.rstrip("/").rsplit("/", 1)[-1]
        ids = re.findall(r"[0-9a-f]{8,}|\d{5,}", tail)
        job_id = ids[-1] if ids else sha1(clean.encode()).hexdigest()[:16]
        return JobLink("jobleads", job_id, clean)

    # Direct employer job links (Workday alert emails, or ATS links in any email).
    # IDs match the company_boards source, so the same job found both ways dedupes.
    cid = canonical_job_id(url)
    if cid:
        ats, job_id = cid.split(":", 1)
        return JobLink(ats, job_id, normalize_url(url))

    return None


# --------------------------------------------------------------------------- #
# Parsing an alert email into jobs
# --------------------------------------------------------------------------- #

# Lines in a job card that aren't the company or location.
_NOISE = re.compile(
    r"^(easy ?apply|easily apply|apply now|apply|view job|see job|new|promoted|"
    r"actively recruiting|be an early applicant|urgently hiring|responsive employer|"
    r"\d+\s+(?:hours?|days?|weeks?|minutes?)\s+ago|just posted|today|"
    r"\d+ (?:applicants?|connections?|alumni).*|.*school alumni.*|"
    r"[$€£]\s?\d.*|.*\b(?:per|an?) (?:hour|year|month)\b.*|"
    r"full[- ]time|part[- ]time|contract|internship|temporary|"
    r"on-site|onsite|remote|hybrid)$",
    re.I,
)
_GENERIC_LINK_TEXT = re.compile(r"^(view|see|apply|more|details|job|jobs|here)\b", re.I)
_EASY_APPLY = re.compile(r"\beasy ?apply\b|\beasily apply\b", re.I)


def _card_for(anchor: Tag, job_id: str, ids_by_tag: dict[int, set[str]]) -> Tag:
    """Walk up from a job link to the largest ancestor that contains links to
    this job only - that's the job's card in the email."""
    card = anchor
    for parent in anchor.parents:
        if parent.name in ("body", "html", "[document]"):
            break
        if ids_by_tag.get(id(parent), set()) - {job_id}:
            break
        card = parent
    return card


def _lines(tag: Tag) -> list[str]:
    text = tag.get_text("\n")
    return [" ".join(line.split()) for line in text.splitlines() if line.strip()]


def parse_alert_html(html: str) -> list[tuple[JobLink, dict]]:
    """Return [(link, {"title", "company", "location", "easy_apply"})], one per job."""
    soup = BeautifulSoup(html, "html.parser")
    anchors: list[tuple[Tag, JobLink]] = []
    for a in soup.find_all("a", href=True):
        link = classify_link(a["href"])
        if link:
            anchors.append((a, link))
    if not anchors:
        return []

    # For each element, which job IDs are linked inside it.
    ids_by_tag: dict[int, set[str]] = {}
    for a, link in anchors:
        for el in [a, *a.parents]:
            ids_by_tag.setdefault(id(el), set()).add(link.job_id)

    results: dict[str, tuple[JobLink, dict]] = {}
    for a, link in anchors:
        if link.job_id in results and results[link.job_id][1]["title"]:
            continue
        card = _card_for(a, link.job_id, ids_by_tag)
        lines = _lines(card)
        anchor_text = " ".join(a.get_text(" ").split())
        title = anchor_text if anchor_text and not _GENERIC_LINK_TEXT.match(anchor_text) else ""
        if not title:
            title = next((l for l in lines if not _NOISE.match(l)), "")

        rest = [l for l in lines if l != title and not _NOISE.match(l)]
        company = location = None
        if rest:
            if " · " in rest[0]:  # LinkedIn: "Company · Location"
                company, _, location = (p.strip() for p in rest[0].partition(" · "))
            else:
                company = rest[0]
                if len(rest) > 1 and len(rest[1]) <= 60:
                    location = rest[1]
        results[link.job_id] = (link, {
            "title": title[:300],
            "company": (company or "")[:300],
            "location": location,
            "easy_apply": bool(_EASY_APPLY.search(card.get_text(" "))),
        })
    return list(results.values())


def _html_body(msg: Message) -> str | None:
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() == "text/html":
            payload = part.get_payload(decode=True)
            if payload:
                return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    return None


def jobs_from_message(msg: Message) -> list[DiscoveredJob]:
    html = _html_body(msg)
    if not html:
        return []
    try:
        received = parsedate_to_datetime(msg["Date"]) if msg["Date"] else None
    except (TypeError, ValueError):
        received = None
    subject = str(make_header(decode_header(msg["Subject"] or "")))
    sender_name = str(make_header(decode_header(parseaddr(msg["From"] or "")[0] or "")))
    jobs = []
    for link, info in parse_alert_html(html):
        if not info["title"]:
            continue
        company, location = info["company"], info["location"]
        if link.provider in EMPLOYER_ATS and sender_name:
            # An employer's own alert ("Adobe <adobe@myworkday.com>"): the sender
            # is the company, and the line under the title is the location.
            company, location = sender_name, location or info["company"]
        jobs.append(DiscoveredJob(
            # Same source/source_id as the LinkedIn/Indeed scrapers, so a job
            # found both ways dedupes to one row.
            source=link.provider,
            source_id=link.job_id,
            title=info["title"],
            company=company or sender_name,
            location=location,
            posted_at=received,
            url=link.url,
            listing_url=link.url,
            easy_apply=info["easy_apply"],
            extra={"via": "email_alert", "email_subject": subject},
        ))
    return jobs


# --------------------------------------------------------------------------- #
# IMAP
# --------------------------------------------------------------------------- #

EMPLOYER_ATS = {"workday", "greenhouse", "lever", "ashby", "smartrecruiters"}

DEFAULT_SENDERS = {
    "linkedin": ["linkedin.com"],
    "indeed": ["indeed.com"],
    "jobleads": ["jobleads.com", "jobleads.de"],
    # "Create Job Alert" on any company's Workday careers site emails from here.
    "workday": ["myworkday.com"],
}


def fetch_messages(senders: list[str], since_days: int) -> list[Message]:
    """Read-only IMAP fetch of recent emails from the given sender domains."""
    since = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%d-%b-%Y")
    conn = imaplib.IMAP4_SSL(settings.email_imap_host, settings.email_imap_port)
    try:
        conn.login(settings.email_imap_user, settings.email_imap_password)
        status, _ = conn.select(f'"{settings.email_imap_folder}"', readonly=True)
        if status != "OK":
            raise RuntimeError(f"IMAP folder {settings.email_imap_folder!r} not found")
        uids: set[bytes] = set()
        for sender in senders:
            status, data = conn.uid("SEARCH", None, "SINCE", since, "FROM", f'"{sender}"')
            if status == "OK" and data and data[0]:
                uids.update(data[0].split())
        messages = []
        for uid in sorted(uids, key=int):
            # BODY.PEEK so the email isn't marked as read.
            status, data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            if status == "OK" and data and isinstance(data[0], tuple):
                messages.append(email.message_from_bytes(data[0][1]))
        return messages
    finally:
        try:
            conn.logout()
        except Exception:
            pass


class EmailAlertsSource:
    """options: {"providers": ["linkedin", "indeed", "jobleads", "workday"],
                 "senders": {"linkedin": ["linkedin.com"]}}   # optional override"""
    name = "email_alerts"
    uses_searches = False  # the alerts you set up on each site are the searches

    def __init__(self, client: PoliteClient, searches: list[SearchQuery], options: dict):
        if not (settings.email_imap_user and settings.email_imap_password):
            raise SourceDisabled("Email alerts need EMAIL_IMAP_USER and EMAIL_IMAP_PASSWORD")
        self.client = client
        self.providers = options.get("providers", list(DEFAULT_SENDERS))
        overrides = options.get("senders") or {}
        self.senders = [s for p in self.providers for s in overrides.get(p, DEFAULT_SENDERS.get(p, []))]
        self._linkedin = None
        if settings.linkedin_enabled and "linkedin" in self.providers:
            # Reuse the (gated) LinkedIn scraper only to fetch the description
            # and employer apply URL for jobs that arrived by email.
            from .aggregators import LinkedInSource
            self._linkedin = LinkedInSource(client, [], {})

    @property
    def needs_enrich(self) -> bool:
        return self._linkedin is not None

    async def fetch(self) -> list[DiscoveredJob]:
        messages = await asyncio.to_thread(
            fetch_messages, self.senders, settings.email_alerts_lookback_days)
        jobs: dict[tuple[str, str], DiscoveredJob] = {}
        for msg in messages:
            try:
                found = jobs_from_message(msg)
            except Exception:  # one odd email shouldn't sink the run
                log.exception("could not parse alert email %r", msg["Subject"])
                continue
            for job in found:
                # Employer ATS links are always useful, whichever email they came in.
                if job.source in self.providers or job.source in EMPLOYER_ATS:
                    jobs.setdefault((job.source, job.source_id), job)
        log.info("email alerts: %d emails, %d jobs", len(messages), len(jobs))
        return list(jobs.values())

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        if self._linkedin and job.source == "linkedin":
            return await self._linkedin.enrich(job)
        return job


if __name__ == "__main__":
    # Dry run: show what would be extracted from your inbox. Writes nothing.
    #   python -m app.discovery.email_alerts
    msgs = fetch_messages([s for v in DEFAULT_SENDERS.values() for s in v],
                          settings.email_alerts_lookback_days)
    print(f"{len(msgs)} alert emails in the last {settings.email_alerts_lookback_days} days")
    for m in msgs:
        found = jobs_from_message(m)
        print(f"\n== {parseaddr(m['From'] or '')[1]} | {m['Subject']} | {len(found)} jobs")
        for j in found:
            print(f"  [{j.source}:{j.source_id}] {j.title} | {j.company} | {j.location}"
                  f"{' | easy apply' if j.easy_apply else ''}")
