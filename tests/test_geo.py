import zipfile

import pytest

from app.discovery.base import DiscoveredJob, SearchQuery
from app.discovery.geo import GeoIndex, HomeArea
from app.discovery.service import DiscoveryService, Filters

# A tiny synthetic GeoNames-format dataset, used ONLY by these tests so they run
# offline. At runtime the app downloads the full GeoNames world dataset
# (~34k cities, every country) and works for any home location.
# name, alternates, lat, lon, country, admin1, population
CITIES = [
    ("Toronto", "TO,YYZ,Toronto", 43.70, -79.42, "CA", "08", 2_600_000),
    ("Mississauga", "", 43.58, -79.66, "CA", "08", 700_000),
    ("Markham", "", 43.87, -79.26, "CA", "08", 330_000),
    ("Ottawa", "", 45.41, -75.70, "CA", "08", 810_000),
    ("London", "", 42.98, -81.23, "CA", "08", 350_000),
    ("London", "Londres", 51.51, -0.13, "GB", "ENG", 8_900_000),
    ("Ontario", "", 34.06, -117.65, "US", "CA", 175_000),
    ("Santa Clara", "", 37.35, -121.96, "US", "CA", 127_000),
    ("Santa Clara", "", 22.41, -79.96, "CU", "16", 250_000),
    ("New York City", "New York,NYC", 40.71, -74.01, "US", "NY", 8_800_000),
    ("Berlin", "", 52.52, 13.41, "DE", "16", 3_400_000),
    ("Seattle", "", 47.61, -122.33, "US", "WA", 750_000),
    ("Bellevue", "", 47.61, -122.20, "US", "WA", 150_000),
    ("Portland", "", 45.52, -122.68, "US", "OR", 650_000),
    ("Calgary", "", 51.05, -114.07, "CA", "01", 1_300_000),
    ("San Francisco", "", 37.77, -122.42, "US", "CA", 870_000),
    ("Airdrie", "", 51.29, -114.01, "CA", "01", 75_000),
    ("Edmonton", "", 53.55, -113.49, "CA", "01", 1_000_000),
]
ADMIN1 = [("CA.08", "Ontario"), ("CA.01", "Alberta"), ("US.WA", "Washington"), ("US.OR", "Oregon"), ("US.CA", "California"), ("US.NY", "New York"),
          ("GB.ENG", "England"), ("CU.16", "Villa Clara"), ("DE.16", "Berlin")]
COUNTRIES = [("CA", "CAN", "Canada", "NA"), ("US", "USA", "United States", "NA"),
             ("GB", "GBR", "United Kingdom", "EU"), ("CU", "CUB", "Cuba", "NA"),
             ("DE", "DEU", "Germany", "EU")]


@pytest.fixture(scope="module")
def geo(tmp_path_factory):
    d = tmp_path_factory.mktemp("geonames")
    rows = []
    for i, (name, alts, lat, lon, cc, a1, pop) in enumerate(CITIES):
        cols = [str(i), name, name, alts, str(lat), str(lon), "P", "PPL", cc, "", a1,
                "", "", "", str(pop), "", "", "", ""]
        rows.append("\t".join(cols))
    with zipfile.ZipFile(d / "cities15000.zip", "w") as zf:
        zf.writestr("cities15000.txt", "\n".join(rows) + "\n")
    (d / "admin1CodesASCII.txt").write_text(
        "\n".join(f"{code}\t{n}\t{n}\t0" for code, n in ADMIN1) + "\n")
    (d / "countryInfo.txt").write_text("#ISO\tISO3\n" + "\n".join(
        f"{iso2}\t{iso3}\t0\tXX\t{name}\tcap\t0\t0\t{cont}" for iso2, iso3, name, cont in COUNTRIES) + "\n")
    return GeoIndex(d)


@pytest.fixture(scope="module")
def home(geo):
    return HomeArea.from_config({"location": "Toronto, ON, Canada", "radius_km": 50}, geo)


def test_home_geocoding(home):
    assert home.city.name == "Toronto" and home.label == "Toronto, Ontario, Canada"


@pytest.mark.parametrize("location,bucket", [
    ("Toronto, ON (Remote)", "local"),
    ("Mississauga, Ontario", "local"),
    ("Hybrid in Markham", "local"),
    ("Greater Toronto Area", "local"),
    ("CA-ON-Toronto", "local"),
    ("New York, NY; Toronto, ON", "local"),
    ("London, ON", "elsewhere"),           # 160 km away
    ("Hybrid - London, UK", "elsewhere"),
    ("US, CA, Santa Clara", "elsewhere"),
    ("Ottawa, Ontario, Canada", "elsewhere"),
    ("Remote - Canada", "remote"),
    ("Remote in Canada", "remote"),
    ("Remote, North America", "remote"),
    ("Worldwide", "remote"),
    ("Remote", "remote_unspecified"),
    ("Remote (US only)", "elsewhere"),
    ("Remote - Europe", "elsewhere"),
    ("Ontario, Canada", "regional"),       # not Ontario, California
    # "CA" = California here (no San Francisco in Canada), Canada for Toronto.
    ("San Francisco, CA", "elsewhere"),
    ("Santa Clara, CA", "elsewhere"),
    ("Toronto, CA", "local"),
    ("San Francisco Bay Area", "elsewhere"),
    ("Remote in US", "elsewhere"),
    ("Redmond, WA", "elsewhere"),          # town not in the data, but WA is a US state
    ("SF (Onsite)", "unknown"),            # nickname: left to the LLM fallback
    ("Remote in Canada or US", "remote"),
    ("2 Locations", "unknown"),
    ("", "unknown"),
])
def test_classify(home, location, bucket):
    assert home.classify(location).bucket == bucket


def test_santa_clara_disambiguation(geo):
    assert geo.geocode("US, CA, Santa Clara").cc == "US"
    assert geo.geocode("Santa Clara, Cuba").cc == "CU"
    assert geo.geocode("London").cc == "GB"           # biggest by default
    assert geo.geocode("London, ON").cc == "CA"


def test_keep_policy(geo):
    strict = HomeArea.from_config({"location": "Toronto", "remote": "none", "keep_unknown": False}, geo)
    assert not strict.keep(strict.classify("Remote - Canada"))
    assert not strict.keep(strict.classify("2 Locations"))
    anywhere = HomeArea.from_config({"location": "Toronto", "remote": "anywhere"}, geo)
    assert anywhere.keep(anywhere.classify("Remote (US only)"))
    assert not anywhere.keep(anywhere.classify("Berlin, Germany"))


def test_filter_records_match_on_job(home):
    f = Filters(home=home)
    job = DiscoveredJob(source="x", source_id="1", title="Engineer", company="A",
                        url="https://a.example/1", location="Mississauga, ON")
    assert f.matches_location(job)
    assert job.location_match == "local" and 20 < job.distance_km < 30
    far = DiscoveredJob(source="x", source_id="2", title="Engineer", company="A",
                        url="https://a.example/2", location="Berlin, Germany")
    assert not f.matches_location(far)


def test_searches_default_to_home_area(home, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "adzuna_app_id", "id")
    monkeypatch.setattr(settings, "adzuna_app_key", "key")
    config = {
        "searches": [{"keywords": "software engineer"},
                     {"keywords": "python developer", "remote": True},
                     {"keywords": "data engineer", "location": "Montreal"}],
        "sources": {"adzuna": {"enabled": True}},
    }
    sources, _ = DiscoveryService().build_sources(config, None, home=home)
    adzuna = sources[0]
    assert adzuna.country == "ca"
    local, remote, explicit = adzuna.searches
    assert (local.location, local.radius_km) == ("Toronto, Ontario, Canada", 50)
    assert remote.location == "" and remote.radius_km is None
    assert explicit.location == "Montreal" and explicit.radius_km is None


def test_saved_jobs_sort_local_first(fresh_db):
    from app.db import SessionLocal
    from app.main import list_jobs
    svc = DiscoveryService()
    for i, (match, dist) in enumerate([("remote", None), ("unknown", None), ("local", 30.0), ("local", 5.0)]):
        job = DiscoveredJob(source="t", source_id=str(i), title=f"Job {i}", company="A",
                            url=f"https://a.example/{i}", location_match=match, distance_km=dist)
        assert svc._insert(job)
    with SessionLocal() as db:
        jobs = list_jobs(source=None, location_match=None, sort="local", limit=10, db=db)
        assert [(j.location_match, j.distance_km) for j in jobs] == [
            ("local", 5.0), ("local", 30.0), ("remote", None), ("unknown", None)]


@pytest.mark.parametrize("home_location,job_location,bucket", [
    ("Seattle, WA", "Bellevue, WA", "local"),
    ("Seattle, WA", "US-WA-Seattle", "local"),
    ("Seattle, WA", "Portland, OR", "elsewhere"),
    ("Seattle, WA", "Remote - US", "remote"),
    ("Seattle, WA", "Remote (Canada)", "elsewhere"),
    ("Calgary, AB", "Airdrie, AB", "local"),
    ("Calgary, AB", "CA-AB-Calgary", "local"),
    ("Calgary, AB", "Edmonton, Alberta", "elsewhere"),
    ("Calgary, AB", "Remote - Canada", "remote"),
    ("Calgary, AB", "Toronto, ON", "elsewhere"),
])
def test_other_home_areas(geo, home_location, job_location, bucket):
    home = HomeArea.from_config({"location": home_location, "radius_km": 50}, geo)
    assert home.classify(job_location).bucket == bucket


def test_reclassify_saved_jobs(home, fresh_db):
    from app.db import SessionLocal
    from app.discovery.service import reclassify_saved_jobs
    from app.models import Job
    with SessionLocal() as db:  # saved before a home was set: no label
        for i, loc in enumerate(["San Francisco, CA", "Toronto, ON", "Remote - Canada"]):
            db.add(Job(external_id=f"t:{i}", title="Engineer", company="X", url=f"https://x/{i}", location=loc))
        db.commit()
    assert reclassify_saved_jobs(home) == 3
    assert reclassify_saved_jobs(home) == 0  # same home: not redone
    with SessionLocal() as db:
        got = {j.location: j.location_match for j in db.query(Job)}
    assert got == {"San Francisco, CA": "elsewhere", "Toronto, ON": "local", "Remote - Canada": "remote"}



# ------------------------------- LLM fallback ------------------------------ #

import json as _json

import httpx

from app.discovery import geo_llm


def fake_llm(answers: dict, calls: list):
    def handler(req):
        sent = _json.loads(_json.loads(req.content)["messages"][1]["content"])
        calls.append(sent)
        reply = [answers.get(loc, {"places": [], "remote": False, "remote_countries": []}) for loc in sent]
        return httpx.Response(200, json={"choices": [{"message": {"content": "```json\n" + _json.dumps({"results": reply}) + "\n```"}}]})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def llm_on(monkeypatch):
    monkeypatch.setattr(geo_llm.settings, "llm_base_url", "http://llm.test/v1/chat/completions")
    monkeypatch.setattr(geo_llm.settings, "llm_model", "test-model")


ANSWERS = {
    "SF (Onsite)": {"places": [{"city": "San Francisco", "region": "California", "country": "US"}], "remote": False},
    "NYC": {"places": [{"city": "New York City", "region": "New York", "country": "US"}], "remote": False},
    "GTA": {"places": [{"city": "Toronto", "region": "Ontario", "country": "CA"}], "remote": False},
    "Remote, NAMER": {"places": [], "remote": True, "remote_countries": ["US", "CA"]},
    # Scope that leaves out the home country: kept as unclear, not dropped.
    "Remote (EST timezone)": {"places": [], "remote": True, "remote_countries": ["US"]},
    "ONSITE": {"places": [], "remote": False, "remote_countries": []},
    # Model invents "remote" for a string that doesn't say so: ignored.
    "NAMER and LatAm": {"places": [{"country": "US"}, {"country": "MX"}], "remote": True,
                        "remote_countries": ["US", "MX"]},
}


async def test_llm_resolves_unknown_locations(geo, fresh_db, llm_on):
    home = HomeArea.from_config({"location": "Toronto, ON, Canada", "radius_km": 50}, geo)
    calls = []
    locs = list(ANSWERS) + ["Toronto, ON"]  # last one GeoNames already knows
    async with fake_llm(ANSWERS, calls) as client:
        # All test strings are sent; "Toronto, ON" is not (GeoNames reads it).
        assert await geo_llm.resolve_unknown(home, locs, client) == len(ANSWERS)
    assert "Toronto, ON" not in calls[0]  # only unknowns are sent
    got = {loc: home.classify(loc).bucket for loc in ANSWERS}
    assert got == {"SF (Onsite)": "elsewhere", "NYC": "elsewhere", "GTA": "local",
                   "Remote, NAMER": "remote", "ONSITE": "unknown", "NAMER and LatAm": "elsewhere",
                   "Remote (EST timezone)": "remote_unspecified"}

    # Cached: a fresh home (new run) needs no LLM call.
    home2 = HomeArea.from_config({"location": "Toronto, ON, Canada", "radius_km": 50}, geo)
    async with fake_llm(ANSWERS, calls) as client:
        assert await geo_llm.resolve_unknown(home2, locs, client) == 0
    assert home2.classify("GTA").bucket == "local"
    assert len(calls) == 1


async def test_no_llm_configured_leaves_unknown(geo, fresh_db, monkeypatch):
    monkeypatch.setattr(geo_llm.settings, "llm_base_url", None)
    home = HomeArea.from_config({"location": "Toronto, ON, Canada", "radius_km": 50}, geo)
    assert await geo_llm.resolve_unknown(home, ["SF (Onsite)"]) == 0
    assert home.classify("SF (Onsite)").bucket == "unknown"


async def test_llm_failure_is_not_cached(geo, fresh_db, llm_on):
    home = HomeArea.from_config({"location": "Toronto, ON, Canada", "radius_km": 50}, geo)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    async with client:
        await geo_llm.resolve_unknown(home, ["SF (Onsite)"], client)
    assert home.classify("SF (Onsite)").bucket == "unknown"
    calls = []
    async with fake_llm(ANSWERS, calls) as client:  # retried later
        await geo_llm.resolve_unknown(home, ["SF (Onsite)"], client)
    assert home.classify("SF (Onsite)").bucket == "elsewhere"


async def test_saved_unknown_jobs_retried_when_llm_comes_back(geo, fresh_db, llm_on, monkeypatch):
    from app.db import SessionLocal
    from app.discovery.service import DiscoveryService
    from app.models import Job
    home = HomeArea.from_config({"location": "Toronto, ON, Canada", "radius_km": 50}, geo)
    with SessionLocal() as db:
        db.add(Job(external_id="t:1", title="Engineer", company="X", url="https://x/1", location="GTA"))
        db.commit()
    down = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    back = fake_llm(ANSWERS, [])  # both clients built before AsyncClient is patched
    monkeypatch.setattr(geo_llm.httpx, "AsyncClient", lambda **kw: down)
    await DiscoveryService._reclassify(home)          # LLM down: stays unknown
    with SessionLocal() as db:
        assert db.query(Job).one().location_match == "unknown"
    monkeypatch.setattr(geo_llm.httpx, "AsyncClient", lambda **kw: back)
    await DiscoveryService._reclassify(home)          # same settings, LLM back: retried
    with SessionLocal() as db:
        assert db.query(Job).one().location_match == "local"
