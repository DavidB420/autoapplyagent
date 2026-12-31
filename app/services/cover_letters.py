"""Truthful, review-gated cover-letter generation for applications."""
import hashlib
import json
from uuid import uuid4

from sqlalchemy.orm import Session

from ..candidate.service import (
    document_path,
    get_or_create_profile,
    read_profile_data,
    select_document_for_job,
)
from ..config import settings
from ..models import Application, ApplicationField, CandidateDocument
from .llm import LLMClient


async def ensure_generated_cover_letter(
    db: Session, app: Application, llm: LLMClient
) -> ApplicationField | None:
    if not app.generate_cover_letter:
        return None
    if app.generated_cover_letter_id:
        existing = db.get(CandidateDocument, app.generated_cover_letter_id)
        if existing is not None:
            return _review_field(db, app, existing)

    profile = get_or_create_profile(db)
    requested = json.loads(app.documents_json or "{}")
    base = select_document_for_job(
        db, "cover_letter", app.job, requested.get("cover_letter_id")
    )
    resume = select_document_for_job(
        db, "resume", app.job, requested.get("resume_id")
    )
    if resume is None:
        raise ValueError("A resume is required to generate a cover letter")

    profile_data = read_profile_data(profile)
    context = "\n\n".join(
        part
        for part in (
            f"Candidate: {profile.full_name or ''}".strip(),
            f"Contact: {profile.email or ''} {profile.phone or ''}".strip(),
            f"Resume:\n{resume.document_text() or profile.resume_text or ''}",
            "Structured profile:\n" + json.dumps(profile_data, ensure_ascii=False),
        )
        if part
    )
    description = app.job.description or (
        f"{app.job.title} at {app.job.company}. No full job description was captured."
    )
    letter = await llm.generate_cover_letter(
        context,
        description,
        base.document_text() if base is not None else None,
    )

    content = letter.encode("utf-8")
    stored_name = f"generated-cover-letter-{uuid4().hex}.txt"
    folder = settings.data_dir / "documents"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / stored_name
    path.write_bytes(content)
    document = CandidateDocument(
        type="cover_letter",
        document_type="cover_letter",
        label=f"Generated for {app.job.title} at {app.job.company}",
        path=stored_name,
        stored_filename=stored_name,
        text=letter,
        extracted_text=letter,
        is_default=False,
        generated=True,
        application_id=app.id,
        original_filename=f"cover-letter-application-{app.id}.txt",
        content_type="text/plain",
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    db.add(document)
    db.flush()
    app.generated_cover_letter_id = document.id
    selected = dict(requested)
    selected["cover_letter_id"] = document.id
    app.documents_json = json.dumps(selected)
    db.commit()
    db.refresh(document)
    return _review_field(db, app, document)


def _review_field(
    db: Session, app: Application, document: CandidateDocument
) -> ApplicationField:
    signature = "generated-cover-letter"
    record = db.query(ApplicationField).filter_by(
        application_id=app.id, signature=signature
    ).one_or_none()
    if record is None:
        record = ApplicationField(
            application_id=app.id,
            signature=signature,
            page_index=0,
            section="Generated documents",
            field_key="generated_cover_letter",
            label="Generated cover letter",
            field_type="textarea",
            required=True,
            answer=document.document_text(),
            answer_source="llm",
            confidence="medium",
            needs_review=True,
            evidence=(
                f"Generated from the selected resume and job posting; "
                f"review document #{document.id} before continuing"
            ),
        )
        db.add(record)
    db.commit()
    db.refresh(record)
    return record


def update_generated_document(
    db: Session, app: Application, text: str
) -> None:
    if app.generated_cover_letter_id is None:
        return
    document = db.get(CandidateDocument, app.generated_cover_letter_id)
    if document is None:
        raise ValueError("The generated cover-letter document is missing")
    path = document_path(document)
    if path is None:
        raise ValueError("The generated cover-letter file is missing")
    content = text.encode("utf-8")
    path.write_bytes(content)
    document.text = document.extracted_text = text
    document.size_bytes = len(content)
    document.sha256 = hashlib.sha256(content).hexdigest()
