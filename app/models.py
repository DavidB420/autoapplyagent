from datetime import datetime, timezone
from enum import Enum
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from .db import Base

def utcnow():
    return datetime.now(timezone.utc)

class ApplicationStatus(str, Enum):
    DISCOVERED = "DISCOVERED"
    EVALUATED = "EVALUATED"
    QUEUED = "QUEUED"
    BROWSER_STARTED = "BROWSER_STARTED"
    QUESTIONS_EXTRACTED = "QUESTIONS_EXTRACTED"
    ANSWERS_GENERATED = "ANSWERS_GENERATED"
    FORM_FILLED = "FORM_FILLED"
    SUBMITTING = "SUBMITTING"
    SUBMITTED = "SUBMITTED"
    FAILED = "FAILED"
    # Paused states: the worker keeps the browser page open (until a timeout) and
    # waits for POST /applications/{id}/approve.
    NEEDS_REVIEW = "NEEDS_REVIEW"            # answers on the current page need a human
    NEEDS_HUMAN = "NEEDS_HUMAN"              # CAPTCHA, MFA, email verification, unknown page
    AWAITING_APPROVAL = "AWAITING_APPROVAL"  # filled, sitting on the ATS's final review page
    DRY_RUN_COMPLETE = "DRY_RUN_COMPLETE"    # dry_run mode finished; nothing was filled


class ApplicationMode(str, Enum):
    DRY_RUN = "dry_run"
    REVIEW = "review"
    AUTO = "auto"

class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    external_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(500))
    company: Mapped[str] = mapped_column(String(500))
    location: Mapped[str | None] = mapped_column(String(500))
    url: Mapped[str] = mapped_column(Text)
    ats: Mapped[str | None] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String(50), index=True)
    source_id: Mapped[str | None] = mapped_column(String(255), index=True)
    listing_url: Mapped[str | None] = mapped_column(Text)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime)
    location_match: Mapped[str | None] = mapped_column(String(30))   # local, remote, ... (geo.py)
    location_rank: Mapped[int | None] = mapped_column(Integer, index=True)  # 0 = local; lower first
    distance_km: Mapped[float | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    applications: Mapped[list["Application"]] = relationship(back_populates="job")

class Application(Base):
    __tablename__ = "applications"
    __table_args__ = (UniqueConstraint("job_id", name="uq_application_job"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), index=True)
    status: Mapped[str] = mapped_column(String(50), default=ApplicationStatus.DISCOVERED.value, index=True)
    score: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(String(20), default=ApplicationMode.REVIEW.value)
    documents_json: Mapped[str | None] = mapped_column(Text)  # {"resume_id": 3, "cover_letter_id": null, ...}
    generate_cover_letter: Mapped[bool] = mapped_column(Boolean, default=False)
    generated_cover_letter_id: Mapped[int | None] = mapped_column(ForeignKey("candidate_documents.id"))
    # Set by /approve; the worker consumes it to leave a paused state.
    resume_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    # The human approved submission at AWAITING_APPROVAL. Survives a restart of the run.
    submit_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    external_application_id: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    job: Mapped[Job] = relationship(back_populates="applications")
    events: Mapped[list["ApplicationEvent"]] = relationship(back_populates="application")
    fields: Mapped[list["ApplicationField"]] = relationship(back_populates="application")

class ApplicationEvent(Base):
    __tablename__ = "application_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("applications.id"), index=True)
    from_status: Mapped[str | None] = mapped_column(String(50))
    to_status: Mapped[str] = mapped_column(String(50))
    message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    application: Mapped[Application] = relationship(back_populates="events")

class ApplicationField(Base):
    """A form field seen on an ATS page, with the proposed answer and where it came from.

    `signature` (section | repeating group | label | type) identifies the field across
    re-runs of the same application, so human answers survive a browser restart.
    """
    __tablename__ = "application_fields"
    __table_args__ = (UniqueConstraint("application_id", "signature", name="uq_application_field"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("applications.id"), index=True)
    signature: Mapped[str] = mapped_column(String(1000))
    page_index: Mapped[int] = mapped_column(Integer, default=0)
    section: Mapped[str | None] = mapped_column(String(255))
    field_key: Mapped[str] = mapped_column(String(500))
    label: Mapped[str] = mapped_column(Text)
    field_type: Mapped[str] = mapped_column(String(30))
    required: Mapped[bool] = mapped_column(Boolean, default=False)
    options_json: Mapped[str | None] = mapped_column(Text)
    group_key: Mapped[str | None] = mapped_column(String(100))
    current_value: Mapped[str | None] = mapped_column(Text)
    answer: Mapped[str | None] = mapped_column(Text)
    answer_source: Mapped[str | None] = mapped_column(String(50))
    confidence: Mapped[str | None] = mapped_column(String(20))
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    evidence: Mapped[str | None] = mapped_column(Text)
    human_override: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    application: Mapped[Application] = relationship(back_populates="fields")


class AnswerBankEntry(Base):
    """An answer given on a past application, reusable for the same or a similar question.

    normalized_text is the question lowercased, without punctuation and with the employer's
    name removed. Only approved_by_human entries are ever reused.
    """
    __tablename__ = "answer_bank"
    __table_args__ = (UniqueConstraint("normalized_text", "field_type", name="uq_answer_bank_question"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    question: Mapped[str] = mapped_column(Text)
    normalized_text: Mapped[str] = mapped_column(String(1000), index=True)
    company_specific: Mapped[bool] = mapped_column(Boolean, default=False)  # question named the employer
    field_type: Mapped[str] = mapped_column(String(30))
    options_json: Mapped[str | None] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(50))
    approved_by_human: Mapped[bool] = mapped_column(Boolean, default=False)
    ats: Mapped[str | None] = mapped_column(String(50))
    company: Mapped[str | None] = mapped_column(String(500))
    application_id: Mapped[int | None] = mapped_column(ForeignKey("applications.id"))
    times_reused: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class TenantCredential(Base):
    """ATS login for one employer tenant. The password is Fernet-encrypted with CREDENTIALS_KEY."""
    __tablename__ = "tenant_credentials"
    __table_args__ = (UniqueConstraint("ats", "tenant", name="uq_tenant_credential"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ats: Mapped[str] = mapped_column(String(50))
    tenant: Mapped[str] = mapped_column(String(255))
    username: Mapped[str] = mapped_column(String(255))
    password_encrypted: Mapped[str] = mapped_column(Text)
    created_by_agent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Question(Base):
    __tablename__ = "questions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("applications.id"), index=True)
    question_text: Mapped[str] = mapped_column(Text)
    answer_text: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

class CandidateProfile(Base):
    __tablename__ = "candidate_profile"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    full_name: Mapped[str | None] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(100))
    location: Mapped[str | None] = mapped_column(String(255))
    resume_text: Mapped[str | None] = mapped_column(Text)
    profile_json: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class CompanyStatus(str, Enum):
    UNVERIFIED = "unverified"  # found somewhere, board not checked yet
    ACTIVE = "active"          # board API answered; polled for jobs
    DEAD = "dead"              # board 404s / keeps failing; skipped
    UNSUPPORTED = "unsupported"  # known careers site on an ATS we can't poll yet
    RESOLVED = "resolved"      # careers page already checked for a board


class Company(Base):
    """A company job board that discovery polls. Grows automatically as
    boards are found in job links, HN posts, career pages, and the seed list."""
    __tablename__ = "companies"
    __table_args__ = (UniqueConstraint("ats", "board", name="uq_company_board"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ats: Mapped[str] = mapped_column(String(50), index=True)      # greenhouse, lever, ashby, workday, ...
    board: Mapped[str] = mapped_column(String(255))               # token / slug / org; workday: "tenant/site"
    host: Mapped[str | None] = mapped_column(String(255))         # workday host, lever region host
    name: Mapped[str | None] = mapped_column(String(500))
    careers_url: Mapped[str | None] = mapped_column(Text)
    found_via: Mapped[str | None] = mapped_column(String(100))    # seed, hn, careers_page, job_link, manual
    status: Mapped[str] = mapped_column(String(20), default=CompanyStatus.UNVERIFIED.value, index=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    runs_without_match: Mapped[int] = mapped_column(Integer, default=0)
    last_job_count: Mapped[int | None] = mapped_column(Integer)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DiscoveryState(Base):
    """Small key/value store for discovery bookkeeping (e.g. processed HN threads)."""
    __tablename__ = "discovery_state"
    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
class GeneratedAnswer(Base):
    __tablename__ = "generated_answers"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(100), default="unknown")
    needs_review: Mapped[bool] = mapped_column(default=True)
    evidence: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CandidateDocument(Base):
    __tablename__ = "candidate_documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    type: Mapped[str] = mapped_column(String(50), default="other")
    path: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str | None] = mapped_column(Text)
    # Compatibility storage used by releases predating `type`/`path`/`text`.
    original_filename: Mapped[str] = mapped_column(String(500))
    stored_filename: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    document_type: Mapped[str] = mapped_column(String(50), default="other")
    content_type: Mapped[str | None] = mapped_column(String(255))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    extracted_text: Mapped[str | None] = mapped_column(Text)
    label: Mapped[str | None] = mapped_column(String(255))
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    generated: Mapped[bool] = mapped_column(Boolean, default=False)
    application_id: Mapped[int | None] = mapped_column(ForeignKey("applications.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    def __init__(self, **kwargs):
        if "type" not in kwargs and "document_type" in kwargs:
            kwargs["type"] = kwargs["document_type"]
        if "document_type" not in kwargs and "type" in kwargs:
            kwargs["document_type"] = kwargs["type"]
        if "path" not in kwargs and "stored_filename" in kwargs:
            kwargs["path"] = kwargs["stored_filename"]
        if "stored_filename" not in kwargs and "path" in kwargs:
            kwargs["stored_filename"] = kwargs["path"]
        if "text" not in kwargs and "extracted_text" in kwargs:
            kwargs["text"] = kwargs["extracted_text"]
        if "extracted_text" not in kwargs and "text" in kwargs:
            kwargs["extracted_text"] = kwargs["text"]
        super().__init__(**kwargs)

    def file_path(self) -> str:
        return self.path or self.stored_filename

    def document_text(self) -> str | None:
        return self.text if self.text is not None else self.extracted_text
