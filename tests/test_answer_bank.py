import json

import pytest
from fastapi.testclient import TestClient

from app.ats.base import FieldType, FormField
from app.main import app as fastapi_app
from app.models import AnswerBankEntry, Application, ApplicationField, Job
from app.services.answer_bank import AnswerBank, company_names, normalize_question
from app.services.answers import AnswerResolver
from conftest import FakeLLM, run


def field(label, type=FieldType.TEXT, options=None, required=True):
    return FormField(id="x", label=label, type=type, required=required, options=options)


@pytest.fixture
def bank(db_factory):
    db = db_factory()

    def add(question, answer, field_type="text", approved=True, company="Acme", options=None):
        text, specific = normalize_question(question, company_names(company))
        db.add(AnswerBankEntry(question=question, normalized_text=text, company_specific=specific,
                               field_type=field_type, answer=answer, source="human", approved_by_human=approved,
                               company=company, options_json=json.dumps(options) if options else None,
                               times_reused=0))
        db.commit()

    return AnswerBank(db), add


def test_normalize_question_strips_employer_and_punctuation():
    names = company_names("Globex Corporation", "globex")
    assert normalize_question("Have you ever worked for Globex before?*", names) == ("have you ever worked for before", True)
    assert normalize_question("Have you worked for GLOBEX CORPORATION?", names) == ("have you worked for", True)
    assert normalize_question("How did you hear about us? (optional)", names) == ("how did you hear about us", False)


def test_exact_match_is_high_confidence(bank):
    b, add = bank
    add("How did you hear about us?", "LinkedIn", "select", options=["LinkedIn", "Indeed"])
    m = b.lookup(field("How did you hear about us?", FieldType.SELECT, ["Job board", "LinkedIn"]), "Globex")
    assert (m.answer, m.confidence, m.exact) == ("LinkedIn", "high", True)


def test_similar_match_is_medium_and_dissimilar_is_ignored(bank):
    b, add = bank
    add("Please describe your experience with Python.", "Five years building services.", "textarea")
    m = b.lookup(field("Please describe your experience with Python", FieldType.TEXTAREA), "Globex")
    assert m.confidence == "high"
    m = b.lookup(field("Please describe your experience with Python 3.", FieldType.TEXTAREA), "Globex")
    assert (m.confidence, m.exact) == ("medium", False)
    assert b.lookup(field("Please describe your experience with Java", FieldType.TEXTAREA), "Globex") is None
    assert b.lookup(field("Are you willing to travel?", FieldType.TEXTAREA), "Globex") is None


def test_type_options_and_approval_are_respected(bank):
    b, add = bank
    add("Are you willing to relocate?", "Yes", "radio")
    add("Preferred work arrangement", "Remote", "select", approved=False)
    assert b.lookup(field("Are you willing to relocate?", FieldType.TEXT), "Globex") is None  # other type
    assert b.lookup(field("Are you willing to relocate?", FieldType.RADIO, ["Maybe", "Later"]), "Globex") is None  # no option fits
    assert b.lookup(field("Are you willing to relocate?", FieldType.RADIO, ["Yes", "No"]), "Globex").answer == "Yes"
    assert b.lookup(field("Preferred work arrangement", FieldType.SELECT, ["Remote", "Hybrid"]), "Globex") is None


def test_company_specific_questions(bank):
    b, add = bank
    add("Have you ever worked for Acme before?", "No", "radio", company="Acme")
    q = field("Have you ever worked for Globex before?", FieldType.RADIO, ["Yes", "No"])
    m = b.lookup(q, "Globex")
    assert (m.answer, m.confidence) == ("No", "medium")
    # The candidate's history includes Globex, so the earlier "No" must not be reused.
    assert b.lookup(q, "Globex", candidate_employers=["Globex"]) is None


def test_attestations_and_self_id_are_never_reused(bank):
    b, add = bank
    add("I certify that the information provided is true", "true", "checkbox")
    add("Gender", "Female", "select")
    assert b.lookup(field("I certify that the information provided is true", FieldType.CHECKBOX), "X") is None
    assert b.lookup(field("Gender", FieldType.SELECT, ["Female", "Male"]), "X") is None


def _app(db, company="Acme", url="https://acme.wd5.myworkdayjobs.com/job/1"):
    job = Job(external_id=url, title="Engineer", company=company, url=url, ats="workday")
    db.add(job)
    db.commit()
    app = Application(job_id=job.id, status="SUBMITTED")
    db.add(app)
    db.commit()
    return app


def _field_row(db, app, label, answer, source="llm", human=False, field_type="text"):
    row = ApplicationField(application_id=app.id, signature=label, field_key="k", label=label, field_type=field_type,
                           answer=answer, answer_source=source, human_override=human)
    db.add(row)
    db.commit()
    return row


def test_record_application_saves_bankable_answers(db_factory):
    db = db_factory()
    app = _app(db)
    _field_row(db, app, "Why do you want to work at Acme?", "Mission.", "llm")
    _field_row(db, app, "How did you hear about us?", "LinkedIn", "llm", human=True, field_type="select")
    _field_row(db, app, "First Name", "Casey", "profile")
    _field_row(db, app, "Electronic Signature", "Casey Example", "human", human=True)
    _field_row(db, app, "Resume", "/data/r.pdf", "document", field_type="file")
    _field_row(db, app, "Optional note", None, "none")
    assert AnswerBank(db).record_application(app) == 2
    rows = {e.question: e for e in db.query(AnswerBankEntry)}
    assert set(rows) == {"Why do you want to work at Acme?", "How did you hear about us?"}
    assert rows["Why do you want to work at Acme?"].company_specific
    assert not rows["Why do you want to work at Acme?"].approved_by_human
    assert rows["How did you hear about us?"].approved_by_human


def test_unapproved_answer_never_replaces_an_approved_one(db_factory):
    db = db_factory()
    bank = AnswerBank(db)
    first, second = _app(db), _app(db, "Globex", "https://globex.wd1.myworkdayjobs.com/job/2")
    bank.record(_field_row(db, first, "Salary expectation", "120000", "human", True), first, approved=True)
    bank.record(_field_row(db, second, "Salary expectation", "90000", "llm"), second, approved=False)
    db.commit()
    entry = db.query(AnswerBankEntry).one()
    assert (entry.answer, entry.approved_by_human, entry.application_id) == ("120000", True, first.id)


def test_resolver_order_profile_before_bank_and_exact_only_for_legal(bank, candidate, db_factory):
    b, add = bank
    add("First Name", "Someone Else")
    add("Will you require visa sponsorship?", "No", "radio")
    add("Will you require visa sponsorship in the future?", "Yes", "radio")
    db = b.db
    from app.models import CandidateProfile
    profile = db.query(CandidateProfile).one()
    profile.profile_json = json.dumps({"experience": [{"company": "Acme", "title": "Engineer"}]})
    job = Job(title="Engineer", company="Globex", url="https://globex.wd1.myworkdayjobs.com/x")
    resolver = AnswerResolver(profile, job, {}, FakeLLM(), bank=b, tenant="globex")
    assert run(resolver.resolve(field("First Name"))).source == "profile"
    r = run(resolver.resolve(field("Will you require visa sponsorship?", FieldType.RADIO, ["Yes", "No"])))
    assert (r.value, r.source, r.confidence) == ("No", "bank", "high")
    # Only similar to a banked legal question -> no reuse; a person answers it.
    r = run(resolver.resolve(field("Will you require visa sponsorship now?", FieldType.RADIO, ["Yes", "No"])))
    assert r.needs_review and r.source == "none"


def test_answer_bank_api_and_patch_records(db_factory, candidate):
    client = TestClient(fastapi_app)
    db = db_factory()
    app = _app(db)
    app.status = "NEEDS_REVIEW"
    db.commit()
    row = _field_row(db, app, "How did you hear about us?", None, "none", field_type="text")
    r = client.patch(f"/applications/{app.id}/fields/{row.id}", json={"answer": "A friend"})
    assert r.status_code == 200
    entries = client.get("/answer-bank").json()
    assert [(e["question"], e["answer"], e["approved_by_human"]) for e in entries] == \
        [("How did you hear about us?", "A friend", True)]
    entry_id = entries[0]["id"]
    assert client.patch(f"/answer-bank/{entry_id}", json={"approved_by_human": False}).json()["approved_by_human"] is False
    assert client.get("/answer-bank?approved=true").json() == []
    r = client.patch(f"/answer-bank/{entry_id}", json={"answer": "Referral"})
    assert (r.json()["answer"], r.json()["approved_by_human"], r.json()["source"]) == ("Referral", True, "human")
    assert client.patch(f"/answer-bank/{entry_id}", json={"answer": " "}).status_code == 422
    assert client.delete(f"/answer-bank/{entry_id}").status_code == 204
    assert client.get("/answer-bank").json() == []
