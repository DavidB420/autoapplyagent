"""Where is a job, relative to where the user lives?

Uses the GeoNames cities dataset (cities with 15k+ people, CC BY 4.0,
https://www.geonames.org), downloaded once into data/geonames/. Job location
strings come in many shapes, e.g.

    "Toronto, ON (Remote)"   "US, CA, Santa Clara"   "Hybrid - London, UK"
    "Remote - Canada"        "San Francisco Bay Area" "New York, NY; Austin, TX"

and are classified for a configured home area into a LocationMatch:

    local               a listed city is within radius_km of home
    remote              remote, and open to the home country/continent (or worldwide)
    remote_unspecified  remote, no stated scope
    regional            no city found, but the home region (e.g. Ontario) is named
    unknown             nothing recognizable ("2 Locations", empty)
    elsewhere           only places outside the area (or remote limited elsewhere)
"""
import csv
import io
import logging
import math
import pickle
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import httpx

from ..config import settings

log = logging.getLogger(__name__)

GEONAMES_URL = "https://download.geonames.org/export/dump/"
FILES = ("cities15000.zip", "admin1CodesASCII.txt", "countryInfo.txt")

# Sort order for jobs: lower is better. "elsewhere" is dropped by default.
RANK = {"local": 0, "remote": 1, "remote_unspecified": 2, "regional": 3, "unknown": 4, "elsewhere": 9}

# GeoNames uses numeric admin1 codes for Canada; job ads use postal abbreviations.
CA_PROVINCES = {"AB": "01", "BC": "02", "MB": "03", "NB": "04", "NL": "05", "NS": "07",
                "ON": "08", "PE": "09", "QC": "10", "SK": "11", "YT": "12", "NT": "13", "NU": "14"}
COUNTRY_ALIASES = {
    "usa": "US", "u.s.": "US", "u.s.a.": "US", "united states of america": "US", "america": "US",
    "uk": "GB", "u.k.": "GB", "england": "GB", "scotland": "GB", "wales": "GB",
    "great britain": "GB", "britain": "GB", "northern ireland": "GB",
    "holland": "NL", "the netherlands": "NL", "czechia": "CZ", "korea": "KR", "south korea": "KR",
    "uae": "AE", "turkiye": "TR",
}
CONTINENT_ALIASES = {
    "north america": {"NA"}, "americas": {"NA", "SA"}, "latam": {"SA", "NA"},
    "latin america": {"SA", "NA"}, "south america": {"SA"},
    "europe": {"EU"}, "emea": {"EU", "AF", "AS"}, "eu": {"EU"},
    "apac": {"AS", "OC"}, "asia": {"AS"}, "oceania": {"OC"}, "africa": {"AF"},
}
_REMOTE = re.compile(r"\bremote\b|work from home|\bwfh\b|\bdistributed\b|\btelecommute", re.I)
_ANYWHERE = re.compile(r"\bworldwide\b|\banywhere\b|\bglobal(?:ly)?\b|\binternational\b", re.I)
_NOISE_WORDS = re.compile(
    r"\b(?:remote|hybrid|on-?site|in-?office|office|headquarters|hq|greater|metropolitan|metro|"
    r"bay area|area|region|city of|downtown|work from home|wfh|first|only|based|optional|"
    r"full[- ]time|part[- ]time|flexible|relocation|or)\b", re.I)


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower().strip()


@dataclass(frozen=True)
class City:
    name: str
    lat: float
    lon: float
    cc: str
    admin1: str
    population: int


@dataclass
class LocationMatch:
    bucket: str
    distance_km: float | None = None
    place: str | None = None

    @property
    def rank(self) -> int:
        return RANK[self.bucket]


@dataclass
class _Segment:
    cities: list[City] = field(default_factory=list)
    countries: set[str] = field(default_factory=set)
    regions: set[tuple[str, str]] = field(default_factory=set)
    # 2-3 letter codes that are both a country and a region, e.g. "CA"
    # (Canada / California): decided once the city is known.
    ambiguous: set[str] = field(default_factory=set)


def haversine_km(a: City, b: City) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a.lat, a.lon, b.lat, b.lon))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


class GeoIndex:
    def __init__(self, data_dir: Path):
        self.cities_by_name: dict[str, list[City]] = {}
        self.countries: dict[str, str] = {}          # name/alias/code -> ISO2
        self.continent: dict[str, str] = {}          # ISO2 -> continent code
        self.country_names: dict[str, str] = {}      # ISO2 -> name
        self.regions: dict[str, set[tuple[str, str]]] = {}   # name/abbr -> {(cc, admin1)}
        self.region_names: dict[tuple[str, str], str] = {}
        self._load(data_dir)

    # ------------------------------------------------------------------ load
    def _load(self, d: Path):
        for line in (d / "countryInfo.txt").read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            cols = line.split("\t")
            iso2, iso3, name, continent = cols[0], cols[1], cols[4], cols[8]
            self.countries[_ascii(name)] = iso2
            self.countries[iso2.lower()] = iso2
            self.countries[iso3.lower()] = iso2
            self.continent[iso2] = continent
            self.country_names[iso2] = name
        self.countries.update(COUNTRY_ALIASES)

        for line in (d / "admin1CodesASCII.txt").read_text(encoding="utf-8").splitlines():
            code, name, ascii_name, _ = line.split("\t")
            cc, admin1 = code.split(".", 1)
            self.region_names[(cc, admin1)] = ascii_name
            for n in {_ascii(name), _ascii(ascii_name)}:
                self.regions.setdefault(n, set()).add((cc, admin1))
            if cc == "US" and len(admin1) == 2:  # US admin1 codes are the state abbreviations
                self.regions.setdefault(admin1.lower(), set()).add((cc, admin1))
        for abbr, code in CA_PROVINCES.items():
            self.regions.setdefault(abbr.lower(), set()).add(("CA", code))

        with zipfile.ZipFile(d / "cities15000.zip") as zf:
            with zf.open("cities15000.txt") as fh:
                reader = csv.reader(io.TextIOWrapper(fh, encoding="utf-8"), delimiter="\t",
                                    quoting=csv.QUOTE_NONE)
                for row in reader:
                    city = City(row[2], float(row[4]), float(row[5]), row[8], row[10], int(row[14] or 0))
                    names = {_ascii(row[1]), _ascii(row[2])}
                    for alt in row[3].split(","):
                        # Skip airport/other codes ("YYZ") and non-Latin names.
                        if alt.isascii() and len(alt) >= 3 and not (alt.isupper() and len(alt) <= 4) \
                                and not any(ch.isdigit() for ch in alt):
                            names.add(alt.lower())
                    for n in names:
                        if n:
                            self.cities_by_name.setdefault(n, []).append(city)

    # ----------------------------------------------------------------- parse
    def _tokens(self, segment: str) -> list[str]:
        parts = re.split(r"\s*(?:,|\(|\)|\s-\s|\s–\s|\s—\s|:)\s*", segment)
        out = []
        for p in parts:
            p = " ".join(_NOISE_WORDS.sub(" ", p).split())
            if p:
                out.append(p)
        return out

    def _match_token(self, t: str, seg: _Segment, candidates: list[City]) -> bool:
        hit = False
        if t in self.countries:
            if len(t) <= 3 and t in self.regions:
                seg.ambiguous.add(self.countries[t])
            else:
                seg.countries.add(self.countries[t])
            hit = True
        if t in self.regions:
            seg.regions |= self.regions[t]
            hit = True
        if t in self.cities_by_name:
            candidates += self.cities_by_name[t]
            hit = True
        return hit

    def _match_words(self, t: str, seg: _Segment, candidates: list[City]):
        """Fallback for tokens like "in canada" / "toronto ontario": look at word
        n-grams, but only for full names (no 2-3 letter codes) and sizeable
        cities, so ordinary words aren't mistaken for places."""
        words = t.split()
        for n in (3, 2, 1):
            for i in range(len(words) - n + 1):
                g = " ".join(words[i:i + n])
                # Short codes only right after "in": "Remote in US", "based in UK".
                if len(g) < 4:
                    if n == 1 and i > 0 and words[i - 1] == "in" and g in self.countries:
                        seg.countries.add(self.countries[g])
                    continue
                if g in self.countries:
                    seg.countries.add(self.countries[g])
                if g in self.regions:
                    seg.regions |= self.regions[g]
                big = [c for c in self.cities_by_name.get(g, []) if c.population >= 50_000]
                candidates += big

    _WORKDAY_CODE = re.compile(r"^([a-z]{2})-([a-z0-9]{1,3})-(.+)$")  # "CA-ON-Toronto"

    def _parse_segment(self, segment: str) -> _Segment:
        seg = _Segment()
        m = self._WORKDAY_CODE.match(segment.strip())
        if m:
            segment = f"{m.group(3)}, {m.group(2)}, {m.group(1)}"
        tokens = self._tokens(segment)
        candidates: list[City] = []
        for t in tokens:
            if not self._match_token(t, seg, candidates):
                self._match_words(t, seg, candidates)
        if seg.ambiguous:
            # "San Francisco, CA" -> California; "Toronto, CA" -> Canada.
            matched = {c.cc for c in candidates} & seg.ambiguous
            in_region = any((c.cc, c.admin1) in seg.regions for c in candidates)
            if matched and not (in_region and not seg.countries):
                seg.countries |= matched
            elif not candidates:
                seg.countries |= seg.ambiguous  # "Remote - CA": no city to decide by
        named_countries = set(seg.countries)
        if named_countries:
            # "Ontario, Canada" must not resolve to Ontario, California.
            candidates = [c for c in candidates if c.cc in named_countries]
        if candidates:
            def score(c: City):
                s = math.log10(c.population + 10)
                if c.cc in seg.countries:
                    s += 5
                if (c.cc, c.admin1) in seg.regions:
                    s += 5
                return s
            best = max(candidates, key=score)
            seg.cities.append(best)
            seg.countries.add(best.cc)
        return seg

    def parse(self, location: str) -> tuple[list[_Segment], bool, set[str], set[str]]:
        """-> (segments, is_remote, scope_countries, scope_continents)"""
        text = _ascii(location)
        remote = bool(_REMOTE.search(text))
        continents: set[str] = set()
        for alias, codes in CONTINENT_ALIASES.items():
            if re.search(rf"\b{re.escape(alias)}\b", text):
                continents |= codes
        if _ANYWHERE.search(text):
            continents.add("*")
            remote = True
        segments = [self._parse_segment(s) for s in re.split(r"\s*(?:;|\||/|\bor\b|·|•|\n)\s*", text) if s.strip()]
        countries = set().union(*(s.countries for s in segments)) if segments else set()
        return segments, remote, countries, continents

    def geocode(self, location: str) -> City | None:
        segments, *_ = self.parse(location)
        return next((s.cities[0] for s in segments if s.cities), None)


@dataclass
class HomeArea:
    """The user's area, from discovery.json:
        "home": {"location": "Toronto, ON, Canada", "radius_km": 50,
                 "remote": "country" | "anywhere" | "none", "keep_unknown": true}
    """
    city: City
    label: str
    radius_km: float = 50
    remote: str = "country"
    keep_unknown: bool = True
    geo: GeoIndex | None = None
    # raw location -> normalized string, from the LLM fallback (geo_llm.py)
    overrides: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_config(cls, cfg: dict | None, geo: "GeoIndex | None" = None) -> "HomeArea | None":
        if not cfg or not cfg.get("location"):
            return None
        geo = geo or load_index()
        if geo is None:
            return None
        city = geo.geocode(cfg["location"])
        if not city:
            log.warning("home location %r not recognized; location focus disabled", cfg["location"])
            return None
        region = geo.region_names.get((city.cc, city.admin1), "")
        label = ", ".join(p for p in (city.name, region, geo.country_names.get(city.cc, city.cc)) if p)
        return cls(city, label, float(cfg.get("radius_km", 50)), cfg.get("remote", "country"),
                   bool(cfg.get("keep_unknown", True)), geo)

    @property
    def country(self) -> str:
        return self.city.cc

    def classify(self, location: str | None) -> LocationMatch:
        if not location or not location.strip():
            return LocationMatch("unknown")
        location = self.overrides.get(location.strip(), location)
        segments, remote, countries, continents = self.geo.parse(location)

        nearest: tuple[float, City] | None = None
        for seg in segments:
            for c in seg.cities:
                d = haversine_km(self.city, c)
                if nearest is None or d < nearest[0]:
                    nearest = (d, c)
        if nearest and nearest[0] <= self.radius_km:
            return LocationMatch("local", round(nearest[0], 1), nearest[1].name)

        if remote:
            home_continent = self.geo.continent.get(self.country)
            scoped = bool(continents) or bool(countries)
            if "*" in continents or self.country in countries or home_continent in continents:
                return LocationMatch("remote", None, "remote")
            if not scoped:
                return LocationMatch("remote_unspecified", None, "remote")
            return LocationMatch("elsewhere", None, f"remote ({', '.join(sorted(countries | continents))})")

        if nearest:
            return LocationMatch("elsewhere", round(nearest[0], 1), nearest[1].name)
        home_region = (self.city.cc, self.city.admin1)
        if any(home_region in s.regions for s in segments):
            return LocationMatch("regional")
        if countries and self.country not in countries:
            return LocationMatch("elsewhere", None, ", ".join(sorted(countries)))
        # Only a state/province we know, in another country ("Starbase, TX").
        region_countries = {cc for s in segments for cc, _ in s.regions}
        if region_countries and self.country not in region_countries:
            return LocationMatch("elsewhere", None, ", ".join(sorted(region_countries)))
        return LocationMatch("unknown")

    def keep(self, match: LocationMatch) -> bool:
        if match.bucket == "elsewhere":
            return self.remote == "anywhere" and (match.place or "").startswith("remote")
        if match.bucket in ("remote", "remote_unspecified"):
            return self.remote != "none"
        if match.bucket == "unknown":
            return self.keep_unknown
        return True


def ensure_data(data_dir: Path) -> bool:
    data_dir.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        path = data_dir / name
        if path.is_file() and path.stat().st_size > 0:
            continue
        log.info("downloading GeoNames %s (one-time)", name)
        try:
            resp = httpx.get(GEONAMES_URL + name, timeout=120, follow_redirects=True)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("could not download GeoNames %s: %s", name, exc)
            return False
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(resp.content)
        tmp.replace(path)
    return True


INDEX_VERSION = 1


@lru_cache(maxsize=1)
def load_index() -> GeoIndex | None:
    """Build once from the GeoNames files (~10s), then load a pickled copy
    (~1-2s). The pickle is our own file in our data dir, rebuilt if stale."""
    data_dir = Path(settings.geonames_dir)
    if not ensure_data(data_dir):
        log.warning("GeoNames data unavailable; location focus disabled")
        return None
    cache = data_dir / f"index.v{INDEX_VERSION}.pickle"
    newest_source = max((data_dir / f).stat().st_mtime for f in FILES)
    if cache.is_file() and cache.stat().st_mtime >= newest_source:
        try:
            with cache.open("rb") as fh:
                return pickle.load(fh)
        except Exception as exc:
            log.warning("rebuilding geo index cache (%s)", exc)
    index = GeoIndex(data_dir)
    tmp = cache.with_suffix(".part")
    with tmp.open("wb") as fh:
        pickle.dump(index, fh, protocol=pickle.HIGHEST_PROTOCOL)
    tmp.replace(cache)
    return index
