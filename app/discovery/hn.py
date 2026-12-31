"""HN "Ask HN: Who is hiring?" monthly threads (via the free Algolia HN API).

Two jobs:
  * Posts in the latest thread that match a search become jobs.
  * Every post (latest thread plus `backfill_months` of past threads, each
    harvested once) feeds the company registry: job-board links are added
    directly, other company links are queued as careers pages to inspect.

Posts are free text ("Company | Role | Location | ..."), so titles and
locations are best-effort.
"""
import logging
import re
from datetime import datetime, timezone

from bs4 import BeautifulSoup

from . import companies as registry
from .base import DiscoveredJob, PoliteClient, SearchQuery, html_to_text, parse_iso, too_old

log = logging.getLogger(__name__)

API = "https://hn.algolia.com/api/v1"
_ROLE = re.compile(r"engineer|developer|scientist|designer|architect|devops|\bsre\b|analyst|"
                   r"manager|lead|head of|founding|intern|programmer|researcher|specialist|"
                   r"administrator|consultant|cto|vp\b|director|staff|principal", re.I)
_LOCATION = re.compile(r"remote|onsite|on-site|on site|hybrid|in-office|in office|relocation|"
                       r"\b(?:us|usa|uk|eu|emea|canada|europe|worldwide|anywhere)\b", re.I)
_SKIP_LINK = re.compile(r"news\.ycombinator\.com|mailto:|ycombinator\.com/companies|"
                        r"linkedin\.com|twitter\.com|x\.com/|github\.com|youtube\.com|"
                        r"wellfound\.com|angel\.co|calendly\.com|docs\.google\.com|forms\.gle", re.I)


def _clean_company(text: str) -> str:
    return re.sub(r"\s*\([^)]*\)\s*$", "", text).strip()


def parse_post(post: dict) -> dict | None:
    raw = post.get("text") or ""
    if not raw:
        return None
    header_html = raw.split("<p>", 1)[0]
    header = " ".join(BeautifulSoup(header_html, "html.parser").get_text(" ").split())
    parts = [p.strip() for p in header.split("|") if p.strip()]
    if len(parts) < 2:
        return None  # not in the "Company | Role | ..." format
    company = _clean_company(parts[0])
    role = next((p for p in parts[1:] if _ROLE.search(p)), "")
    locations = [p for p in parts[1:] if p != role and _LOCATION.search(p)]
    soup = BeautifulSoup(raw, "html.parser")
    links = [a["href"] for a in soup.find_all("a", href=True)]
    return {
        "company": company[:300],
        "title": (role or header)[:300],
        "location": " | ".join(locations)[:500] or None,
        "links": links,
        "text": html_to_text(raw) or "",
    }


class HNWhosHiringSource:
    """options: {"backfill_months": 12}"""
    name = "hn_whos_hiring"
    needs_enrich = False

    def __init__(self, client: PoliteClient, searches: list[SearchQuery], options: dict):
        self.client = client
        self.searches = searches
        self.backfill_months = int(options.get("backfill_months", 12))
        self.stats: dict[str, int] = {}

    async def _threads(self) -> list[dict]:
        # Each month whoishiring posts 3 threads (hiring / wants to be hired / freelancer).
        resp = await self.client.get(f"{API}/search_by_date", params={
            "tags": "story,author_whoishiring", "query": "who is hiring",
            "hitsPerPage": min(100, self.backfill_months * 3 + 6)})
        resp.raise_for_status()
        hits = [h for h in resp.json().get("hits", [])
                if (h.get("title") or "").lower().startswith("ask hn: who is hiring")]
        return hits[: max(1, self.backfill_months)]

    async def _posts(self, thread_id: str) -> list[dict]:
        resp = await self.client.get(f"{API}/items/{thread_id}")
        resp.raise_for_status()
        return [c for c in resp.json().get("children") or [] if c.get("text")]

    def _harvest(self, posts: list[dict]) -> tuple[int, int]:
        boards, pages = [], []
        for post in posts:
            info = parse_post(post)
            if not info:
                continue
            post_boards = []
            for link in info["links"]:
                ref = registry.board_from_url(link, info["company"])
                if ref:
                    post_boards.append(ref)
            boards += post_boards
            if not post_boards:
                site = next((l for l in info["links"] if not _SKIP_LINK.search(l)), None)
                if site:
                    pages.append((site, info["company"]))
        return registry.add_refs(boards, "hn"), registry.add_careers_pages(pages, "hn")

    async def fetch(self) -> list[DiscoveredJob]:
        threads = await self._threads()
        if not threads:
            return []
        latest = threads[0]
        new_boards = new_pages = 0
        latest_posts: list[dict] = []
        for t in threads:
            is_latest = t is latest
            key = f"hn:harvested:{t['objectID']}"
            if not is_latest and registry.state_get(key):
                continue
            posts = await self._posts(t["objectID"])
            b, p = self._harvest(posts)
            new_boards, new_pages = new_boards + b, new_pages + p
            if is_latest:
                latest_posts = posts  # still growing this month: re-harvested every run
            else:
                registry.state_set(key, datetime.now(timezone.utc).isoformat())
        self.stats = {"threads": len(threads), "new_boards": new_boards, "new_careers_pages": new_pages}

        jobs = []
        for post in latest_posts:
            info = parse_post(post)
            if not info:
                continue
            haystack = f"{info['title']} {info['text']}"
            posted_at = parse_iso(post.get("created_at"))
            if not any(s.matches(haystack) and not too_old(posted_at, s.posted_within_days)
                       for s in self.searches):
                continue
            hn_url = f"https://news.ycombinator.com/item?id={post['id']}"
            apply = next((l for l in info["links"] if registry.board_from_url(l)), None) \
                or next((l for l in info["links"] if not _SKIP_LINK.search(l)), None)
            jobs.append(DiscoveredJob(
                source="hn", source_id=str(post["id"]), title=info["title"],
                company=info["company"], location=info["location"], description=info["text"],
                posted_at=posted_at, url=apply or hn_url,
                listing_url=hn_url, extra={"thread": latest.get("title")},
            ))
        return jobs

    async def enrich(self, job: DiscoveredJob) -> DiscoveredJob:
        return job
