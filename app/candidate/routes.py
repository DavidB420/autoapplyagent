import hashlib
import json
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import SessionLocal
from ..models import CandidateDocument, CandidateProfile
from ..config import settings
from ..services.llm import LLMClient
from ..schemas import CandidateProfileUpdate, DocumentType
from .resume_parser import extract_resume_text
from .service import (
    get_or_create_profile,
    profile_to_dict,
    read_profile_data,
    save_profile_data,
    set_document_default,
)

router = APIRouter(prefix="/candidate", tags=["candidate"])
llm_client = LLMClient()
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
DOCUMENT_TYPES = {"resume", "cover_letter", "transcript", "other"}


def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.get("")
def get_candidate(db: Session = Depends(db_session)):
    return profile_to_dict(get_or_create_profile(db))


@router.get("/profile")
def get_profile(db: Session = Depends(db_session)):
    return profile_to_dict(get_or_create_profile(db))


@router.put("/profile")
def update_candidate(payload: CandidateProfileUpdate, db: Session = Depends(db_session)):
    profile = get_or_create_profile(db)
    values = payload.model_dump(exclude_unset=True)
    structured = values.pop("structured_profile", None)
    flat_fields = {key: values.pop(key) for key in
                   ("full_name", "email", "phone", "location") if key in values}
    for field, value in flat_fields.items():
        setattr(profile, field, value)
    if structured is not None or values:
        merged = dict(structured) if structured is not None else read_profile_data(profile)
        merged.update(values)
        save_profile_data(db, profile, merged)
    if flat_fields:
        # Populate structured contact too, so old and new clients see the same facts.
        merged = read_profile_data(profile)
        contact = dict(merged.get("contact") or {})
        if "full_name" in flat_fields:
            contact["name"] = flat_fields["full_name"]
        for key in ("email", "phone"):
            if key in flat_fields:
                contact[key] = flat_fields[key]
        merged["contact"] = contact
        save_profile_data(db, profile, merged)
    db.commit()
    db.refresh(profile)
    return profile_to_dict(profile)


@router.post("/resume")
async def upload_resume(file: UploadFile = File(...), db: Session = Depends(db_session)):
    try:
        content = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(content) > MAX_UPLOAD_BYTES:
            raise ValueError("Resume must be 10 MB or smaller")
        text = extract_resume_text(file.filename or "resume", content)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        await file.close()

    profile = get_or_create_profile(db)
    profile.resume_text = text
    extraction_status = "not_configured"
    extraction_error = None
    # A new resume invalidates the previous extraction; drop it so stale data is never kept.
    try:
        previous = json.loads(profile.profile_json or "{}")
    except json.JSONDecodeError:
        previous = {}
    if isinstance(previous, dict) and "resume_extraction" in previous:
        previous.pop("resume_extraction")
        profile.profile_json = json.dumps(previous, ensure_ascii=False)
    try:
        extracted = await llm_client.extract_resume(text)
        try:
            structured = json.loads(profile.profile_json or "{}")
        except json.JSONDecodeError:
            structured = {}
        if not isinstance(structured, dict):
            structured = {}
        structured["resume_extraction"] = extracted
        profile.profile_json = json.dumps(structured, ensure_ascii=False)
        # Fill empty contact columns from the extraction; never overwrite manual entries.
        contact = extracted.get("contact")
        contact = contact if isinstance(contact, dict) else {}
        for column, value in (
            ("full_name", extracted.get("full_name")),
            ("email", contact.get("email")),
            ("phone", contact.get("phone")),
            ("location", contact.get("location")),
        ):
            if isinstance(value, str) and value.strip() and not getattr(profile, column):
                setattr(profile, column, value.strip())
        extraction_status = "completed"
    except RuntimeError as exc:
        extraction_error = str(exc)
    except Exception as exc:
        # Preserve the uploaded resume even if the LLM is unavailable or returns invalid JSON.
        extraction_status = "failed"
        extraction_error = f"{type(exc).__name__}: {exc}"

    db.commit()
    db.refresh(profile)
    return {
        "filename": file.filename,
        "characters_extracted": len(text),
        "structured_extraction": extraction_status,
        "extraction_error": extraction_error,
        "profile": profile_to_dict(profile),
    }


@router.post("/documents")
async def upload_document(
    file: UploadFile = File(...),
    document_type: DocumentType = Form("other"),
    type: DocumentType | None = Form(None),
    label: str | None = Form(None),
    is_default: bool = Form(False),
    db: Session = Depends(db_session),
):
    """Store an original supporting document and extract text when its format is supported."""
    selected_type = type or document_type
    if selected_type not in DOCUMENT_TYPES:
        raise HTTPException(status_code=422, detail=f"type must be one of: {', '.join(sorted(DOCUMENT_TYPES))}")

    content = await file.read(MAX_UPLOAD_BYTES + 1)
    await file.close()
    if not content:
        raise HTTPException(status_code=400, detail="The uploaded document is empty")
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Documents must be 10 MB or smaller")

    original_name = Path((file.filename or "document").replace("\\", "/")).name
    extension = Path(original_name).suffix.lower()
    stored_name = f"{uuid.uuid4().hex}{extension}"
    document_dir = settings.data_dir / "documents"
    document_dir.mkdir(parents=True, exist_ok=True)
    destination = document_dir / stored_name

    extracted_text = None
    if extension in {".pdf", ".docx", ".txt", ".md"}:
        try:
            extracted_text = extract_resume_text(original_name, content)
        except Exception:
            # Keep the original even if text extraction is unavailable (e.g. scanned PDF).
            extracted_text = None

    destination.write_bytes(content)
    record = CandidateDocument(
        type=selected_type,
        label=label.strip() if label else None,
        path=stored_name,
        text=extracted_text,
        is_default=is_default,
        original_filename=original_name,
        stored_filename=stored_name,
        document_type=selected_type,
        content_type=file.content_type,
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        extracted_text=extracted_text,
    )
    try:
        db.add(record)
        db.flush()
        if is_default:
            set_document_default(db, record)
        db.commit()
        db.refresh(record)
    except Exception:
        destination.unlink(missing_ok=True)
        db.rollback()
        raise

    return {
        "id": record.id,
        "filename": record.original_filename,
        "type": record.type or record.document_type,
        "document_type": record.document_type,
        "label": record.label,
        "path": record.path or record.stored_filename,
        "text": record.text,
        "is_default": record.is_default,
        "size_bytes": record.size_bytes,
        "sha256": record.sha256,
        "text_extracted": extracted_text is not None,
        "created_at": record.created_at,
    }


@router.get("/documents")
def list_documents(db: Session = Depends(db_session)):
    documents = db.scalars(select(CandidateDocument).order_by(CandidateDocument.id.desc()))
    return [
        {"id": d.id, "filename": d.original_filename,
         "type": d.type or d.document_type, "document_type": d.document_type,
         "label": d.label, "path": d.path or d.stored_filename,
         "text": d.document_text(), "is_default": d.is_default,
         "content_type": d.content_type, "size_bytes": d.size_bytes,
         "text_extracted": d.extracted_text is not None, "created_at": d.created_at}
        for d in documents
    ]


@router.get("/documents/{document_id}/download")
def download_document(document_id: int, db: Session = Depends(db_session)):
    document = db.get(CandidateDocument, document_id)
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")
    path = settings.data_dir / "documents" / document.file_path()
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Stored document file is missing")
    return FileResponse(path, media_type=document.content_type or "application/octet-stream",
                        filename=document.original_filename)
