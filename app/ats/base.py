"""ATS adapter interface.

An adapter drives one application in one Playwright page. The worker calls it
page by page: extract_fields -> (resolve answers) -> fill -> advance, until
advance() reports the ATS's final review page. Adapters never decide answers;
they only read and write the form.
"""
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

from playwright.async_api import Page


class FieldType(str, Enum):
    TEXT = "text"
    TEXTAREA = "textarea"
    SELECT = "select"
    RADIO = "radio"
    CHECKBOX = "checkbox"
    MULTISELECT = "multiselect"
    DATE = "date"
    FILE = "file"
    REPEATING_GROUP = "repeating_group"  # work history / education "Add" sections


@dataclass
class FormField:
    id: str                          # stable per-page key; also the DOM handle (data-aa-key)
    label: str
    type: FieldType
    required: bool = False
    options: list[str] | None = None
    section: str | None = None       # e.g. "My Experience", "Voluntary Disclosures"
    current_value: str | None = None  # pre-filled by the ATS (e.g. resume autofill)
    group: str | None = None         # repeating-group entry, e.g. "workExperience-1"


class StepResult(str, Enum):
    NEXT_PAGE = "next_page"      # another form page is showing
    REVIEW_PAGE = "review_page"  # the ATS's final review page; next action is submit
    SUBMITTED = "submitted"
    NEEDS_HUMAN = "needs_human"


@dataclass
class ApplicationResult:
    submitted: bool
    external_application_id: str | None = None
    message: str | None = None


@dataclass
class TenantCredentials:
    username: str
    password: str


class NeedsHuman(Exception):
    """CAPTCHA, MFA, email verification, failed login, or a page we don't recognise.

    The worker keeps the page open so a person can step in.
    """


class CredentialStore(Protocol):
    """Per-(ats, tenant) login storage handed to ensure_authenticated()."""

    def get(self) -> TenantCredentials | None: ...
    def create(self) -> TenantCredentials:
        """Generate, persist and return new credentials for account creation."""
        ...


@dataclass
class FillError:
    field_id: str
    message: str


class ATSAdapter(Protocol):
    name: str
    page: Page

    def tenant(self) -> str: ...
    async def open(self, url: str) -> None: ...
    async def ensure_authenticated(self, store: CredentialStore) -> None: ...
    async def current_step(self) -> StepResult: ...
    async def section(self) -> str | None: ...
    async def extract_fields(self) -> list[FormField]: ...
    async def fill(self, field: FormField, value: Any) -> None: ...
    async def advance(self) -> StepResult: ...
    async def submit(self) -> ApplicationResult: ...
    async def detect_blocker(self) -> str | None: ...
    # Optional: adapters with repeating sections (Workday "My Experience") also define
    #   async def add_entries(self, wanted: dict[str, int]) -> dict[str, int]
    # which the worker calls before extract_fields() on every page.


@dataclass
class ResolvedAnswer:
    value: Any                 # str, list[str] for multiselect, Path for files, None = leave blank
    source: str                # human | profile | default | llm | document | none
    confidence: str            # high | medium | none
    needs_review: bool = False
    evidence: str | None = None
    extra: dict = field(default_factory=dict)
