import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime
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


class PoliteClient:
    """httpx wrapper with a per-host minimum delay, jitter, and retry/backoff.

    This is deliberately *not* an anti-bot-evasion tool: no proxy rotation,
    no fingerprint spoofing, no CAPTCHA handling. If a site blocks us, we stop.
    """

    def __init__(self, min_delay: float | None = None, headers: dict | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.min_delay = settings.discovery_min_delay_seconds if min_delay is None else min_delay
        self._last: dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._client = httpx.AsyncClient(
            # Generous read timeout: some boards (e.g. Greenhouse with
            # content=true) return multi-MB responses.
            timeout=httpx.Timeout(connect=15, read=90, write=30, pool=30),
            follow_redirects=True,
            headers={
                "User-Agent": settings.discovery_user_agent,
                "Accept-Language": "en-US,en;q=0.9",
                **(headers or {}),
            },
            transport=transport,
        )

    async def _wait_turn(self, host: str):
        async with self._lock:
            elapsed = time.monotonic() - self._last.get(host, 0)
            delay = self.min_delay + random.uniform(0, self.min_delay * 0.5)
            if elapsed < delay:
                await asyncio.sleep(delay - elapsed)
            self._last[host] = time.monotonic()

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
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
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


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_epoch_ms(value) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value) / 1000)
    except (TypeError, ValueError, OSError):
        return None
