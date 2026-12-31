from datetime import datetime
from typing import Any, Literal
from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator


DocumentType = Literal["resume", "cover_letter", "transcript", "other"]

class JobCreate(BaseModel):
    external_id: str
    title: str
    company: str
    location: str | None = None
    url: HttpUrl
    ats: str | None = None
    description: str | None = None

class JobResponse(JobCreate):
    id: int
    url: str
    source: str | None = None
    listing_url: str | None = None
    posted_at: datetime | None = None
    location_match: str | None = None
    distance_km: float | None = None
    model_config = {"from_attributes": True}

class ApplicationResponse(BaseModel):
    id: int
    job_id: int
    status: str
    score: int | None
    error: str | None
    mode: str | None = None
    generate_cover_letter: bool = False
    generated_cover_letter_id: int | None = None
    external_application_id: str | None = None
    model_config = {"from_attributes": True}


class ApplicationDocuments(BaseModel):
    resume_id: int | None = None  # default: the most recent document of type "resume"
    cover_letter_id: int | None = None
    transcript_id: int | None = None


class ApplicationRequest(BaseModel):
    url: HttpUrl | None = None
    job_id: int | None = None
    documents: ApplicationDocuments = ApplicationDocuments()
    generate_cover_letter: bool = False
    mode: Literal["dry_run", "review", "auto"] = "review"

    @model_validator(mode="after")
    def one_target(self):
        if (self.url is None) == (self.job_id is None):
            raise ValueError("Provide exactly one of url or job_id")
        return self


class ApplicationFieldResponse(BaseModel):
    id: int
    page_index: int
    section: str | None
    label: str
    field_type: str
    required: bool
    options: list[str] | None = None
    group_key: str | None
    current_value: str | None
    answer: str | None
    answer_source: str | None
    confidence: str | None
    needs_review: bool
    evidence: str | None
    human_override: bool
    model_config = {"from_attributes": True}


class ApplicationFieldUpdate(BaseModel):
    """Set an answer (null = leave the field blank). Omit `answer` to approve the proposed one."""
    answer: str | list[str] | None = None


class CredentialUpsert(BaseModel):
    username: str
    password: str


class CandidateContact(BaseModel):
    name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    phone: str | None = None
    address: str | None = None
    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None
    linkedin: str | None = None
    github: str | None = None
    website: str | None = None

    model_config = {"extra": "forbid"}

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str | None) -> str | None:
        if value is not None:
            value = value.strip()
            if not value or value.count("@") != 1 or any(c.isspace() for c in value):
                raise ValueError("email must be a valid email address")
            local, domain = value.rsplit("@", 1)
            if not local or "." not in domain or domain.startswith(".") or domain.endswith("."):
                raise ValueError("email must be a valid email address")
        return value


class WorkAuthorization(BaseModel):
    country: str | None = None
    authorized_to_work: bool | None = None
    requires_sponsorship_now: bool | None = None
    requires_sponsorship_future: bool | None = None
    # Legacy key used by the answer resolver.
    requires_sponsorship: bool | None = None

    model_config = {"extra": "forbid"}


class WorkHistoryEntry(BaseModel):
    employer: str | None = None
    company: str | None = None
    title: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    start: str | None = None
    end: str | None = None
    location: str | None = None
    description: str | None = None
    highlights: list[str] = Field(default_factory=list)

    model_config = {"extra": "forbid"}

    @model_validator(mode="after")
    def require_employer_and_title(self):
        if not (self.employer or self.company):
            raise ValueError("work history entry requires employer (or legacy company)")
        if not self.title:
            raise ValueError("work history entry requires title")
        return self


class EducationEntry(BaseModel):
    school: str | None = None
    institution: str | None = None
    degree: str | None = None
    field: str | None = None
    gpa: str | float | None = None
    start_date: str | None = None
    end_date: str | None = None
    start: str | None = None
    end: str | None = None

    model_config = {"extra": "forbid"}

    @model_validator(mode="after")
    def require_school(self):
        if not (self.school or self.institution):
            raise ValueError("education entry requires school (or legacy institution)")
        return self


class CandidatePreferences(BaseModel):
    salary_expectation: str | None = None
    willing_to_relocate: bool | None = None
    relocation: bool | str | None = None
    start_date: str | None = None
    notice_period: str | None = None

    model_config = {"extra": "forbid"}


class SelfIdentification(BaseModel):
    gender: str = "I don't wish to answer"
    race_ethnicity: str = "I don't wish to answer"
    veteran_status: str = "I don't wish to answer"
    disability_status: str = "I don't wish to answer"

    model_config = {"extra": "forbid"}


class Certification(BaseModel):
    name: str
    issuer: str | None = None
    date: str | None = None

    model_config = {"extra": "forbid"}


class CandidateProfileSchema(BaseModel):
    contact: CandidateContact = Field(default_factory=CandidateContact)
    work_authorization: WorkAuthorization | None = None
    work_history: list[WorkHistoryEntry] = Field(default_factory=list)
    experience: list[WorkHistoryEntry] = Field(default_factory=list)
    education: list[EducationEntry] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    certifications: list[str | Certification] = Field(default_factory=list)
    preferences: CandidatePreferences = Field(default_factory=CandidatePreferences)
    self_identification: SelfIdentification = Field(default_factory=SelfIdentification)

    model_config = {"extra": "allow"}


# Public schema name; the ORM model lives in app.models.
CandidateProfile = CandidateProfileSchema


class CandidateProfileUpdate(CandidateProfileSchema):
    # Compatibility with the original flat columns and envelope.
    full_name: str | None = None
    email: str | None = None
    phone: str | None = None
    location: str | None = None
    structured_profile: dict | None = None

    model_config = {"extra": "forbid"}

    @model_validator(mode="after")
    def validate_legacy_envelope(self):
        if self.structured_profile is not None:
            CandidateProfileSchema.model_validate(self.structured_profile)
        return self


class AnswerCreate(BaseModel):
    question: str


class AnswerResponse(BaseModel):
    id: int
    question: str
    answer: str
    source: str
    needs_review: bool
    evidence: str | None
    created_at: datetime
    model_config = {"from_attributes": True}


class AnswerBankResponse(BaseModel):
    id: int
    question: str
    normalized_text: str
    company_specific: bool
    field_type: str
    options: list[str] | None = None
    answer: str
    source: str
    approved_by_human: bool
    ats: str | None
    company: str | None
    application_id: int | None
    times_reused: int
    updated_at: datetime
    model_config = {"from_attributes": True}


class AnswerBankUpdate(BaseModel):
    answer: str | None = None
    approved_by_human: bool | None = None
