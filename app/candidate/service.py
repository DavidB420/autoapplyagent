import json
import re
from pathlib import Path
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from ..models import CandidateDocument, CandidateProfile, Job
from ..schemas import CandidateProfileSchema


def get_or_create_profile(db: Session) -> CandidateProfile:
    profile = db.scalar(select(CandidateProfile).order_by(CandidateProfile.id).limit(1))
    if profile is None:
        profile = CandidateProfile()
        db.add(profile)
        db.commit()
        db.refresh(profile)
    return profile


def profile_to_dict(profile: CandidateProfile) -> dict:
    try:
        structured = json.loads(profile.profile_json or "{}")
    except json.JSONDecodeError:
        structured = {}
    result = {
        "id": profile.id,
        "full_name": profile.full_name,
        "email": profile.email,
        "phone": profile.phone,
        "location": profile.location,
        "resume_text": profile.resume_text,
        "structured_profile": structured,
        "resume_extraction": structured.get("resume_extraction") if isinstance(structured, dict) else None,
        "updated_at": profile.updated_at,
    }
    # Expose the structured representation at the top level as the spec's
    # source of truth, while retaining the legacy envelope and flat columns.
    if isinstance(structured, dict):
        try:
            validated = CandidateProfileSchema.model_validate(structured)
            result.update(validated.model_dump(exclude_none=True))
        except (TypeError, ValueError):
            result.update(structured)
    return result


def read_profile_data(profile: CandidateProfile) -> dict:
    try:
        value = json.loads(profile.profile_json or "{}")
    except json.JSONDecodeError:
        value = {}
    return value if isinstance(value, dict) else {}


def save_profile_data(db: Session, profile: CandidateProfile, data: dict) -> None:
    """Validate and persist structured profile data without dropping internal metadata."""
    existing = read_profile_data(profile)
    preserved = {
        key: existing[key]
        for key in ("resume_extraction",)
        if key in existing
    }
    validated = CandidateProfileSchema.model_validate(data)
    merged = validated.model_dump(exclude_none=True)
    merged.update(preserved)
    profile.profile_json = json.dumps(merged, ensure_ascii=False)
    contact = merged.get("contact")
    contact = contact if isinstance(contact, dict) else {}
    for column, keys in (
        ("full_name", ("name",)),
        ("email", ("email",)),
        ("phone", ("phone",)),
    ):
        value = next((contact.get(key) for key in keys if contact.get(key)), None)
        if value is not None:
            setattr(profile, column, value)


def select_default_document(
    db: Session, document_type: str
) -> CandidateDocument | None:
    """Return the explicitly selected default, falling back to the newest document."""
    return db.scalar(
        select(CandidateDocument)
        .where(
            or_(
                CandidateDocument.type == document_type,
                CandidateDocument.document_type == document_type,
            ),
            CandidateDocument.is_default.is_(True),
        )
        .order_by(CandidateDocument.id.desc())
        .limit(1)
    ) or db.scalar(
        select(CandidateDocument)
        .where(or_(
            CandidateDocument.type == document_type,
            CandidateDocument.document_type == document_type,
        ))
        .order_by(CandidateDocument.id.desc())
        .limit(1)
    )


def set_document_default(
    db: Session, document: CandidateDocument
) -> None:
    document_type = document.type or document.document_type
    db.execute(
        update(CandidateDocument)
        .where(
            or_(
                CandidateDocument.type == document_type,
                CandidateDocument.document_type == document_type,
            ),
            CandidateDocument.id != document.id,
        )
        .values(is_default=False)
    )
    document.is_default = True


def _tokens(value: str | None) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9+#.]+", (value or "").lower())
        if len(token) > 2
    }


def select_document_for_job(
    db: Session, document_type: str, job: Job, explicit_id: int | None = None
) -> CandidateDocument | None:
    """Select an explicit/default document, or the closest resume for the posting."""
    if explicit_id is not None:
        document = db.get(CandidateDocument, explicit_id)
        if document and (document.type or document.document_type) == document_type:
            return document
        raise ValueError(f"document {explicit_id} is not a {document_type}")
    documents = list(
        db.scalars(
            select(CandidateDocument)
            .where(
                or_(
                    CandidateDocument.type == document_type,
                    CandidateDocument.document_type == document_type,
                )
            )
            .order_by(CandidateDocument.id.desc())
        )
    )
    if not documents:
        return None
    defaults = [document for document in documents if document.is_default]
    if defaults or document_type != "resume":
        return defaults[0] if defaults else documents[0]

    posting = _tokens(f"{job.title} {job.description or ''}")
    if not posting:
        return documents[0]

    def relevance(document: CandidateDocument) -> tuple[int, int]:
        content = f"{document.label or ''} {document.document_text() or ''}"
        score = len(posting & _tokens(content))
        return score, document.id

    return max(documents, key=relevance)


def document_path(document: CandidateDocument | None) -> Path | None:
    if document is None:
        return None
    from ..config import settings

    path = settings.data_dir / "documents" / document.file_path()
    return path.resolve() if path.is_file() else None
