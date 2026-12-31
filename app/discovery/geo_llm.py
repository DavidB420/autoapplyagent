"""LLM fallback for job locations the GeoNames parser can't read.

GeoNames handles most locations ("Toronto, ON", "Remote - Canada"). Postings
also use nicknames, abbreviations and odd formats ("SF (Onsite)", "NAMER and
LatAm", "NIH-Bethesda") that no fixed table keeps up with. For those, the LLM
configured in .env (LLM_BASE_URL / LLM_API_KEY / LLM_MODEL - any
OpenAI-compatible chat API, including a local Ollama) turns each string into
structured places:

    {"places": [{"city": "San Francisco", "region": "California", "country": "US"}],
     "remote": false, "remote_countries": []}

That is rewritten as a plain location string ("San Francisco, California,
United States") and classified by GeoNames as usual, so distances always come
from real coordinates, never from the model.

Answers (including "can't tell") are cached in the DB per location string, so
each string is sent once. Without an LLM configured nothing changes: those
locations stay "unknown".
"""
import hashlib
import json
import logging
import re

import httpx

from ..config import settings
from . import companies as registry
from .geo import _ANYWHERE, _REMOTE, HomeArea

log = logging.getLogger(__name__)

BATCH = 8  # small local models (e.g. qwen2.5:3b) get sloppy with long lists
MAX_PER_RUN = 300
UNRESOLVED = ""
PROMPT_VERSION = "3"  # bump to discard cached answers after prompt changes  # cached "the model couldn't tell either"

SYSTEM = """You normalize job-posting location strings into structured places.
You get a JSON list of strings. Reply with ONLY a JSON object:
{"results": [<one object per input string, same order>]}
Each object:
  {"places": [{"city": str|null, "region": str|null, "country": "<ISO 3166-1 alpha-2>"|null}],
   "remote": bool,
   "remote_countries": ["<ISO alpha-2>", ...]}
Rules:
- Expand abbreviations and nicknames to official names (city nicknames, state/province codes).
- An office/campus name -> the city it is in, if well known.
- Region names (e.g. "EMEA", "APAC", "LatAm") -> "places" with only "country" for their main countries.
- "remote" is true ONLY if the string says remote/work from home/anywhere. Never otherwise.
- remote_countries: where remote work is allowed, only if stated; ["*"] if worldwide/anywhere.
- Not a location ("ONSITE", "Hybrid", "N/A", "2 Locations") -> {"places": [], "remote": false, "remote_countries": []}.
- Never invent a place.
Example input: ["Bay Area (Hybrid)", "Remote - EU", "KW, ON", "Office"]
Example output: {"results": [
 {"places": [{"city": "San Francisco", "region": "California", "country": "US"}], "remote": false, "remote_countries": []},
 {"places": [], "remote": true, "remote_countries": ["DE", "FR", "NL", "ES", "IT", "IE"]},
 {"places": [{"city": "Kitchener", "region": "Ontario", "country": "CA"}, {"city": "Waterloo", "region": "Ontario", "country": "CA"}], "remote": false, "remote_countries": []},
 {"places": [], "remote": false, "remote_countries": []}]}"""


def llm_configured() -> bool:
    return bool(settings.llm_base_url and settings.llm_model)


def _key(location: str) -> str:
    norm = " ".join(location.lower().split())
    return f"loc:{PROMPT_VERSION}:" + hashlib.sha1(norm.encode()).hexdigest()


def _needs_llm(home: HomeArea, loc: str) -> bool:
    bucket = home.classify(loc).bucket
    if bucket == "unknown":
        return True
    # "Remote, NAMER": remote, but with a scope GeoNames didn't understand.
    return bucket == "remote_unspecified" and len(re.findall(r"[a-z]+", loc.lower())) > 1


def _to_location_string(home: HomeArea, item: dict) -> str:
    """Structured answer -> a string the GeoNames parser reads unambiguously
    (full country names, no codes)."""
    names = home.geo.country_names
    parts = []
    for p in item.get("places") or []:
        if not isinstance(p, dict):
            continue
        cc = (p.get("country") or "").upper()
        fields = [p.get("city"), p.get("region"), names.get(cc, cc) if cc else None]
        text = ", ".join(str(f) for f in fields if f)
        if text:
            parts.append(text)
    if item.get("remote"):
        scope = [c.upper() for c in item.get("remote_countries") or [] if isinstance(c, str)]
        if "*" in scope:
            parts.append("Remote (Worldwide)")
        elif scope:
            parts += [f"Remote ({names.get(c, c)})" for c in scope]
        else:
            parts.append("Remote")
    return "; ".join(parts)


def _parse_reply(text: str, n: int) -> list[dict] | None:
    m = re.search(r"[\[{].*[\]}]", text, re.S)  # tolerate code fences / chatter
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        data = data.get("results")
    if not isinstance(data, list) or len(data) != n:
        return None
    return [d if isinstance(d, dict) else {} for d in data]


async def _ask(client: httpx.AsyncClient, batch: list[str]) -> list[dict] | None:
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"} if settings.llm_api_key else {}
    resp = await client.post(settings.llm_base_url, headers=headers, json={
        "model": settings.llm_model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": json.dumps(batch, ensure_ascii=False)},
        ],
    })
    resp.raise_for_status()
    return _parse_reply(resp.json()["choices"][0]["message"]["content"], len(batch))


async def resolve_unknown(home: HomeArea, locations, client: httpx.AsyncClient | None = None) -> int:
    """Make home.classify() understand the given location strings where GeoNames
    alone says "unknown". Fills home.overrides; returns how many were sent to the LLM."""
    todo = []
    for loc in {l.strip() for l in locations if l and l.strip()}:
        if loc in home.overrides or not _needs_llm(home, loc):
            continue
        cached = registry.state_get(_key(loc))
        if cached is not None:
            if cached != UNRESOLVED:
                home.overrides[loc] = cached
            continue
        todo.append(loc)
    if not todo or not llm_configured():
        return 0

    todo = todo[:MAX_PER_RUN]
    sent = 0
    own = client is None
    client = client or httpx.AsyncClient(timeout=120)
    try:
        for i in range(0, len(todo), BATCH):
            batch = todo[i:i + BATCH]
            try:
                answers = await _ask(client, batch)
            except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
                log.warning("LLM location lookup failed (%s); leaving these as unknown", exc)
                return sent  # don't cache: retry on a later run
            sent += len(batch)
            if answers is None:
                log.warning("LLM gave an unusable answer for %d locations", len(batch))
                continue
            for loc, item in zip(batch, answers):
                if not (_REMOTE.search(loc) or _ANYWHERE.search(loc)):
                    item["remote"] = False  # small models invent "remote"
                scope = item.get("remote_countries") or []
                if item.get("remote") and scope and "*" not in scope \
                        and home.country not in {str(c).upper() for c in scope}:
                    # Region membership ("NAMER", "EST timezone") is where small
                    # models slip; don't let that silently drop a remote job.
                    item["remote_countries"] = []
                normalized = _to_location_string(home, item)
                registry.state_set(_key(loc), normalized or UNRESOLVED)
                if normalized:
                    home.overrides[loc] = normalized
    finally:
        if own:
            await client.aclose()
    log.info("LLM normalized %d job locations", sent)
    return sent


def load_cached(home: HomeArea, locations) -> None:
    """Apply already-cached LLM answers without calling the LLM."""
    for loc in {l.strip() for l in locations if l and l.strip()}:
        if loc not in home.overrides:
            cached = registry.state_get(_key(loc))
            if cached:
                home.overrides[loc] = cached
