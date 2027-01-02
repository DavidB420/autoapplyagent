import asyncio
import json
import os
import tempfile

# Never touch ./data/job_agent.db from tests, even from a router a fixture forgot to patch.
# A temp file rather than in-memory: some code reads the database from worker threads.
_DB_DIR = tempfile.TemporaryDirectory(prefix="autoapply-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_DB_DIR.name}/test.db"
from pathlib import Path
from urllib.parse import urlparse

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings, settings
from app.db import Base, engine as app_engine, init_db
from app.models import CandidateDocument, CandidateProfile
from app.services.llm import AnswerResult

FIXTURES = Path(__file__).parent / "fixtures" / "ats"


@pytest.fixture
def db_factory(monkeypatch, tmp_path):
    """In-memory database shared by the API and worker, and a temp data dir."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    import app.api.answer_bank as bank_api
    import app.api.applications as api
    import app.services.worker as worker
    monkeypatch.setattr(api, "SessionLocal", factory)
    monkeypatch.setattr(bank_api, "SessionLocal", factory)
    monkeypatch.setattr(worker, "SessionLocal", factory)
    monkeypatch.setattr(Settings, "data_dir", property(lambda self: tmp_path))
    monkeypatch.setattr(settings, "apply_delay_min_seconds", 0)
    monkeypatch.setattr(settings, "apply_delay_max_seconds", 0)
    monkeypatch.setattr(settings, "auto_submit", False)
    yield factory
    engine.dispose()


@pytest.fixture
def fresh_db():
    """Empty tables in the app's own (throwaway) database, for code using app.db.SessionLocal."""
    assert (app_engine.url.database or "").startswith(_DB_DIR.name), "refusing to wipe a real database"
    Base.metadata.drop_all(bind=app_engine)
    init_db()
    yield


@pytest.fixture
def candidate(db_factory, tmp_path):
    """A candidate profile plus a stored resume document."""
    db = db_factory()
    profile = CandidateProfile(
        full_name="Casey Example", email="casey@example.com", phone="555-0100", location="Toronto, ON",
        resume_text="Casey Example. Software Engineer at Acme since 2021. Python, SQL.",
        profile_json=json.dumps({
            "contact": {"country": "Canada"},
            "work_authorization": {"authorized_to_work": True, "requires_sponsorship": False},
            "experience": [
                {"company": "Acme", "title": "Software Engineer", "start_date": "2021-06", "end_date": "Present",
                 "highlights": ["Built services"]},
                {"company": "Globex", "title": "Intern", "start_date": "May 2019", "end_date": "Aug 2019"},
            ],
            "education": [{"institution": "University of Toronto", "degree": "Bachelor's Degree",
                           "field": "Computer Science", "end_date": "May 2020"}],
        }),
    )
    db.add(profile)
    (tmp_path / "documents").mkdir(exist_ok=True)
    (tmp_path / "documents" / "resume.pdf").write_bytes(b"%PDF-1.4 fake resume")
    db.add(CandidateDocument(original_filename="resume.pdf", stored_filename="resume.pdf", document_type="resume",
                             size_bytes=20, sha256="0" * 64))
    db.commit()
    db.close()
    return profile


class FakeLLM:
    """Deterministic stand-in for LLMClient.answer()."""

    def __init__(self):
        self.questions = []

    async def answer(self, question, context, options=None):
        self.questions.append(question)
        q = question.lower()
        if options:
            for keyword, pick in (("hear", "LinkedIn"), ("years", "5+")):
                if keyword in q:
                    return AnswerResult(pick, "llm", False, "fake")
            return AnswerResult(options[0], "llm", False, "fake")
        return AnswerResult("I enjoy building reliable software.", "llm", False, "fake")

    async def generate_cover_letter(self, candidate_context, job_description, base_letter=None):
        assert "Candidate:" in candidate_context
        assert job_description
        return "Hiring Team,\n\nI am applying based only on the included, verified experience.\n\nCasey"


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            p.chromium.launch().close()
        return True
    except Exception:
        return False


CHROMIUM = _chromium_available()
needs_chromium = pytest.mark.skipif(not CHROMIUM, reason="Chromium cannot launch here (run in the Playwright Docker image)")


async def fixture_context(browser, ats: str):
    """Browser context that serves tests/fixtures/ats/<ats>/ for every URL.

    The job page is served at the requested URL; fixture pages navigate to /fx/<name>.
    """
    folder = FIXTURES / ats
    context = await browser.new_context()

    async def handler(route):
        path = urlparse(route.request.url).path
        if path.startswith("/fx/"):
            name = path[len("/fx/"):]
            file = folder / (name if "." in name else f"{name}.html")
        else:
            file = folder / "job.html"
        if not file.is_file():
            await route.fulfill(status=404, body="not found")
            return
        ctype = "application/javascript" if file.suffix == ".js" else "text/html"
        await route.fulfill(status=200, body=file.read_text(encoding="utf-8"), content_type=ctype)

    await context.route("**/*", handler)
    return context


def run(coro):
    return asyncio.run(coro)
