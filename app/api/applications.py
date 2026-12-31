"""Apply requests, field review, approval and audit endpoints.

Nothing here drives the browser: endpoints change database state and the
background worker (app/services/worker.py) acts on it.
"""
import hashlib
import json
import re
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ats.form_extractor import match_option
from ..ats.registry import ADAPTERS, canonical_apply_job_id, detect_apply_ats
from ..config import settings
from ..db import SessionLocal
from ..models import (Application, ApplicationField, ApplicationMode, ApplicationStatus as S,
                      CandidateDocument, Job, TenantCredential)
from ..schemas import (ApplicationFieldResponse, ApplicationFieldUpdate, ApplicationRequest,
                       ApplicationResponse, CredentialUpsert)
from ..services.answer_bank import AnswerBank
from ..services.cover_letters import update_generated_document
from ..services.credentials import CredentialKeyMissing, save_credential
from ..services.state_machine import ALLOWED, PAUSED, TERMINAL, transition
from ..services.worker import application_dir

router = APIRouter(tags=["applications"])


def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _get_app(db: Session, application_id: int) -> Application:
    app = db.get(Application, application_id)
    if app is None:
        raise HTTPException(404, "Application not found")
    return app


@router.post("/applications/requests", response_model=ApplicationResponse)
def request_application(payload: ApplicationRequest, db: Session = Depends(db_session)):
    if payload.mode == ApplicationMode.AUTO.value and not settings.auto_submit:
        raise HTTPException(400, "mode=auto requires AUTO_SUBMIT=true")

    if payload.job_id is not None:
        job = db.get(Job, payload.job_id)
        if job is None:
            raise HTTPException(404, "Job not found")
    else:
        url = str(payload.url)
        job = db.scalar(select(Job).where(Job.url == url))
        canonical_id = canonical_apply_job_id(url)
        if job is None and canonical_id:
            job = db.scalar(select(Job).where(Job.external_id == canonical_id))
        if job is None:
            ats = detect_apply_ats(url)
            job = Job(external_id=canonical_id or f"url:{hashlib.sha256(url.encode()).hexdigest()[:24]}",
                      title="(requested by URL)", company=_company_from_url(url), url=url, ats=ats)
            db.add(job)
            db.commit()
            db.refresh(job)
    ats = job.ats or detect_apply_ats(job.url)
    if ats not in ADAPTERS:
        raise HTTPException(400, f"No apply adapter for ATS {ats!r}; supported: {sorted(ADAPTERS)}")

    docs = payload.documents.model_dump()
    for key, doc_id in docs.items():
        document = db.get(CandidateDocument, doc_id) if doc_id is not None else None
        if doc_id is not None and document is None:
            raise HTTPException(404, f"{key} {doc_id} not found")
        expected_type = key.removesuffix("_id")
        if document is not None and (document.type or document.document_type) != expected_type:
            raise HTTPException(
                422, f"{key} {doc_id} must be a {expected_type} document"
            )

    app = db.scalar(select(Application).where(Application.job_id == job.id))
    if app is None:
        app = Application(job_id=job.id, status=S.QUEUED.value)
        db.add(app)
    elif S(app.status) not in (S.FAILED, S.DRY_RUN_COMPLETE):
        raise HTTPException(409, f"Application {app.id} for this job is already {app.status}")
    app.mode = payload.mode
    old_generated_field = db.scalar(select(ApplicationField).where(
        ApplicationField.application_id == app.id,
        ApplicationField.signature == "generated-cover-letter",
    ))
    if old_generated_field is not None:
        db.delete(old_generated_field)
    app.generate_cover_letter = payload.generate_cover_letter
    app.generated_cover_letter_id = None
    app.documents_json = json.dumps(docs)
    app.submit_approved = False
    app.resume_requested = False
    db.commit()
    db.refresh(app)
    if app.status != S.QUEUED.value:
        transition(db, app, S.QUEUED, f"Re-requested in {payload.mode} mode")
    return app


def _company_from_url(url: str) -> str:
    query = urlparse(url).query
    params = parse_qs(query)
    for key in ("company", "career_company"):
        if params.get(key):
            return params[key][0]
    host = re.sub(r"^https?://", "", url).split("/")[0].lower()
    return host.split(".")[0].removeprefix("careers-")


@router.get("/applications/{application_id}/fields", response_model=list[ApplicationFieldResponse])
def list_fields(application_id: int, db: Session = Depends(db_session)):
    _get_app(db, application_id)
    rows = db.scalars(select(ApplicationField).where(ApplicationField.application_id == application_id)
                      .order_by(ApplicationField.page_index, ApplicationField.id))
    return [_field_out(r) for r in rows]


def _field_out(r: ApplicationField) -> ApplicationFieldResponse:
    out = ApplicationFieldResponse.model_validate(r)
    out.options = json.loads(r.options_json) if r.options_json else None
    return out


@router.patch("/applications/{application_id}/fields/{field_id}", response_model=ApplicationFieldResponse)
def update_field(application_id: int, field_id: int, payload: ApplicationFieldUpdate,
                 db: Session = Depends(db_session)):
    app = _get_app(db, application_id)
    if S(app.status) in TERMINAL or app.status == S.SUBMITTING.value:
        raise HTTPException(409, f"Application is {app.status}; answers can no longer change")
    record = db.get(ApplicationField, field_id)
    if record is None or record.application_id != application_id:
        raise HTTPException(404, "Field not found")
    if "answer" in payload.model_fields_set:
        answer = payload.answer
        options = json.loads(record.options_json) if record.options_json else None
        if answer is not None and options and record.field_type in ("select", "radio", "multiselect"):
            values = answer if isinstance(answer, list) else [answer]
            matched = [match_option(v, options) for v in values]
            if any(m is None for m in matched):
                raise HTTPException(422, f"Answer must be among the options: {options}")
            answer = matched
        if isinstance(answer, list):
            answer = "; ".join(answer)
        if record.signature == "generated-cover-letter" and not answer:
            raise HTTPException(422, "Generated cover letter cannot be empty")
        if answer != record.answer:
            record.answer = answer
            record.answer_source = "human"
        if record.signature == "generated-cover-letter" and answer is not None:
            try:
                update_generated_document(db, app, str(answer))
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
    elif record.answer is None and record.required:
        raise HTTPException(422, "This required field has no proposed answer; send one")
    record.human_override = True
    record.needs_review = False
    record.confidence = "high"
    record.evidence = "Entered or approved by a person"
    AnswerBank(db).record(record, app, approved=True)  # reused on later applications
    db.commit()
    db.refresh(record)
    return _field_out(record)


@router.post("/applications/{application_id}/approve", response_model=ApplicationResponse)
def approve(application_id: int, db: Session = Depends(db_session)):
    """Resume a paused application.

    NEEDS_REVIEW: every flagged field must have been answered/approved via PATCH first.
    NEEDS_HUMAN: you have dealt with the CAPTCHA/verification/page; the worker re-checks the page.
    AWAITING_APPROVAL: submit the application.
    """
    app = _get_app(db, application_id)
    if S(app.status) not in PAUSED:
        raise HTTPException(409, f"Application is {app.status}; only paused applications can be approved")
    if app.status == S.NEEDS_REVIEW.value:
        pending = db.scalars(select(ApplicationField.label).where(
            ApplicationField.application_id == app.id, ApplicationField.needs_review.is_(True))).all()
        if pending:
            raise HTTPException(409, {"message": "Answer or approve these fields first", "fields": pending})
    app.resume_requested = True
    db.commit()
    db.refresh(app)
    return app


@router.post("/applications/{application_id}/cancel", response_model=ApplicationResponse)
def cancel(application_id: int, db: Session = Depends(db_session)):
    app = _get_app(db, application_id)
    if S.FAILED not in ALLOWED[S(app.status)] or app.status == S.SUBMITTING.value:
        raise HTTPException(409, f"Application is {app.status}; it cannot be cancelled")
    transition(db, app, S.FAILED, "Cancelled by user")
    return app


@router.get("/applications/{application_id}/screenshots")
def list_screenshots(application_id: int, db: Session = Depends(db_session)):
    _get_app(db, application_id)
    folder = application_dir(application_id)
    files = sorted(folder.glob("*.png")) if folder.is_dir() else []
    return [{"name": f.name, "html": f.with_suffix(".html").name if f.with_suffix(".html").exists() else None,
             "url": f"/applications/{application_id}/screenshots/{f.name}"} for f in files]


@router.get("/applications/{application_id}/screenshots/{name}")
def get_screenshot(application_id: int, name: str, db: Session = Depends(db_session)):
    _get_app(db, application_id)
    if not re.fullmatch(r"[\w.-]+\.(png|html)", name) or ".." in name:
        raise HTTPException(400, "Invalid file name")
    path = application_dir(application_id) / name
    if not path.is_file():
        raise HTTPException(404, "Not found")
    return FileResponse(path, media_type="image/png" if name.endswith(".png") else "text/plain")


@router.get("/credentials")
def list_credentials(db: Session = Depends(db_session)):
    rows = db.scalars(select(TenantCredential).order_by(TenantCredential.ats, TenantCredential.tenant))
    return [{"ats": r.ats, "tenant": r.tenant, "username": r.username,
             "created_by_agent": r.created_by_agent, "created_at": r.created_at} for r in rows]


@router.put("/credentials/{ats}/{tenant}")
def upsert_credential(ats: str, tenant: str, payload: CredentialUpsert, db: Session = Depends(db_session)):
    if ats not in ADAPTERS:
        raise HTTPException(400, f"Unknown ATS {ats!r}")
    try:
        record = save_credential(db, ats, tenant, payload.username, payload.password)
    except CredentialKeyMissing as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ats": record.ats, "tenant": record.tenant, "username": record.username}


@router.delete("/credentials/{ats}/{tenant}", status_code=204)
def delete_credential(ats: str, tenant: str, db: Session = Depends(db_session)):
    record = db.scalar(select(TenantCredential).where(
        TenantCredential.ats == ats, TenantCredential.tenant == tenant.lower()))
    if record is None:
        raise HTTPException(404, "Not found")
    db.delete(record)
    db.commit()
