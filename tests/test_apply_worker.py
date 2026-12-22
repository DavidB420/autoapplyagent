"""Worker state flow against a scripted adapter (no browser needed)."""
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import app.services.worker as worker_mod
from app.ats.base import ApplicationResult, FieldType, FormField, NeedsHuman, StepResult
from app.config import settings
from app.main import app as fastapi_app
from app.models import Application, ApplicationEvent, ApplicationStatus as S, CandidateDocument
from app.services.worker import ApplicationWorker
from conftest import FakeLLM, run

URL = "https://acme.wd5.myworkdayjobs.com/External/job/Remote/Engineer_JR1"

PAGES = [
    (StepResult.NEXT_PAGE, [FormField("fn", "First Name", FieldType.TEXT, True, section="My Information"),
                            FormField("src", "How Did You Hear About Us?", FieldType.SELECT, True,
                                      ["Job Board", "LinkedIn"], section="My Information")]),
    (StepResult.NEXT_PAGE, [FormField("tc", "I consent to the terms and conditions", FieldType.CHECKBOX, True,
                                      section="Voluntary Disclosures")]),
    (StepResult.REVIEW_PAGE, []),
]


class FakePage:
    frames = []

    async def screenshot(self, path, full_page=True):
        open(path, "wb").write(b"png")

    async def close(self):
        pass


class ScriptedAdapter:
    name = "workday"

    def __init__(self, pages=PAGES, blocker_on_auth=None):
        self.page = FakePage()
        self.pages = pages
        self.index = 0
        self.filled = {}
        self.submitted = False
        self.entries_added = 0
        self.blocker_on_auth = blocker_on_auth

    def tenant(self):
        return "acme"

    async def open(self, url):
        pass

    async def ensure_authenticated(self, store):
        if self.blocker_on_auth:
            reason, self.blocker_on_auth = self.blocker_on_auth, None
            raise NeedsHuman(reason)

    async def current_step(self):
        return StepResult.SUBMITTED if self.submitted else self.pages[self.index][0]

    async def section(self):
        return None

    async def extract_fields(self):
        return [FormField(**vars(f)) for f in self.pages[self.index][1]]

    async def fill(self, field, value):
        self.filled[field.label] = value

    async def add_entries(self, wanted):
        self.entries_added += sum(wanted.values())
        return wanted

    async def advance(self):
        self.index += 1
        return self.pages[self.index][0]

    async def submit(self):
        self.submitted = True
        return ApplicationResult(True, "APP-1", "confirmed")

    async def detect_blocker(self):
        return None


class FakeBrowser:
    async def new_page(self):
        return FakePage()


@pytest.fixture
def setup(db_factory, candidate, monkeypatch):
    adapters = []

    def make(ats, page, url, has_resume=False):
        adapter = ScriptedAdapter(**setup_kwargs)
        adapters.append(adapter)
        return adapter

    setup_kwargs = {}
    monkeypatch.setattr(worker_mod, "make_adapter", make)
    monkeypatch.setattr(settings, "credentials_key", Fernet.generate_key().decode())
    w = ApplicationWorker()
    w.browser = FakeBrowser()
    w.llm = FakeLLM()
    client = TestClient(fastapi_app)
    return w, client, db_factory, adapters, setup_kwargs


def status(db_factory, app_id):
    return db_factory().get(Application, app_id).status


def test_review_mode_full_flow(setup):
    w, client, db, adapters, _ = setup
    app_id = client.post("/applications/requests", json={"url": URL}).json()["id"]

    assert run(w.process_one())
    assert status(db, app_id) == "NEEDS_REVIEW"  # page 2: consent checkbox
    adapter = adapters[0]
    assert adapter.filled == {"First Name": "Casey", "How Did You Hear About Us?": "LinkedIn"}

    # Paused: nothing happens until approve; no other application starts.
    assert not run(w.process_one())
    fields = client.get(f"/applications/{app_id}/fields").json()
    consent = next(f for f in fields if f["needs_review"])
    assert consent["label"].startswith("I consent")
    client.patch(f"/applications/{app_id}/fields/{consent['id']}", json={"answer": "true"})
    client.post(f"/applications/{app_id}/approve")

    assert run(w.process_one())
    assert status(db, app_id) == "AWAITING_APPROVAL"
    assert adapter.filled["I consent to the terms and conditions"] == "true"
    assert not adapter.submitted

    client.post(f"/applications/{app_id}/approve")
    assert run(w.process_one())
    row = db().get(Application, app_id)
    assert row.status == "SUBMITTED" and row.external_application_id == "APP-1"
    assert w.session is None
    shots = client.get(f"/applications/{app_id}/screenshots").json()
    assert len(shots) >= 3

    path = [e.to_status for e in db().query(ApplicationEvent).filter_by(application_id=app_id).order_by(ApplicationEvent.id)]
    assert path == ["BROWSER_STARTED", "QUESTIONS_EXTRACTED", "ANSWERS_GENERATED", "FORM_FILLED",
                    "QUESTIONS_EXTRACTED", "ANSWERS_GENERATED", "NEEDS_REVIEW", "ANSWERS_GENERATED", "FORM_FILLED",
                    "QUESTIONS_EXTRACTED", "ANSWERS_GENERATED", "FORM_FILLED", "AWAITING_APPROVAL",
                    "SUBMITTING", "SUBMITTED"]


def test_dry_run_fills_nothing(setup):
    w, client, db, adapters, _ = setup
    app_id = client.post("/applications/requests", json={"url": URL, "mode": "dry_run"}).json()["id"]
    run(w.process_one())
    assert status(db, app_id) == "DRY_RUN_COMPLETE"
    assert adapters[0].filled == {}
    labels = {f["label"]: f["answer"] for f in client.get(f"/applications/{app_id}/fields").json()}
    assert labels == {
        "First Name": "Casey",
        "How Did You Hear About Us?": "LinkedIn",
        "I consent to the terms and conditions": None,
    }
    assert adapters[0].index == 2
    assert len([e for e in db().query(ApplicationEvent).filter_by(application_id=app_id)
                if e.to_status == "QUESTIONS_EXTRACTED"]) == 3
    shots = client.get(f"/applications/{app_id}/screenshots").json()
    assert len(shots) >= 4 and any("dry-run-page" in shot["name"] for shot in shots)


def test_generated_cover_letter_is_saved_and_approved_before_form_fill(setup):
    w, client, db, adapters, _ = setup
    app_id = client.post(
        "/applications/requests",
        json={"url": URL, "generate_cover_letter": True},
    ).json()["id"]

    assert run(w.process_one())
    assert status(db, app_id) == "NEEDS_REVIEW"
    assert adapters and adapters[0].filled == {}
    fields = client.get(f"/applications/{app_id}/fields").json()
    letter = next(f for f in fields if f["label"] == "Generated cover letter")
    assert letter["needs_review"] and "verified experience" in letter["answer"]
    row = db().get(Application, app_id)
    document = db().get(CandidateDocument, row.generated_cover_letter_id)
    assert document.generated and document.application_id == app_id
    assert document.document_text() == letter["answer"]

    assert client.patch(
        f"/applications/{app_id}/fields/{letter['id']}", json={}
    ).status_code == 200
    assert client.post(f"/applications/{app_id}/approve").status_code == 200
    assert run(w.process_one())
    assert status(db, app_id) == "NEEDS_REVIEW"
    assert adapters and adapters[0].filled["First Name"] == "Casey"


def test_generated_cover_letter_edit_updates_saved_document(setup):
    w, client, db, _, _ = setup
    app_id = client.post(
        "/applications/requests",
        json={"url": URL, "generate_cover_letter": True},
    ).json()["id"]
    run(w.process_one())
    field = next(
        f for f in client.get(f"/applications/{app_id}/fields").json()
        if f["label"] == "Generated cover letter"
    )
    edited = "Hiring Team,\n\nReviewed and edited by a person.\n\nCasey"
    response = client.patch(
        f"/applications/{app_id}/fields/{field['id']}",
        json={"answer": edited},
    )
    assert response.status_code == 200
    app_row = db().get(Application, app_id)
    assert db().get(
        CandidateDocument, app_row.generated_cover_letter_id
    ).document_text() == edited


def test_dry_run_never_adds_entries_uploads_or_submits(setup):
    w, client, db, adapters, kwargs = setup
    kwargs["pages"] = [
        (StepResult.NEXT_PAGE, [
            FormField("resume", "Resume/CV", FieldType.FILE, True),
            FormField("job", "Job Title", FieldType.TEXT, True, group="workExperience-1"),
        ]),
        PAGES[2],
    ]
    app_id = client.post("/applications/requests", json={"url": URL, "mode": "dry_run"}).json()["id"]
    run(w.process_one())
    assert status(db, app_id) == "DRY_RUN_COMPLETE"
    assert adapters[0].filled == {}
    assert adapters[0].entries_added == 0
    assert not adapters[0].submitted


def test_auto_mode_stops_for_approval_when_answers_are_not_high_confidence(setup, monkeypatch):
    w, client, db, adapters, kwargs = setup
    monkeypatch.setattr(settings, "auto_submit", True)
    kwargs["pages"] = [PAGES[0], PAGES[2]]
    app_id = client.post("/applications/requests", json={"url": URL, "mode": "auto"}).json()["id"]
    run(w.process_one())
    # "How did you hear" came from the LLM (medium) -> human approval still required
    assert status(db, app_id) == "AWAITING_APPROVAL"


def test_auto_mode_submits_when_everything_is_high_confidence(setup, monkeypatch):
    w, client, db, adapters, kwargs = setup
    monkeypatch.setattr(settings, "auto_submit", True)
    kwargs["pages"] = [(StepResult.NEXT_PAGE, [FormField("fn", "First Name", FieldType.TEXT, True)]), PAGES[2]]
    app_id = client.post("/applications/requests", json={"url": URL, "mode": "auto"}).json()["id"]
    run(w.process_one())
    assert status(db, app_id) == "SUBMITTED"


def test_needs_human_then_resume(setup):
    w, client, db, adapters, kwargs = setup
    kwargs["blocker_on_auth"] = "CAPTCHA shown"
    kwargs["pages"] = [PAGES[0], PAGES[2]]
    app_id = client.post("/applications/requests", json={"url": URL}).json()["id"]
    run(w.process_one())
    row = db().get(Application, app_id)
    assert row.status == "NEEDS_HUMAN" and row.error == "CAPTCHA shown"
    client.post(f"/applications/{app_id}/approve")
    run(w.process_one())
    assert status(db, app_id) == "AWAITING_APPROVAL"


def test_cancel_while_paused_closes_session(setup):
    w, client, db, adapters, _ = setup
    app_id = client.post("/applications/requests", json={"url": URL}).json()["id"]
    run(w.process_one())
    assert w.session is not None
    client.post(f"/applications/{app_id}/cancel")
    run(w.process_one())
    assert w.session is None and status(db, app_id) == "FAILED"


def test_timeout_closes_page_and_approve_restarts_with_saved_answers(setup, monkeypatch):
    w, client, db, adapters, kwargs = setup
    kwargs["pages"] = [PAGES[0], PAGES[2]]
    app_id = client.post("/applications/requests", json={"url": URL}).json()["id"]
    run(w.process_one())
    assert status(db, app_id) == "AWAITING_APPROVAL"
    monkeypatch.setattr(settings, "paused_session_timeout_minutes", 0)
    w.session.paused_at -= 1
    run(w.process_one())
    assert w.session is None and "approve restarts" in db().get(Application, app_id).error

    client.post(f"/applications/{app_id}/approve")
    run(w.process_one())  # requeue
    assert status(db, app_id) == "QUEUED"
    run(w.process_one())  # re-run: same answers + earlier approval -> submits
    assert status(db, app_id) == "SUBMITTED"
    assert len(adapters) == 2 and adapters[1].submitted


def test_daily_cap(setup, monkeypatch):
    w, client, db, adapters, kwargs = setup
    monkeypatch.setattr(settings, "max_applications_per_day", 0)
    app_id = client.post("/applications/requests", json={"url": URL}).json()["id"]
    assert not run(w.process_one())
    assert status(db, app_id) == "QUEUED"


def test_paused_application_blocks_other_starts_after_page_timeout(setup, monkeypatch):
    w, client, db, adapters, kwargs = setup
    kwargs["pages"] = [PAGES[0], PAGES[2]]
    first = client.post("/applications/requests", json={"url": URL}).json()["id"]
    second = client.post("/applications/requests", json={"url": URL + "2"}).json()["id"]
    run(w.process_one())
    assert status(db, first) == "AWAITING_APPROVAL"

    monkeypatch.setattr(settings, "paused_session_timeout_minutes", 0)
    w.session.paused_at -= 1
    run(w.process_one())
    assert w.session is None
    assert not run(w.process_one())
    assert status(db, second) == "QUEUED" and len(adapters) == 1


def test_restart_recovery(setup):
    w, client, db, adapters, _ = setup
    from app.services.state_machine import transition
    a = client.post("/applications/requests", json={"url": URL}).json()["id"]
    b = client.post("/applications/requests", json={"url": URL + "2"}).json()["id"]
    s = db()
    for app_id, path in ((a, [S.BROWSER_STARTED, S.QUESTIONS_EXTRACTED]),
                         (b, [S.BROWSER_STARTED, S.QUESTIONS_EXTRACTED, S.ANSWERS_GENERATED, S.FORM_FILLED,
                              S.SUBMITTING])):
        row = s.get(Application, app_id)
        for target in path:
            transition(s, row, target)
    w._recover_interrupted()
    assert status(db, a) == "QUEUED"
    assert status(db, b) == "NEEDS_HUMAN"  # submit outcome unknown: never auto-retried


def test_answers_approved_once_are_reused_on_the_next_application(setup):
    w, client, db, adapters, kwargs = setup
    from app.models import AnswerBankEntry
    question = FormField("q", "What is your preferred working arrangement?", FieldType.TEXT, True)
    kwargs["pages"] = [(StepResult.NEXT_PAGE, [question]), PAGES[2]]

    # First application: the LLM proposes, a person replaces the answer during review.
    first = client.post("/applications/requests", json={"url": URL}).json()["id"]
    run(w.process_one())
    assert status(db, first) == "AWAITING_APPROVAL"
    fid = client.get(f"/applications/{first}/fields").json()[0]["id"]
    client.patch(f"/applications/{first}/fields/{fid}", json={"answer": "Hybrid, 2 days on site"})
    client.post(f"/applications/{first}/cancel")
    run(w.process_one())

    # Second application at another employer: same question, answered from the bank.
    w.llm = FakeLLM()
    second = client.post("/applications/requests", json={"url": URL.replace("acme", "globex")}).json()["id"]
    run(w.process_one())
    assert status(db, second) == "AWAITING_APPROVAL"
    field = client.get(f"/applications/{second}/fields").json()[0]
    assert (field["answer"], field["answer_source"], field["confidence"]) == ("Hybrid, 2 days on site", "bank", "high")
    assert w.llm.questions == []
    assert adapters[-1].filled == {"What is your preferred working arrangement?": "Hybrid, 2 days on site"}
    assert db().query(AnswerBankEntry).one().times_reused == 1


def test_submission_banks_llm_answers_unapproved(setup):
    w, client, db, adapters, kwargs = setup
    from app.models import AnswerBankEntry
    kwargs["pages"] = [PAGES[0], PAGES[2]]
    app_id = client.post("/applications/requests", json={"url": URL}).json()["id"]
    run(w.process_one())
    client.post(f"/applications/{app_id}/approve")
    run(w.process_one())
    assert status(db, app_id) == "SUBMITTED"
    entries = db().query(AnswerBankEntry).all()
    # "First Name" came from the profile and is not banked; the LLM answer is, unapproved.
    assert [(e.question, e.answer, e.approved_by_human) for e in entries] == \
        [("How Did You Hear About Us?", "LinkedIn", False)]
