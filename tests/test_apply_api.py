import json

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.ats.base import NeedsHuman
from app.ats.registry import canonical_apply_job_id, detect_apply_ats
from app.ats.workday import WorkdayAdapter
from app.config import settings
from app.config import Settings
from app.main import app
from app.models import Application, ApplicationField, ApplicationStatus as S, TenantCredential
from app.services.credentials import DbCredentialStore, generate_password
from app.services.state_machine import transition

WD_URL = "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Remote/Software-Engineer_JR12345"


@pytest.fixture
def client(db_factory):
    # No context manager: the lifespan (and so the background worker) does not start.
    return TestClient(app)


def test_request_by_url_creates_job_and_queues(client, db_factory):
    r = client.post("/applications/requests", json={"url": WD_URL})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "QUEUED" and body["mode"] == "review"
    db = db_factory()
    app_row = db.get(Application, body["id"])
    assert app_row.job.ats == "workday" and app_row.job.company == "acme"
    # Same URL again while queued -> conflict, not a duplicate
    assert client.post("/applications/requests", json={"url": WD_URL}).status_code == 409


def test_request_validation(client):
    assert client.post("/applications/requests", json={}).status_code == 422
    r = client.post("/applications/requests", json={"url": "https://boards.greenhouse.io/acme/jobs/1"})
    assert r.status_code == 400 and "No apply adapter" in r.json()["detail"]
    assert client.post("/applications/requests", json={"url": WD_URL, "mode": "auto"}).status_code == 400
    generated = client.post(
        "/applications/requests",
        json={"url": WD_URL, "generate_cover_letter": True},
    )
    assert generated.status_code == 200 and generated.json()["generate_cover_letter"] is True
    r = client.post("/applications/requests", json={"url": WD_URL, "documents": {"resume_id": 999}})
    assert r.status_code == 404


def test_rerequest_after_dry_run_requeues_with_new_mode(client, db_factory):
    app_id = client.post("/applications/requests", json={"url": WD_URL, "mode": "dry_run"}).json()["id"]
    db = db_factory()
    row = db.get(Application, app_id)
    for status in (S.BROWSER_STARTED, S.QUESTIONS_EXTRACTED, S.ANSWERS_GENERATED, S.DRY_RUN_COMPLETE):
        transition(db, row, status)
    r = client.post("/applications/requests", json={"url": WD_URL, "mode": "review"})
    assert r.status_code == 200 and r.json()["status"] == "QUEUED" and r.json()["mode"] == "review"


def _paused_app_with_field(db_factory, client, status=S.NEEDS_REVIEW, **field):
    app_id = client.post("/applications/requests", json={"url": WD_URL}).json()["id"]
    db = db_factory()
    row = db.get(Application, app_id)
    for s in (S.BROWSER_STARTED, S.QUESTIONS_EXTRACTED, S.ANSWERS_GENERATED, status):
        transition(db, row, s)
    defaults = dict(application_id=app_id, signature="sig", field_key="k", label="Country", field_type="select",
                    required=True, options_json=json.dumps(["Canada", "United States of America"]),
                    needs_review=True)
    defaults.update(field)
    rec = ApplicationField(**defaults)
    db.add(rec)
    db.commit()
    return app_id, rec.id


def test_review_flow_patch_then_approve(client, db_factory):
    app_id, field_id = _paused_app_with_field(db_factory, client)
    r = client.post(f"/applications/{app_id}/approve")
    assert r.status_code == 409 and r.json()["detail"]["fields"] == ["Country"]

    assert client.patch(f"/applications/{app_id}/fields/{field_id}", json={"answer": "Mars"}).status_code == 422
    r = client.patch(f"/applications/{app_id}/fields/{field_id}", json={"answer": "united states"})
    assert r.status_code == 200
    assert r.json()["answer"] == "United States of America" and r.json()["human_override"] is True

    fields = client.get(f"/applications/{app_id}/fields").json()
    assert fields[0]["options"] == ["Canada", "United States of America"] and not fields[0]["needs_review"]

    r = client.post(f"/applications/{app_id}/approve")
    assert r.status_code == 200
    assert db_factory().get(Application, app_id).resume_requested is True


def test_patch_without_answer_approves_proposal(client, db_factory):
    app_id, field_id = _paused_app_with_field(db_factory, client, answer="Canada", answer_source="llm")
    r = client.patch(f"/applications/{app_id}/fields/{field_id}", json={})
    assert r.json()["answer"] == "Canada" and r.json()["answer_source"] == "llm" and r.json()["human_override"]


def test_approve_and_cancel_rules(client, db_factory):
    app_id = client.post("/applications/requests", json={"url": WD_URL}).json()["id"]
    assert client.post(f"/applications/{app_id}/approve").status_code == 409  # QUEUED is not paused
    r = client.post(f"/applications/{app_id}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "FAILED" and r.json()["error"] == "Cancelled by user"
    assert client.post(f"/applications/{app_id}/cancel").status_code == 409


def test_screenshots_listing_and_path_safety(client, db_factory, tmp_path):
    app_id = client.post("/applications/requests", json={"url": WD_URL}).json()["id"]
    folder = tmp_path / "applications" / str(app_id)
    folder.mkdir(parents=True)
    (folder / "001-page1.png").write_bytes(b"png")
    (folder / "001-page1.html").write_text("<html>")
    listing = client.get(f"/applications/{app_id}/screenshots").json()
    assert listing == [{"name": "001-page1.png", "html": "001-page1.html",
                        "url": f"/applications/{app_id}/screenshots/001-page1.png"}]
    assert client.get(listing[0]["url"]).content == b"png"
    assert client.get(f"/applications/{app_id}/screenshots/..%2Fsecret.png").status_code in (400, 404)


def test_credentials_api_encrypts(client, db_factory, monkeypatch):
    assert client.put("/credentials/workday/acme", json={"username": "a", "password": "b"}).status_code == 409
    monkeypatch.setattr(settings, "credentials_key", Fernet.generate_key().decode())
    assert client.put("/credentials/workday/ACME", json={"username": "a@x", "password": "s3cret"}).status_code == 200
    row = db_factory().query(TenantCredential).one()
    assert row.tenant == "acme" and "s3cret" not in row.password_encrypted
    assert client.get("/credentials").json()[0]["username"] == "a@x"
    assert "password" not in json.dumps(client.get("/credentials").json())
    store = DbCredentialStore(db_factory(), "workday", "acme", None)
    assert store.get().password == "s3cret"
    assert client.delete("/credentials/workday/acme").status_code == 204


def test_account_creation_requires_key_and_email(db_factory, monkeypatch):
    monkeypatch.setattr(settings, "credentials_key", None)
    with pytest.raises(NeedsHuman, match="CREDENTIALS_KEY"):
        DbCredentialStore(db_factory(), "workday", "acme", "me@x").create()
    monkeypatch.setattr(settings, "credentials_key", Fernet.generate_key().decode())
    with pytest.raises(NeedsHuman, match="email"):
        DbCredentialStore(db_factory(), "workday", "acme", None).create()
    creds = DbCredentialStore(db_factory(), "workday", "acme", "me@x").create()
    assert DbCredentialStore(db_factory(), "workday", "acme", "me@x").get() == creds


def test_generated_password_policy():
    for _ in range(50):
        p = generate_password()
        assert len(p) == 20
        assert any(c.isupper() for c in p) and any(c.islower() for c in p)
        assert any(c.isdigit() for c in p) and any(not c.isalnum() for c in p)


def test_state_machine_rejects_skipping_review():
    from app.models import Application as A
    row = A(id=1, status=S.ANSWERS_GENERATED.value)
    with pytest.raises(ValueError):
        transition(None, row, S.SUBMITTING)
    row.status = S.SUBMITTED.value
    with pytest.raises(ValueError):
        transition(None, row, S.QUEUED)


def test_operations_config_rejects_unsafe_limits():
    with pytest.raises(ValueError, match="zero or greater"):
        Settings(max_applications_per_day=-1)
    with pytest.raises(ValueError, match="cannot exceed"):
        Settings(apply_delay_min_seconds=2, apply_delay_max_seconds=1)


@pytest.mark.parametrize("url,ats,tenant", [
    (WD_URL, "workday", "acme"),
    ("https://wd3.myworkdaysite.com/en-US/recruiting/bigco/Careers/job/X_R1", "workday", "bigco"),
    ("https://careers-acme.icims.com/jobs/1234/software-engineer/job", "icims", None),
    ("https://career.example.successfactors.com/career?career_company=Acme&career_job_req_id=123", "successfactors", None),
    ("https://careers.example.com/career?company=acme&career_job_req_id=123", "successfactors", None),
    ("https://jobs.sap.com/job/123", "successfactors", None),
    ("https://jobs.lever.co/acme/123", None, None),
])
def test_ats_detection_and_tenant(url, ats, tenant):
    assert detect_apply_ats(url) == ats
    if tenant:
        assert WorkdayAdapter(None, url).tenant() == tenant


def test_successfactors_canonical_job_id():
    url = "https://career5.successfactors.com/career?career_company=Acme&career_job_req_id=12345"
    assert canonical_apply_job_id(url) == "successfactors:acme:12345"
