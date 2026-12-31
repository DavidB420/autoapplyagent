import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine

from app.candidate.resume_parser import extract_resume_text
from app.candidate.service import select_default_document, select_document_for_job
from app.models import Base, CandidateDocument, GeneratedAnswer, Job


def test_extract_plain_text_resume():
    result = extract_resume_text("resume.txt", b"David Badiei\nPython Developer\n")
    assert result == "David Badiei\nPython Developer"


def test_reject_unsupported_resume_type():
    with pytest.raises(ValueError):
        extract_resume_text("resume.rtf", b"resume")


def test_generated_answer_table_is_registered():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    assert "generated_answers" in Base.metadata.tables
    engine.dispose()


def test_candidate_document_model_is_registered():
    from app.db import Base
    from app.models import CandidateDocument

    assert CandidateDocument.__tablename__ == "candidate_documents"
    assert "candidate_documents" in Base.metadata.tables


def test_structured_resume_extraction_parses_json(monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace

    from app.services.llm import LLMClient
    from app.config import settings

    monkeypatch.setattr(settings, "llm_base_url", "https://llm.example/v1/chat/completions")
    monkeypatch.setattr(settings, "llm_model", "test-model")

    response_payload = {
        "choices": [{
            "message": {
                "content": json.dumps({
                    "full_name": "Test Candidate",
                    "contact": {"email": "test@example.com", "phone": None, "location": None, "links": []},
                    "skills": ["Python"],
                    "education": [],
                    "experience": [],
                    "projects": [],
                    "certifications": [],
                    "additional_sections": [],
                    "uncertain_or_missing": [],
                })
            }
        }]
    }

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return response_payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr("app.services.llm.httpx.AsyncClient", FakeAsyncClient)
    result = asyncio.run(LLMClient().extract_resume("Test Candidate - Python"))
    assert result["full_name"] == "Test Candidate"
    assert result["skills"] == ["Python"]


def test_candidate_profile_schema_validates_contact_and_work_history():
    from app.schemas import CandidateProfileUpdate

    payload = CandidateProfileUpdate.model_validate({
        "contact": {"name": "Casey Example", "email": "casey@example.com"},
        "work_history": [{
            "employer": "Acme",
            "title": "Engineer",
            "start": "2024-01",
        }],
        "education": [{"school": "Example University", "degree": "BSc"}],
    })
    assert payload.contact.email == "casey@example.com"
    assert payload.work_history[0].employer == "Acme"
    assert payload.self_identification.gender == "I don't wish to answer"

    with pytest.raises(ValidationError):
        CandidateProfileUpdate.model_validate({"contact": {"email": "not-an-email"}})
    with pytest.raises(ValidationError):
        CandidateProfileUpdate.model_validate({"education": [{"degree": "BSc"}]})


def test_candidate_profile_get_and_put_preserve_flat_and_structured(db_factory, monkeypatch):
    import app.candidate.routes as routes
    from app.main import app

    monkeypatch.setattr(routes, "SessionLocal", db_factory)
    client = TestClient(app)
    response = client.put("/candidate/profile", json={
        "full_name": "Casey Example",
        "email": "casey@example.com",
        "contact": {"country": "Canada"},
        "work_authorization": {
            "authorized_to_work": True,
            "requires_sponsorship": False,
        },
        "skills": ["Python"],
    })
    assert response.status_code == 200
    assert response.json()["full_name"] == "Casey Example"
    assert response.json()["contact"]["country"] == "Canada"
    assert response.json()["structured_profile"]["skills"] == ["Python"]

    stored = client.get("/candidate/profile").json()
    assert stored["email"] == "casey@example.com"
    assert stored["contact"]["email"] == "casey@example.com"
    assert stored["work_authorization"]["authorized_to_work"] is True


def test_document_upload_type_label_text_and_default(db_factory, tmp_path, monkeypatch):
    import app.candidate.routes as routes
    from app.main import app
    from app.models import CandidateDocument

    monkeypatch.setattr(routes, "SessionLocal", db_factory)
    client = TestClient(app)
    first = client.post(
        "/candidate/documents",
        files={"file": ("general.txt", b"general resume", "text/plain")},
        data={"type": "resume", "label": "General resume", "is_default": "true"},
    )
    assert first.status_code == 200
    assert first.json()["type"] == "resume"
    assert first.json()["document_type"] == "resume"
    assert first.json()["label"] == "General resume"
    assert first.json()["is_default"] is True
    assert first.json()["text"] == "general resume"

    second = client.post(
        "/candidate/documents",
        files={"file": ("ml.txt", b"machine learning", "text/plain")},
        data={"document_type": "resume", "label": "ML resume", "is_default": "true"},
    )
    assert second.status_code == 200
    listed = client.get("/candidate/documents").json()
    assert [d["is_default"] for d in listed] == [True, False]

    db = db_factory()
    assert select_default_document(db, "resume").id == second.json()["id"]
    assert db.get(CandidateDocument, first.json()["id"]).path
    db.close()

    assert client.post(
        "/candidate/documents",
        files={"file": ("bad.txt", b"bad", "text/plain")},
        data={"type": "portfolio"},
    ).status_code == 422


def test_candidate_document_legacy_constructor_keeps_new_semantics():
    from app.models import CandidateDocument

    document = CandidateDocument(
        original_filename="resume.txt",
        stored_filename="stored.txt",
        document_type="resume",
        size_bytes=1,
        sha256="0" * 64,
        extracted_text="resume text",
    )
    assert document.type == "resume"
    assert document.file_path() == "stored.txt"
    assert document.document_text() == "resume text"


def test_nondefault_resume_is_selected_by_job_relevance(db_factory):
    db = db_factory()
    documents = [
        CandidateDocument(
            original_filename="backend.txt",
            stored_filename="backend.txt",
            document_type="resume",
            size_bytes=1,
            sha256="a" * 64,
            extracted_text="Python backend APIs PostgreSQL distributed systems",
        ),
        CandidateDocument(
            original_filename="ml.txt",
            stored_filename="ml.txt",
            document_type="resume",
            size_bytes=1,
            sha256="b" * 64,
            extracted_text="Machine learning PyTorch computer vision",
        ),
    ]
    db.add_all(documents)
    job = Job(
        external_id="job-ml",
        title="Machine Learning Engineer",
        company="Example",
        url="https://example.com/job-ml",
        description="Build PyTorch computer vision models",
    )
    db.commit()
    selected = select_document_for_job(db, "resume", job)
    assert selected.original_filename == "ml.txt"
