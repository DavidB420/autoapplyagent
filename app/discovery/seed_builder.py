"""Build/refresh the default company list (companies.seed.json) for the project.

Pulls large companies from Wikidata (CC0 open data, so the result can ship in
a FOSS repo), visits each company's website to find the job board its careers
page uses, verifies supported boards against their API, and merges the result
into companies.seed.json.

Default selection:
  * HQ in North America or Europe with >= 10,000 employees, plus
  * multinationals headquartered anywhere with >= 50,000 employees.

Run (maintainers, occasionally; takes a while at polite request rates):
  python -m app.discovery.seed_builder --contact https://github.com/you/project --limit 25 --dry-run
  python -m app.discovery.seed_builder --contact https://github.com/you/project
  python -m app.discovery.seed_builder --from-file my-companies.json   # [{"name", "website"}], no Wikidata

Wikidata requires a contact (project URL or email) in the User-Agent of
automated clients, hence --contact (or SEED_BUILDER_CONTACT).
"""
import argparse
import asyncio
import json
import os
import re
import logging
from collections import Counter
from urllib.parse import urlparse

import httpx

from ..models import Company
from . import companies as registry
from .base import PoliteClient
from .company_boards import ADAPTERS, BoardGone, resolve_careers_page

log = logging.getLogger("seed_builder")

WIKIDATA = "https://query.wikidata.org/sparql"
# Wikidata requires automated clients to identify themselves with contact info.
WIKIDATA_UA = "autoapplyagent-seed-builder/0.1 ({contact}) httpx"

NORTH_AMERICA = {"US", "CA", "MX"}
EUROPE = {
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT",
    "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE",          # EU
    "GB", "CH", "NO", "IS", "LI", "RS", "UA", "TR", "BA", "ME", "MK", "AL", "MD",  # rest of Europe
}

QUERY = """
SELECT ?company ?companyLabel ?website ?employees ?cc WHERE {
  VALUES ?type { wd:Q4830453 wd:Q891723 wd:Q6881511 wd:Q167037 wd:Q1589009 wd:Q783794 }
  ?company wdt:P31 ?type ;
           wdt:P1128 ?employees ;
           wdt:P856 ?website .
  FILTER(?employees >= %(min)d)
  FILTER NOT EXISTS { ?company wdt:P576 ?dissolved }
  OPTIONAL { ?company wdt:P159 ?hq . ?hq wdt:P17 ?hqCountry . ?hqCountry wdt:P297 ?hqCode . }
  OPTIONAL { ?company wdt:P17 ?country . ?country wdt:P297 ?countryCode . }
  BIND(COALESCE(?hqCode, ?countryCode) AS ?cc)
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }
}
"""


def fetch_companies(min_employees: int, global_min: int, contact: str) -> list[dict]:
    resp = httpx.get(WIKIDATA, params={"query": QUERY % {"min": min_employees}, "format": "json"},
                     headers={"User-Agent": WIKIDATA_UA.format(contact=contact),
                              "Accept": "application/sparql-results+json"},
                     timeout=120)
    resp.raise_for_status()
    by_id: dict[str, dict] = {}
    for row in resp.json()["results"]["bindings"]:
        qid = row["company"]["value"].rsplit("/", 1)[-1]
        name = row.get("companyLabel", {}).get("value", "")
        if not name or name == qid:
            continue  # no English label
        try:
            employees = int(float(row["employees"]["value"]))
        except (KeyError, ValueError):
            continue
        c = by_id.setdefault(qid, {"wikidata": qid, "name": name, "websites": set(),
                                   "employees": 0, "countries": set()})
        c["websites"].add(row["website"]["value"])
        c["employees"] = max(c["employees"], employees)  # several dated values exist
        if "cc" in row:
            c["countries"].add(row["cc"]["value"])

    selected, seen_domains = [], set()
    for c in sorted(by_id.values(), key=lambda c: -c["employees"]):
        in_region = bool(c["countries"] & (NORTH_AMERICA | EUROPE))
        if not (in_region or c["employees"] >= global_min):
            continue
        website = sorted(c["websites"], key=len)[0]
        domain = (urlparse(website).hostname or "").removeprefix("www.")
        if not domain or domain in seen_domains:
            continue
        seen_domains.add(domain)
        selected.append({**c, "website": website, "domain": domain,
                         "countries": sorted(c["countries"]), "websites": None})
    return selected


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


async def guess_board(client: PoliteClient, company: dict) -> registry.BoardRef | None:
    """Fallback when the careers page doesn't reveal a board (JS-rendered pages):
    ask the Greenhouse/Lever/Ashby APIs directly for a board named after the
    company's domain. Only strong matches are accepted, to avoid picking up an
    unrelated company that happens to use the same token."""
    label = company["domain"].split(".")[0]
    name = company["name"]
    gh = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{label}")
    if gh.status_code == 200 and _norm(gh.json().get("name", "")) in (_norm(name), _norm(label)):
        return registry.BoardRef("greenhouse", label, None, name)
    lv = await client.get(f"https://api.lever.co/v0/postings/{label}", params={"mode": "json", "limit": 1})
    if lv.status_code == 200 and lv.json():
        return registry.BoardRef("lever", label, None, name)
    ab = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{label}")
    if ab.status_code == 200 and ab.json().get("jobs"):
        return registry.BoardRef("ashby", label, None, name)
    return None


async def find_board(client: PoliteClient, company: dict) -> registry.BoardRef | None:
    root = company["website"].rstrip("/")
    domain = company["domain"]
    candidates = [root, f"{root}/careers", f"https://careers.{domain}", f"https://jobs.{domain}"]
    unsupported = None
    for url in candidates:
        refs = await resolve_careers_page(client, url, company["name"])
        ref = registry.best_ref(refs)
        if ref and ref.ats in registry.SUPPORTED_ATS:
            return registry.BoardRef(ref.ats, ref.board, ref.host, company["name"], url)
        if ref and not unsupported:
            unsupported = registry.BoardRef(ref.ats, ref.board, ref.host, company["name"], url)
    if unsupported:
        return unsupported
    try:
        return await guess_board(client, company)
    except (httpx.HTTPError, ValueError):
        return None


async def verify(client: PoliteClient, ref: registry.BoardRef) -> bool:
    adapter = ADAPTERS[ref.ats](client)
    try:
        await adapter.verify(Company(ats=ref.ats, board=ref.board, host=ref.host))
        return True
    except BoardGone:
        return False
    except Exception as exc:  # rate limited etc.: keep it, the agent re-verifies at runtime
        log.info("could not verify %s/%s now (%s); keeping", ref.ats, ref.board, exc)
        return True


async def build(companies: list[dict], concurrency: int) -> tuple[list[dict], Counter]:
    client = PoliteClient(min_delay=1.5)
    sem = asyncio.Semaphore(concurrency)
    results: list[dict] = []
    tally: Counter = Counter()

    async def one(c: dict):
        async with sem:
            try:
                ref = await find_board(client, c)
            except Exception as exc:
                log.info("%s: %s", c["name"], exc)
                ref = None
            if not ref:
                tally["not_found"] += 1
                return
            if ref.ats in registry.SUPPORTED_ATS and not await verify(client, ref):
                tally["failed_verification"] += 1
                return
            tally[ref.ats] += 1
            results.append({"ats": ref.ats, "board": ref.board, "host": ref.host,
                            "name": c["name"], "careers_url": ref.careers_url,
                            "wikidata": c["wikidata"]})
            log.info("%-40s -> %s %s", c["name"][:40], ref.ats, ref.board)

    try:
        await asyncio.gather(*(one(c) for c in companies))
    finally:
        await client.aclose()
    return results, tally


def companies_from_file(path: str) -> list[dict]:
    out, seen = [], set()
    for c in json.loads(open(path, encoding="utf-8").read()):
        domain = (urlparse(c["website"]).hostname or "").removeprefix("www.")
        if domain and domain not in seen:
            seen.add(domain)
            out.append({"name": c["name"], "website": c["website"], "domain": domain,
                        "wikidata": c.get("wikidata")})
    return out


def merge_into_seed(entries: list[dict]) -> int:
    existing = json.loads(registry.SEED_PATH.read_text()) if registry.SEED_PATH.is_file() else []
    keys = {(e["ats"], e["board"]) for e in existing}
    new = [{k: v for k, v in e.items() if v} for e in entries if (e["ats"], e["board"]) not in keys]
    merged = sorted(existing + new, key=lambda e: (e["ats"], e["board"].lower()))
    registry.SEED_PATH.write_text(json.dumps(merged, indent=1, ensure_ascii=False) + "\n")
    return len(new)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--contact", default=os.environ.get("SEED_BUILDER_CONTACT"),
                    help="project URL or email for Wikidata's User-Agent policy")
    ap.add_argument("--from-file", help='JSON list of {"name", "website"} instead of Wikidata')
    ap.add_argument("--min-employees", type=int, default=10_000)
    ap.add_argument("--global-min-employees", type=int, default=50_000)
    ap.add_argument("--limit", type=int, default=0, help="only the N largest (0 = all)")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true", help="print results, don't write the seed file")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.from_file:
        companies = companies_from_file(args.from_file)
    elif not args.contact:
        ap.error("Wikidata requires contact info: pass --contact <project URL or email> "
                 "(or set SEED_BUILDER_CONTACT), or use --from-file")
    else:
        companies = fetch_companies(args.min_employees, args.global_min_employees, args.contact)
    if args.limit:
        companies = companies[: args.limit]
    print(f"{len(companies)} companies selected from {args.from_file or 'Wikidata'}")
    entries, tally = asyncio.run(build(companies, args.concurrency))
    supported = sum(n for k, n in tally.items() if k in registry.SUPPORTED_ATS)
    print(f"\nboard found for {len(entries)}/{len(companies)} "
          f"({supported} pollable now); breakdown: {dict(tally.most_common())}")
    if args.dry_run:
        return
    print(f"added {merge_into_seed(entries)} new entries to {registry.SEED_PATH}")


if __name__ == "__main__":
    main()
