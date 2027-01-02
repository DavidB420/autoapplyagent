import asyncio
from collections import defaultdict
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from ..config import settings
from .urls import canonical_job_id, detect_ats, normalize_url

log = logging.getLogger(__name__)


@dataclass
class DiscoveredJob:
    source: str                 # which discovery source found it
    source_id: str              # ID within that source
    title: str
    company: str
    url: str                    # best URL to apply at (employer ATS if known)
    location: str | None = None
    description: str | None = None
    posted_at: datetime | None = None
    listing_url: str | None = None   # where it was found, if different from url
    easy_apply: bool = False         # LinkedIn Easy Apply / Indeed Apply (no external ATS)
    location_match: str | None = None  # set by the home-area filter (geo.LocationMatch.bucket)
    distance_km: float | None = None
    extra: dict = field(default_factory=dict)

    @property
    def external_id(self) -> str:
        return canonical_job_id(self.url) or f"{self.source}:{self.source_id}"

    @property
    def ats(self) -> str | None:
        return detect_ats(self.url)

    def normalized(self) -> "DiscoveredJob":
        self.url = normalize_url(self.url)
        if self.listing_url:
            self.listing_url = normalize_url(self.listing_url)
        return self


@dataclass
class SearchQuery:
    """One keyword search, applied to every enabled job board."""
    keywords: str
    location: str = ""
    remote: bool = False
    posted_within_days: int | None = None
    max_results: int = 100
    radius_km: float | None = None   # filled from "home" when location is defaulted

    def matches(self, text: str) -> bool:
        """Local keyword match for boards without server-side search: every
        word of `keywords` must appear somewhere in `text`."""
        text = text.lower()
        return all(word in text for word in self.keywords.lower().split())


class JobSource(Protocol):
    name: str
    needs_enrich: bool  # False if fetch() already returns full details

    async def fetch(self) -> list[DiscoveredJob]:
        """Return lightweight listings. Should be cheap (list endpoints only)."""
        ...

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        """Fill in description / apply URL. Called only for jobs not yet in the DB."""
        ...


class SourceDisabled(Exception):
    pass


# Official public APIs that are fine with faster polling, and hosts that need
# slower pacing. Everything else uses DISCOVERY_MIN_DELAY_SECONDS.
HOST_DELAYS = {
    "boards-api.greenhouse.io": 0.3,
    "boards-api.eu.greenhouse.io": 0.3,
    "api.lever.co": 0.3,
    "api.eu.lever.co": 0.3,
    "api.ashbyhq.com": 0.3,
    "api.smartrecruiters.com": 0.3,
    "hn.algolia.com": 0.3,
}
# Host families paced as ONE host: Workday's Cloudflare rate-limits per client
# IP across all tenants, so per-tenant spacing isn't enough.
HOST_SUFFIX_DELAYS = {
    ".myworkdayjobs.com": 6.0,
    ".myworkdaysite.com": 6.0,
}


def pacing_key(host: str) -> str:
    for suffix in HOST_SUFFIX_DELAYS:
        if host.endswith(suffix):
            return suffix
    return host


def host_delay(host: str, default: float) -> float:
    if default == 0:  # tests
        return 0
    if host in HOST_DELAYS:
        return HOST_DELAYS[host]
    for suffix, delay in HOST_SUFFIX_DELAYS.items():
        if host.endswith(suffix):
            return max(delay, default)
    return default


# Response classes, so each outcome is handled and reported distinctly rather
# than all lumped together as "429". CHALLENGE is a Cloudflare bot check we do
# NOT try to defeat: we report the board as challenged and back off.
SUCCESS = "success"
RATE_LIMITED = "rate_limited"
CHALLENGE = "cloudflare_challenge"
ACCESS_DENIED = "access_denied"
SERVER_ERROR = "server_error"
HTTP_ERROR = "http_error"


def classify_response(resp: httpx.Response) -> str:
    # Cloudflare marks a served challenge with this header on any status code.
    if resp.headers.get("cf-mitigated") == "challenge":
        return CHALLENGE
    code = resp.status_code
    if code == 429:
        # A 429 that is really a challenge page (no Retry-After, CF markers).
        if "cf-mitigated" in resp.headers or _looks_like_cf_challenge(resp):
            return CHALLENGE
        return RATE_LIMITED
    if code in (403, 503) and _looks_like_cf_challenge(resp):
        return CHALLENGE
    if code in (401, 403):
        return ACCESS_DENIED
    if code in (500, 502, 503, 504):
        return SERVER_ERROR
    if code >= 400:
        return HTTP_ERROR
    return SUCCESS


def _looks_like_cf_challenge(resp: httpx.Response) -> bool:
    if resp.headers.get("server", "").lower() != "cloudflare":
        return False
    # Only inspect obviously-HTML bodies; API JSON never contains these.
    ctype = resp.headers.get("content-type", "")
    if "html" not in ctype and ctype:
        return False
    try:
        body = resp.text[:4000].lower()
    except Exception:
        return False
    return any(m in body for m in ("cf-chl-", "challenge-platform", "just a moment", "cf_chl"))


class PoliteClient:
    """httpx wrapper with a per-host minimum delay, jitter, and retry/backoff.

    This is deliberately *not* an anti-bot-evasion tool: no proxy rotation,
    no fingerprint spoofing, no CAPTCHA handling. If a site blocks us, we stop.
    """

    def __init__(self, min_delay: float | None = None, headers: dict | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.min_delay = settings.discovery_min_delay_seconds if min_delay is None else min_delay
        self._last: dict[str, float] = {}
        # One lock per host: waiting on a slow host must not block the others.
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._client = httpx.AsyncClient(
            # Generous read timeout: some feeds return multi-MB responses.
            timeout=httpx.Timeout(connect=15, read=90, write=30, pool=30),
            follow_redirects=True,
            # HTTP/2 lets the server negotiate h2 (what most browsers and APIs
            # speak) over the same connection. This is honest protocol
            # negotiation via ALPN, NOT TLS-fingerprint spoofing: we don't forge
            # a browser's ClientHello. If a host still challenges us, we respect
            # it (see classify_response / the cf-mitigated handling below).
            http2=True,
            headers={
                "User-Agent": settings.discovery_user_agent,
                "Accept-Language": "en-US,en;q=0.9",
                **(headers or {}),
            },
            transport=transport,
        )

    async def _wait_turn(self, host: str):
        key = pacing_key(host)
        async with self._locks[key]:
            elapsed = time.monotonic() - self._last.get(key, 0)
            base = host_delay(host, self.min_delay)
            delay = base + random.uniform(0, base * 0.5)
            if elapsed < delay:
                await asyncio.sleep(delay - elapsed)
            self._last[key] = time.monotonic()

    async def request(self, method: str, url: str, retries: int = 3, **kwargs) -> httpx.Response:
        host = urlparse(url).netloc
        for attempt in range(retries + 1):
            await self._wait_turn(host)
            try:
                resp = await self._client.request(method, url, **kwargs)
            except httpx.TransportError as exc:  # timeouts, resets, DNS blips
                if attempt >= retries:
                    raise
                backoff = 2 ** (attempt + 2)
                log.warning("%s %s -> %s, retrying in %ds", method, url, type(exc).__name__, backoff)
                await asyncio.sleep(backoff)
                continue
            kind = classify_response(resp)
            if kind == CHALLENGE:
                # A bot challenge, not a rate limit: retrying only prolongs the block.
                return resp
            if kind in (RATE_LIMITED, SERVER_ERROR) and attempt < retries:
                retry_after = resp.headers.get("Retry-After", "")
                backoff = float(retry_after) if retry_after.isdigit() else 2 ** (attempt + 2)
                log.warning("%s %s -> %s, retrying in %.0fs", method, url, resp.status_code, backoff)
                await asyncio.sleep(backoff)
                continue
            return resp
        return resp

    async def get(self, url: str, **kwargs) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    async def aclose(self):
        await self._client.aclose()


def html_to_text(html: str | None) -> str | None:
    if not html:
        return None
    text = BeautifulSoup(html, "html.parser").get_text("\n")
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line) or None


def inline_text(html: str | None) -> str | None:
    """Like html_to_text but for short fields (titles, snippets): one line."""
    if not html:
        return None
    return " ".join(BeautifulSoup(html, "html.parser").get_text(" ").split()) or None


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def too_old(posted: datetime | None, days: int | None) -> bool:
    """Older than a search's posted_within_days. Unknown dates are kept."""
    if not days or not posted:
        return False
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - posted).days > days


def parse_epoch_ms(value) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value) / 1000)
    except (TypeError, ValueError, OSError):
        return None
