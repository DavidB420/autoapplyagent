1. Application request API
New endpoints (FastAPI, app/main.py or a new app/api/applications.py router):

Method	Path	Purpose
POST	/applications/requests	Submit a job to apply to, by job_id or raw url. Creates the Job if it's missing and detects the ATS. Returns the Application.
GET	/applications/{id}	Status (exists today)
GET	/applications/{id}/fields	Every extracted form field with its proposed answer, answer source and confidence
PATCH	/applications/{id}/fields/{field_id}	Human overrides or approves an answer
POST	/applications/{id}/approve	Resume a paused application: continue filling or submit
POST	/applications/{id}/cancel	Stop and close the browser page
GET	/applications/{id}/screenshots	Per-step screenshots for auditing
Example request body:

{
  "url": "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Remote/Software-Engineer_JR12345",
  "job_id": null,
  "documents": { "resume_id": 3, "cover_letter_id": null, "transcript_id": 5 },
  "generate_cover_letter": true,
  "mode": "review"
}
mode can be:

dry_run: extract fields and propose answers without filling anything. Good for testing adapters.
review (default): fill the form, then stop at the ATS's final review page and wait for /approve.
auto: submit without stopping. Only allowed when AUTO_SUBMIT=true and every required field came from a high-confidence source (see §3).
Requests go into the existing worker queue. The endpoint never drives the browser synchronously.

2. Candidate data layer
Documents
POST /candidate/documents (multipart): upload with type set to resume | cover_letter | transcript | other, plus an optional label, e.g. "ML resume".
Files go under data/documents/ (gitignored). Text is extracted when the file is uploaded (pypdf/pdfplumber for PDFs, python-docx for DOCX) and stored in a new CandidateDocument table: id, type, label, path, text, is_default, created_at.
Supports several resumes and picks one per job: either an explicit choice in the request, or the evaluator picks the closest match.
Structured profile
Expand CandidateProfile.profile_json into a validated Pydantic schema. This is the source of truth for anything legal or factual:

Contact: name, email, phone, address, LinkedIn, GitHub, website
Work authorization: authorized to work in country X, needs sponsorship now or in the future
Work history: employer, title, start/end, location, description. Workday's "My Experience" section needs this as structured entries, not just resume text.
Education: school, degree, field, GPA, start/end. Can be filled from the transcript, but a human confirms it.
Skills, languages, certifications
Preferences: salary expectation, relocation, start date, notice period
Voluntary self-identification (gender, race/ethnicity, veteran, disability). Defaults to "I don't wish to answer" unless the user sets it explicitly.
GET/PUT /candidate/profile to manage it. There's also an optional "bootstrap from resume" endpoint where an LLM drafts the profile from the resume text and the user reviews it before saving.

Answer bank (past applications)
Every answered question gets saved, the way the Question table does now, plus:

normalized_text (lowercased, punctuation and company name stripped) and an embedding or fuzzy hash for matching
field_type, options (for selects/radios), answer, source, approved_by_human: bool, ats, company
Approved answers from earlier applications are reused for the same or a similar question, e.g. "Have you ever worked for {company} before?" or "How did you hear about us?"
3. Answer resolver
A new app/services/answers.py. For each extracted field, try these sources in order and stop at the first that gives a confident answer:

Deterministic profile mapping: name, email, phone, address, work authorization, education and work-history entries. Confidence: high.
Answer bank: an exact or near-exact match to a human-approved past answer. Confidence: high. If the match is only similar, confidence is medium.
LLM with retrieved context (LLMClient): pass only the relevant snippets from the profile, resume, cover letter, transcript and similar past answers. For select/radio fields, the model must pick one of the given options. Confidence: medium.
NEEDS_REVIEW: the LLM returned NEEDS_REVIEW, or a required field has no answer, or the field is legal or attestation-type (signatures, "I certify…", background-check consent). The application pauses.
Every answer records its source and confidence so the review UI and API can show where it came from.

Cover letters: if the posting has a cover-letter field or upload and generate_cover_letter is set, generate one from the base cover letter, the resume and the job description. Save it as a CandidateDocument linked to the application. In review mode it's always shown for approval.

4. Adapter interface changes
ApplicationQuestion(text, required) is too thin for real ATS forms. Proposed app/ats/base.py:

class FieldType(str, Enum):
    TEXT = "text"; TEXTAREA = "textarea"; SELECT = "select"; RADIO = "radio"
    CHECKBOX = "checkbox"; MULTISELECT = "multiselect"; DATE = "date"
    FILE = "file"; REPEATING_GROUP = "repeating_group"  # work history / education

@dataclass
class FormField:
    id: str                      # stable per-page key (e.g. data-automation-id)
    label: str
    type: FieldType
    required: bool
    options: list[str] | None
    section: str | None          # e.g. "My Experience", "Voluntary Disclosures"
    current_value: str | None    # pre-filled by ATS resume parsing

class StepResult(Enum):
    NEXT_PAGE = ...; REVIEW_PAGE = ...; SUBMITTED = ...; NEEDS_HUMAN = ...

class ATSAdapter(Protocol):
    name: str
    async def open(self, page: Page, url: str) -> None
    async def ensure_authenticated(self, creds: TenantCredentials | None) -> None  # login / create account
    async def upload_resume(self, path: Path) -> None   # many ATSs autofill from it
    async def extract_fields(self) -> list[FormField]   # current page only
    async def fill(self, field: FormField, value: Any) -> None
    async def advance(self) -> StepResult               # "Save and Continue" / "Next"
    async def submit(self) -> ApplicationResult
    def detect_blocker(self) -> str | None              # captcha, MFA, email verification, unknown layout
The worker loop becomes a page-by-page cycle: extract → resolve → fill → screenshot → advance. It repeats until it reaches REVIEW_PAGE, then either pauses (review mode) or submits (auto mode).

State machine additions
NEEDS_REVIEW: there are unresolved or unapproved answers. /approve moves it back to the fill step.
NEEDS_HUMAN: CAPTCHA, MFA, email verification code, or an unrecognized page. Keep the browser page and session alive, with a timeout, so the user can step in. Optionally expose a VNC/noVNC view, or run headed on the Pi.
AWAITING_APPROVAL: the form is filled and sitting on the final review page.
DRY_RUN_COMPLETE: terminal state for dry_run.
Valid transitions: ANSWERS_GENERATED -> NEEDS_REVIEW -> ANSWERS_GENERATED and FORM_FILLED -> AWAITING_APPROVAL -> SUBMITTING.

Credentials
Workday and SuccessFactors use one account per employer tenant, and iCIMS often does too. Add a TenantCredential table (ats, tenant, username, password_encrypted, created_at), encrypted with a key from .env (CREDENTIALS_KEY, Fernet). The adapter can create an account when none exists, using a generated password and the profile email. If the ATS sends a verification email, the application moves to NEEDS_HUMAN. Optional later work: read verification codes over IMAP.

5. Per-ATS notes
Workday (*.myworkdayjobs.com, *.myworkdaysite.com)
WorkdayUrl parsing already exists in app/discovery/urls.py, so tenant and site can come from there.
Flow: Apply → "Autofill with Resume" / "Apply Manually" → sign in or create account → multi-step wizard: My Information → My Experience → Application Questions → Voluntary Disclosures → Self Identify → Review.
Prefer data-automation-id attributes as selectors. They're fairly consistent across tenants, unlike CSS classes.
The resume autofill often gets work history and education wrong. Compare autofilled values with the structured profile and correct them.
Dropdowns are custom widgets, not <select>. They need click → type → choose an option. Dates are split into separate month and year inputs.
Work experience and education are repeating groups with "Add" buttons.
iCIMS (*.icims.com)
The application form is often inside an iframe (#icims_content_iframe). The adapter has to work inside the frame.
Fields vary a lot by customer configuration, so rely on generic label→input extraction rather than hard-coded selectors.
Flow is usually: email/login gate → resume upload with parsing → profile pages → screening questions → EEO → e-signature. The e-signature always routes to review.
SAP SuccessFactors (career*.successfactors.com, *.successfactors.eu, jobs.sap.com, and custom domains via /career?company=)
Not detected yet. Add successfactors to detect_ats and canonical_job_id. The company and career_job_req_id query params identify the posting.
Requires creating an account per company. The forms are long, single-page or few-page, and highly customized.
Some tenants use the newer "Recruiting Marketing" (RMK) career sites, which wrap the classic apply flow. Handle the redirect.
Shared approach
Write a generic form extractor first: walk visible label/aria-label/aria-labelledby → input pairs and classify their types. Each ATS adapter then only adds navigation, authentication and widget-specific handling. This also gives a fallback for unknown ATSs later.

6. Safety and operations
AUTO_SUBMIT=false by default. review mode is the default for API requests.
Never answer legal attestations, signatures or self-identification beyond what the profile says explicitly.
Screenshot every page plus a final HTML snapshot, saved under data/applications/{id}/, so there's an audit trail.
At most one application at a time on the Pi, using the single persistent browser. Add a randomized delay between applications and a daily cap (MAX_APPLICATIONS_PER_DAY).
On an unknown layout, take a screenshot and go to NEEDS_HUMAN. Never guess-click.
7. Testing
Save HTML fixtures of each ATS's pages (scrubbed of personal data) under tests/fixtures/ats/, then run adapters against them with Playwright and page.set_content or a local static server.
Unit-test the answer resolver: profile mapping, answer-bank matching, select-option constraints, and the NEEDS_REVIEW fallthrough.
dry_run against a real posting, for manual checks without submitting anything.
Acceptance criteria

POST /applications/requests accepts a URL or job_id and queues an application with mode

Document upload plus text extraction for resume, cover letter and transcript; multiple resumes supported

Structured candidate profile schema with GET/PUT endpoints

Answer bank stores and reuses human-approved answers across applications

Answer resolver with source and confidence for every field; NEEDS_REVIEW when unsure

Expanded ATSAdapter interface and page-by-page worker loop

New states: NEEDS_REVIEW, NEEDS_HUMAN, AWAITING_APPROVAL, DRY_RUN_COMPLETE

Encrypted per-tenant credential storage

Workday adapter reaches the review page in dry_run/review mode on at least 3 different tenants

iCIMS adapter, same bar

SuccessFactors detection plus adapter, same bar

Per-step screenshots and the fields/approve API

Fixture-based tests for each adapter and for the resolver
Suggested order of work
Candidate data layer: documents, profile, answer bank
Answer resolver plus the dry_run pipeline, using the generic form extractor
Adapter interface, state machine changes and review/approve endpoints
Workday adapter, since it's the most common
iCIMS adapter
SuccessFactors detection plus adapter
Generated cover letters, optional IMAP verification codes
Some choices you may want to change before posting:

New dependencies: it brings in PDF and DOCX parsing libraries and Fernet encryption for stored logins.
Not detected yet: SuccessFactors isn't recognized by detect_ats today, so the issue includes adding that.
Default mode: I made review (fill everything, stop before submitting) the default rather than auto-submit, to match the README's rules.
Size: if it's too much for one ticket, sections 2–3 (candidate data and answer resolver) and 4–5 (adapters) split cleanly into separate issues.