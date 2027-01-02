"""Company board registry: the growing list of employer job boards to poll.

Boards get added from:
  * the bundled seed list (companies.seed.json)
  * any job link seen by any discovery source
  * HN "Who's Hiring" posts, and the careers pages those posts link to
  * manual adds (POST /companies)

New boards start UNVERIFIED and become ACTIVE once their public API answers.
ACTIVE boards are polled on a schedule that backs off when a board keeps
producing no matching jobs, and boards that keep failing are marked DEAD.

CLI:
  python -m app.discovery.companies stats
  python -m app.discovery.companies export > my-boards.json   # share back as seed entries
"""
import json
import logging
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from sqlalchemy import func, select, tuple_
from sqlalchemy.exc import IntegrityError

from ..config import settings
from ..db import SessionLocal
from ..models import Company, CompanyStatus

log = logging.getLogger(__name__)

SEED_PATH = Path(__file__).with_name("companies.seed.json")

# ATSes we can poll for jobs. Others are recorded (status UNSUPPORTED) so
# adapters can be added later without rediscovering the companies.
SUPPORTED_ATS = {"greenhouse", "lever", "ashby", "workday", "smartrecruiters"}


def now() -> datetime:
    # Naive UTC: SQLite DateTime columns drop tzinfo.
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class BoardRef:
    ats: str
    board: str
    host: str | None = None
    name: str | None = None
    careers_url: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.ats, self.board)


# --------------------------------------------------------------------------- #
# Recognizing boards in URLs and pages
# --------------------------------------------------------------------------- #

_LOCALE = re.compile(r"^[a-z]{2}(-[A-Za-z]{2})?$")
_RESERVED = {"embed", "v1", "jobs", "job", "api", "wday", "cxs", "en", "careers",
             "oneclick-ui", "sitemap.xml", "robots.txt", "favicon.ico", "static", "assets"}


def board_from_url(url: str, name: str | None = None) -> BoardRef | None:
    """Return the company board a URL belongs to, or None."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)

    def ref(ats, board, api_host=None):
        board = board.strip()
        if not board or board.lower() in _RESERVED or len(board) > 200:
            return None
        return BoardRef(ats, board, api_host, name)

    # Greenhouse: boards.greenhouse.io/{token}, job-boards(.eu).greenhouse.io/{token},
    # boards.greenhouse.io/embed/job_board?for={token}, boards-api.greenhouse.io/v1/boards/{token}
    if host.endswith("greenhouse.io"):
        api = None  # EU boards (job-boards.eu.greenhouse.io) use the same API host
        if "for" in query:
            return ref("greenhouse", query["for"][0].lower(), api)
        if host.startswith("boards-api") and len(parts) >= 3 and parts[1] == "boards":
            return ref("greenhouse", parts[2].lower(), api)
        if host.split(".")[0] in ("boards", "job-boards") and parts:
            return ref("greenhouse", parts[0].lower(), api)
        return None

    # Lever: jobs.lever.co/{slug}, jobs.eu.lever.co/{slug}
    if host in ("jobs.lever.co", "jobs.eu.lever.co") and parts:
        return ref("lever", parts[0].lower(), "api.eu.lever.co" if ".eu." in host else None)

    # Ashby: jobs.ashbyhq.com/{org}, api.ashbyhq.com/posting-api/job-board/{org}
    if host == "jobs.ashbyhq.com" and parts:
        return ref("ashby", parts[0])
    if host == "api.ashbyhq.com" and len(parts) >= 3 and parts[1] == "job-board":
        return ref("ashby", parts[2])

    # Workday: {tenant}.wd5.myworkdayjobs.com/[locale/]{site}/...
    #          wd5.myworkdaysite.com/[locale/]recruiting/{tenant}/{site}/...
    if host.endswith(".myworkdayjobs.com"):
        tenant = host.split(".")[0]
        p = parts[1:] if parts and _LOCALE.match(parts[0]) else parts
        if p[:2] == ["wday", "cxs"] and len(p) >= 4:
            p = p[3:]
        if p and p[0].lower() not in _RESERVED:
            return ref("workday", f"{tenant}/{p[0]}", host)
        return None
    if host.endswith(".myworkdaysite.com"):
        p = parts[1:] if parts and _LOCALE.match(parts[0]) else parts
        if len(p) >= 3 and p[0] == "recruiting":
            return ref("workday", f"{p[1].lower()}/{p[2]}", host)
        return None

    # SmartRecruiters: jobs.smartrecruiters.com/{CompanyId}/..., careers.smartrecruiters.com/{CompanyId}
    if host in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com") and parts:
        return ref("smartrecruiters", parts[0])

    # Not supported yet - recorded for future adapters.
    if host.endswith(".successfactors.com") or host.endswith(".successfactors.eu"):
        company = (query.get("company") or [None])[0]
        return ref("successfactors", f"{host}/{company}" if company else host, host)
    if host.endswith(".oraclecloud.com") and "CandidateExperience" in parsed.path:
        return ref("oracle", host, host)
    if host.endswith(".taleo.net"):
        return ref("taleo", host, host)
    if host.endswith(".eightfold.ai"):
        return ref("eightfold", host, host)
    if host.endswith(".icims.com"):
        return ref("icims", host, host)
    if host.endswith(".avature.net"):
        return ref("avature", host, host)
    return None


_ANY_ATS_URL = re.compile(
    r"https?://[^\s\"'<>\\)]*(?:greenhouse\.io|lever\.co|ashbyhq\.com|myworkdayjobs\.com|"
    r"myworkdaysite\.com|smartrecruiters\.com|successfactors\.(?:com|eu)|oraclecloud\.com|"
    r"taleo\.net|eightfold\.ai|icims\.com|avature\.net)[^\s\"'<>\\)]*",
    re.IGNORECASE,
)


def find_board_refs(text: str, name: str | None = None) -> list[BoardRef]:
    """All boards referenced anywhere in a page/post (links, iframes, scripts)."""
    text = text.replace("\\/", "/").replace("\\u002F", "/").replace("&amp;", "&")
    refs: dict[tuple[str, str], BoardRef] = {}
    for m in _ANY_ATS_URL.finditer(text):
        ref = board_from_url(m.group(0), name)
        if ref:
            refs.setdefault(ref.key, ref)
    return list(refs.values())


def best_ref(refs: list[BoardRef]) -> BoardRef | None:
    """Prefer a board we can poll over one we can't."""
    supported = [r for r in refs if r.ats in SUPPORTED_ATS]
    return (supported or refs or [None])[0]


# --------------------------------------------------------------------------- #
# Registry (DB)
# --------------------------------------------------------------------------- #

def _new_row(r: BoardRef, found_via: str) -> Company:
    polled = r.ats in SUPPORTED_ATS or r.ats == "careers_page"
    status = CompanyStatus.UNVERIFIED if polled else CompanyStatus.UNSUPPORTED
    return Company(ats=r.ats, board=r.board, host=r.host, name=r.name,
                   careers_url=r.careers_url, found_via=found_via, status=status.value)


def add_refs(refs, found_via: str) -> int:
    """Add boards not already known. Returns how many were new."""
    unique = {r.key: r for r in refs if r}
    if not unique:
        return 0
    with SessionLocal() as db:
        existing = set(db.execute(
            select(Company.ats, Company.board)
            .where(tuple_(Company.ats, Company.board).in_(list(unique)))
        ).all())
        new = [r for key, r in unique.items() if key not in existing]
        db.add_all(_new_row(r, found_via) for r in new)
        try:
            db.commit()
            added = len(new)
        except IntegrityError:  # a concurrent insert won; fall back to one-by-one
            db.rollback()
            added = 0
            for r in new:
                try:
                    db.add(_new_row(r, found_via))
                    db.commit()
                    added += 1
                except IntegrityError:
                    db.rollback()
    if added:
        log.info("company registry: +%d boards via %s", added, found_via)
    return added


def add_from_urls(urls, found_via: str = "job_link") -> int:
    return add_refs((board_from_url(u) for u in urls if u), found_via)


def add_careers_pages(pages: list[tuple[str, str | None]], found_via: str) -> int:
    """Queue company websites to be checked for an embedded/linked job board."""
    refs = []
    for url, name in pages:
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if host:
            refs.append(BoardRef("careers_page", host, None, name, url))
    return add_refs(refs, found_via)


def load_seed(path: Path | None = None) -> int:
    path = path or SEED_PATH  # looked up at call time (tests patch SEED_PATH)
    if not path.is_file():
        return 0
    entries = json.loads(path.read_text(encoding="utf-8"))
    refs = [BoardRef(e["ats"], e["board"], e.get("host"), e.get("name"), e.get("careers_url"))
            for e in entries if e.get("ats") and e.get("board")]
    return add_refs(refs, "seed")


def pending(ats: str | None = None, limit: int = 100) -> list[Company]:
    with SessionLocal() as db:
        stmt = select(Company).where(Company.status == CompanyStatus.UNVERIFIED.value)
        stmt = stmt.where(Company.ats == ats) if ats else stmt.where(Company.ats.in_(SUPPORTED_ATS))
        return list(db.scalars(stmt.order_by(Company.id).limit(limit)))


def due(limit: int) -> list[Company]:
    with SessionLocal() as db:
        return list(db.scalars(
            select(Company)
            .where(Company.status == CompanyStatus.ACTIVE.value)
            .where((Company.next_check_at.is_(None)) | (Company.next_check_at <= now()))
            .order_by(Company.next_check_at.is_not(None), Company.next_check_at, Company.id)
            .limit(limit)
        ))


def mark(company_id: int, status: CompanyStatus, name: str | None = None):
    with SessionLocal() as db:
        c = db.get(Company, company_id)
        c.status = status.value
        c.last_checked_at = now()
        if name and not c.name:
            c.name = name
        db.commit()


MAX_FAILURES = 5
MAX_BACKOFF = timedelta(days=7)


def record_poll(company_id: int, job_count: int | None = None, matched: int = 0,
                error: str | None = None, retry_later: bool = False):
    """Update a board after polling it and schedule its next check.
    retry_later: rate limited / blocked - not the board's fault, so it doesn't
    count toward marking the board dead."""
    base = timedelta(minutes=settings.discovery_interval_minutes)
    with SessionLocal() as db:
        c = db.get(Company, company_id)
        t = now()
        c.last_checked_at = t
        if retry_later:
            c.next_check_at = t + base
        elif error:
            c.consecutive_failures += 1
            if c.consecutive_failures >= MAX_FAILURES:
                c.status = CompanyStatus.DEAD.value
                log.info("company %s/%s marked dead: %s", c.ats, c.board, error)
            c.next_check_at = t + min(base * c.consecutive_failures, MAX_BACKOFF)
        else:
            c.consecutive_failures = 0
            c.last_job_count = job_count
            if matched:
                c.runs_without_match = 0
                c.next_check_at = t + base
            else:
                # Boards that keep producing nothing relevant get checked less often.
                c.runs_without_match += 1
                c.next_check_at = t + min(base * 2 ** min(c.runs_without_match, 10), MAX_BACKOFF)
        db.commit()


def stats() -> dict:
    with SessionLocal() as db:
        rows = db.execute(
            select(Company.ats, Company.status, func.count()).group_by(Company.ats, Company.status)
        ).all()
    out: dict[str, dict[str, int]] = {}
    for ats, status, n in rows:
        out.setdefault(ats, {})[status] = n
    return out


def export_active() -> list[dict]:
    """Active boards in seed-file format, to share back with the project."""
    with SessionLocal() as db:
        rows = db.scalars(select(Company).where(Company.status.in_(
            [CompanyStatus.ACTIVE.value, CompanyStatus.UNSUPPORTED.value])).order_by(Company.ats, Company.board))
        return [
            {k: v for k, v in asdict(BoardRef(c.ats, c.board, c.host, c.name, c.careers_url)).items() if v}
            for c in rows
        ]


if __name__ == "__main__":
    import sys
    from ..db import init_db
    init_db()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "stats"
    if cmd == "export":
        print(json.dumps(export_active(), indent=1))
    else:
        print(json.dumps(stats(), indent=1))


# --------------------------------------------------------------------------- #
# Small key/value state (e.g. which HN threads were already harvested)
# --------------------------------------------------------------------------- #

def state_get(key: str) -> str | None:
    from ..models import DiscoveryState
    with SessionLocal() as db:
        row = db.get(DiscoveryState, key)
        return row.value if row else None


def state_set(key: str, value: str):
    from ..models import DiscoveryState
    with SessionLocal() as db:
        row = db.get(DiscoveryState, key)
        if row:
            row.value = value
        else:
            db.add(DiscoveryState(key=key, value=value))
        db.commit()


def revive_dead(ats: str, flag: str) -> int:
    """One-time fix: boards of `ats` marked dead by an older version (which
    counted rate limiting as failure) go back to UNVERIFIED."""
    if state_get(flag):
        return 0
    with SessionLocal() as db:
        rows = list(db.scalars(select(Company).where(Company.ats == ats,
                                                     Company.status == CompanyStatus.DEAD.value)))
        for c in rows:
            c.status = CompanyStatus.UNVERIFIED.value
            c.consecutive_failures = 0
            c.next_check_at = None
        db.commit()
    state_set(flag, now().isoformat())
    if rows:
        log.info("revived %d %s boards wrongly marked dead", len(rows), ats)
    return len(rows)


# --------------------------------------------------------------------------- #
# Per-ATS cooldown after being rate limited / challenged
# --------------------------------------------------------------------------- #

COOLDOWN_FIRST = timedelta(hours=6)
# Escalates 6h -> 12h -> 24h -> 48h -> 96h -> 7d. After enough consecutive
# challenges the ATS is effectively "blocked" and we only probe it weekly,
# instead of hammering a site that clearly won't let an HTTP client in.
COOLDOWN_MAX = timedelta(days=7)
BLOCKED_AFTER = 5  # consecutive trips at which we call it "blocked"


def cooldown_until(ats: str) -> datetime | None:
    value = state_get(f"cooldown:{ats}")
    until = datetime.fromisoformat(value) if value else None
    return until if until and until > now() else None


def cooldown_trips(ats: str) -> int:
    return int(state_get(f"cooldown:{ats}:trips") or 0)


def cooldown_status(ats: str) -> dict:
    """For /discovery/sources: whether an ATS is paused/blocked and until when."""
    until = cooldown_until(ats)
    trips = cooldown_trips(ats)
    if not until:
        return {"state": "ok"}
    return {
        "state": "blocked" if trips >= BLOCKED_AFTER else "paused",
        "until": until.isoformat(),
        "consecutive_challenges": trips,
    }


def start_cooldown(ats: str) -> datetime:
    trips = cooldown_trips(ats) + 1
    until = now() + min(COOLDOWN_FIRST * 2 ** (trips - 1), COOLDOWN_MAX)
    state_set(f"cooldown:{ats}", until.isoformat())
    state_set(f"cooldown:{ats}:trips", str(trips))
    how = "blocked (Cloudflare); weekly recheck" if trips >= BLOCKED_AFTER else "pausing"
    log.warning("%s is challenging/rate-limiting us (%dx); %s until %s UTC",
                ats, trips, how, until.strftime("%Y-%m-%d %H:%M"))
    return until


def clear_cooldown(ats: str):
    if state_get(f"cooldown:{ats}:trips") not in (None, "0"):
        state_set(f"cooldown:{ats}:trips", "0")
