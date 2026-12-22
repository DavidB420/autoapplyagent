# Pi Job Application Agent

Initial Python/FastAPI codebase for a Raspberry Pi 5 (8 GB).

Architecture:
- FastAPI API
- SQLite + WAL persistence
- Autonomous background worker
- One persistent Playwright browser
- Provider-agnostic cloud LLM adapter
- ATS adapter boundaries for Workday/iCIMS/etc.

Application state:
DISCOVERED -> EVALUATED -> QUEUED -> BROWSER_STARTED -> QUESTIONS_EXTRACTED
-> ANSWERS_GENERATED -> FORM_FILLED -> SUBMITTING -> SUBMITTED
(per ATS page: QUESTIONS_EXTRACTED -> ANSWERS_GENERATED -> FORM_FILLED, repeated;
paused states NEEDS_REVIEW / NEEDS_HUMAN / AWAITING_APPROVAL; dry runs end in DRY_RUN_COMPLETE)

This starter deliberately does not include site-specific ATS selectors or CAPTCHA
bypassing. Those belong in dedicated adapters and must respect each site's rules.

Run:
    python -m venv .venv
    # Windows PowerShell: .venv\Scripts\Activate.ps1
    # Linux/macOS: source .venv/bin/activate
    pip install -r requirements.txt
    playwright install chromium
    cp .env.example .env
    uvicorn app.main:app --host 0.0.0.0 --port 8000

Docker:
    docker compose up --build

API docs:
    http://localhost:8000/docs

The agent must only submit factual applications and must not fabricate
qualifications, work authorization, education, experience, or answers.

## Candidate profile and answer drafting (added in v0.2)

The candidate knowledge base is stored in the existing SQLite database. No second
engine or database is created. Existing `candidate_profile` data is retained, and
`generated_answers` is added automatically by `create_all` on startup.

- `POST /candidate/resume` — upload a PDF, DOCX, or TXT resume (10 MB maximum).
- `GET /candidate` — read the saved candidate profile and extracted resume text.
- `GET /candidate/profile` — read the validated structured profile.
- `PUT /candidate/profile` — validate and update contact, work authorization, work
  history, education, skills, languages, certifications, preferences, and voluntary
  self-identification.
- `POST /answers` — draft an answer using the saved profile and configured cloud LLM.
- `GET /answers` and `GET /answers/{answer_id}` — review saved drafts.

Example answer request:

```json
{
  "question": "Describe your experience with Python and machine learning."
}
```

Generated answers are marked `needs_review` by default unless the model explicitly
returns otherwise. Review the answer and its evidence before using it in an application.
The answer endpoint does not submit applications; applying is handled by the ATS apply
worker described below.

The existing `candidate_profile` table is reused. The new `generated_answers` table is
created on startup; this is additive and does not require dropping or replacing the
existing database. For production use, add Alembic migrations before further schema
changes.


## Structured resume extraction and supporting documents (v0.3)

- `POST /candidate/resume` — extracts selectable text from PDF/DOCX/TXT, saves it in the candidate profile, and asks the configured LLM to produce structured JSON for contact details, summary, skills, education, experience, projects, certifications, and uncertain fields. The extraction is stored under `structured_profile.resume_extraction`; existing manually entered profile data is preserved. If the LLM is not configured or fails, the raw resume text is still saved and the response reports the extraction status.
- `POST /candidate/documents` — saves an original copy under `data/documents/` and
  stores it in SQLite. Use multipart `file`, `type` (or legacy `document_type`),
  optional `label`, and `is_default`. Supported types are `resume`, `cover_letter`,
  `transcript`, and `other`. PDF/DOCX/TXT/MD text is extracted when possible.
- `GET /candidate/documents` — list saved documents.
- `GET /candidate/documents/{id}/download` — download the original uploaded file.

Uploaded supporting documents are limited to 10 MB each. Docker Compose already mounts `./data` to `/app/data`, so the originals persist across container rebuilds and restarts. Keep `data/` private because it contains personal application documents. Scanned PDF OCR, advanced layout/table reconstruction, and human review/editing of extracted structured fields are not included yet.

## Using Ollama (local LLM)

1. Install Ollama and pull a model: `ollama pull qwen2.5:3b`.
2. Set `LLM_BASE_URL`, `LLM_MODEL` in `.env` (see `.env.example`). `LLM_BASE_URL` must be the full
   chat-completions endpoint, e.g. `http://127.0.0.1:11434/v1/chat/completions`.
3. If the app runs in Docker, `127.0.0.1` points at the container. Use
   `http://host.docker.internal:11434/v1/chat/completions` (the compose file maps this name), and make Ollama
   listen on all interfaces: `OLLAMA_HOST=0.0.0.0` (for a systemd service, `sudo systemctl edit ollama`
   and add `Environment="OLLAMA_HOST=0.0.0.0"`). `0.0.0.0` exposes Ollama to your network; avoid on public Wi-Fi.
4. After code changes, rebuild: `docker compose up -d --build`. After `.env`/compose changes:
   `docker compose up -d --force-recreate`.

Structured extraction on CPU can take several minutes; the extraction timeout is 600 seconds. On success,
empty `full_name`, `email`, `phone` and `location` are filled from the extraction (manual values are never overwritten).

## Applying through Workday, iCIMS, and SuccessFactors (v0.4)

`POST /applications/requests` queues an application; the background worker drives the
browser. Nothing is submitted without a human approval unless `AUTO_SUBMIT=true` **and**
the request used `mode: "auto"` **and** every required answer came from a high-confidence
source (profile mapping, a document, a self-ID default, or a person).

```json
{ "url": "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Remote/Software-Engineer_JR12345",
  "documents": { "resume_id": 3, "cover_letter_id": null, "transcript_id": null },
  "mode": "review" }
```

- `mode`: `dry_run` (sign in, extract and propose answers while never filling,
  uploading, adding entries, or submitting). It advances through every page the ATS
  permits without form mutation. If an ATS requires completed fields to advance, it
  completes at that safe boundary instead of bypassing validation.
  `review` (default: fill every page, pause on the ATS review page), or `auto`.
- Upload resumes with `POST /candidate/documents` and `type=resume`. An explicit
  document ID wins; otherwise the default is used. When several non-default resumes
  exist, the worker chooses the one with the strongest text/label overlap with the
  posting.
- Per page the worker extracts fields, resolves answers, fills, screenshots, and continues.
  Answers come from, in order: a person's earlier answer, documents, the candidate profile
  (contact, `work_authorization`, `preferences`, `self_identification`, experience/education;
  see `app/services/answers.py`), the answer bank, the ATS's own pre-filled value, then the LLM. Legal
  attestations, signatures and consents always go to a person. Work authorization,
  sponsorship and salary are never guessed. Self-identification questions are declined
  unless the profile states an answer.
- Pauses:
  - `NEEDS_REVIEW`: see `GET /applications/{id}/fields`, answer with
    `PATCH /applications/{id}/fields/{field_id}` (`{"answer": ...}`, or `{}` to accept the
    proposal), then `POST /applications/{id}/approve`.
  - `NEEDS_HUMAN`: CAPTCHA, email verification, MFA, failed login, or an unknown page. The
    reason is in `error`. Deal with it (set `BROWSER_HEADLESS=false` to see the browser), then approve.
  - `AWAITING_APPROVAL`: the form is on the ATS review page; approve to submit.
  - While one application is paused no other starts. After `PAUSED_SESSION_TIMEOUT_MINUTES`
    the page is closed; approving later re-runs the application with the saved answers.
- `POST /applications/{id}/cancel` stops an application. `GET /applications/{id}/screenshots`
  lists a PNG and an HTML snapshot of every page (stored in `data/applications/{id}/`).
- Accounts: Workday (and many iCIMS portals) need an account per employer. If none is stored,
  the agent creates one with the profile email and a generated password, stored
  Fernet-encrypted with `CREDENTIALS_KEY` (required; see `.env.example`). Store an existing
  login with `PUT /credentials/{ats}/{tenant}` (`{"username": ..., "password": ...}`); list
  with `GET /credentials`. Email verification after sign-up pauses as `NEEDS_HUMAN`.
- Workday "My Experience": the worker clicks Add / Add Another until there is one Work
  Experience entry per profile job and one Education entry per school, then fills them from
  the profile. Entries created by resume autofill are kept and corrected, never deleted.
  Dates such as "June 2021" or "06/2021" are converted, and a current job's To date is left
  empty. Dry runs don't add entries.
- iCIMS work history / education: sections are found by their heading ("Work Experience",
  "Employment History", "Education", ...). Within a section, each repeat of the first
  field's label (e.g. "Employer") starts a new entry. The worker clicks the section's
  Add / Add Another button until there is one entry per profile job or school. Profile
  dates are written as MM/YYYY (or as the input's placeholder asks), and separate
  Month / Year fields get the matching part.
- SuccessFactors: classic career sites and RMK redirects are detected across
  `successfactors.com`, `successfactors.eu`, `jobs.sap.com`, and custom
  `/career?company=...` URLs. Company plus requisition query parameters provide a
  stable posting ID. Forms use the shared label-to-input extractor; blockers and
  verification steps remain human-only.
- Set `generate_cover_letter: true` to generate a document asynchronously from the
  selected resume, structured profile, job description, and optional base cover
  letter. The generated text is stored as a `CandidateDocument`, linked to the
  application, and exposed as a required field in
  `GET /applications/{id}/fields`. Review mode cannot continue until it is edited or
  approved through the field PATCH endpoint.
- Answer bank (`GET /answer-bank`, `PATCH`/`DELETE /answer-bank/{id}`): every answer a
  person gives or approves through `PATCH /applications/{id}/fields/...` is saved, and so is
  every LLM answer of a submitted application (unapproved). Only approved entries are reused,
  on later applications to any employer: the same question gives a high-confidence answer,
  a similar one (≥ 90% text similarity) a medium one. Questions are compared without the
  employer's name. Answers to "Have you worked for <employer>?"-type questions are reused at
  medium confidence only, and not at all if the new employer is in your work history.
  Select/radio answers must match one of the new form's options. Attestations, signatures,
  consents, self-identification and files are never banked. Work-authorization and
  preference questions the profile doesn't answer reuse only exact matches.
- Limits: one active Playwright page/application at a time, `MAX_APPLICATIONS_PER_DAY`,
  and a random `APPLY_DELAY_MIN_SECONDS`..`APPLY_DELAY_MAX_SECONDS` pause between
  starts. A paused application continues to block later applications until it is
  approved, cancelled, or reaches the configured pause timeout and is then explicitly
  approved for restart.
- Operational configuration is fail-safe: `AUTO_SUBMIT=false` is the default, review
  is the default mode, legal attestations/signatures are never proposed automatically,
  daily caps are non-negative, and delay ranges are validated at startup.

Tests: `pytest`. Browser tests in `tests/test_apply_adapters.py` run the adapters and the
full worker against synthetic fixtures in `tests/fixtures/ats/`, and are skipped when
Chromium can't launch. To run them in Docker:
`docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD":/work -w /work mcr.microsoft.com/playwright/python:v1.66.0-noble bash -c "pip install -q -r requirements.txt pytest && pytest"`.
The fixtures copy each ATS's DOM conventions but are not captures of real tenants. Add
scrubbed real pages from `data/applications/<id>/*.html` as they are collected.

### Real-tenant dry-run validation

Run the API from the project root first:

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# WSL/Linux/macOS instead:
# source .venv/bin/activate

pip install -r requirements.txt
python -m playwright install chromium
cp .env.example .env
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Before starting the run, copy any required candidate details into
`GET/PUT /candidate/profile`, upload the intended documents through
`POST /candidate/documents`, and configure `LLM_BASE_URL`, `LLM_MODEL`, and
`CREDENTIALS_KEY` in `.env`. Keep `AUTO_SUBMIT=false`. Dry-run mode does not fill
forms or submit applications, but it can still open a login/account flow; do not use
credentials for an account you are not authorized to test.

In a second terminal, with the virtual environment active, run one or more quoted
posting URLs:

```bash
python scripts/validate_dry_runs.py \
  "https://company1.wd5.myworkdayjobs.com/.../job/..." \
  "https://company2.wd5.myworkdayjobs.com/.../job/..." \
  "https://company3.wd5.myworkdayjobs.com/.../job/..."
```

On Windows PowerShell, place the command on one line or use a backtick (`` ` ``)
instead of the line-continuation backslash. Always quote URLs because `&` is treated
as a command separator by many shells.

Run the command separately with at least three different real tenants for each
supported ATS: Workday, iCIMS, and SuccessFactors. The validator submits each URL as
`mode: "dry_run"`, waits for a result, and prints one JSON record containing the
final status, extracted-field count, and screenshot count. `DRY_RUN_COMPLETE` means
the adapter reached either the review/confirmation boundary or the first page that
required form mutation to continue. `NEEDS_HUMAN` means validation is incomplete and
usually requires CAPTCHA, MFA, email verification, or a layout/account action by a
person. `FAILED` indicates an adapter or infrastructure error. The script never
approves or submits an application.

Useful options:

```bash
# API is listening somewhere other than localhost:8000
python scripts/validate_dry_runs.py --api http://127.0.0.1:8011 "URL"

# Allow up to 15 minutes per posting before reporting an incomplete run
python scripts/validate_dry_runs.py --timeout 900 "URL1" "URL2"
```

The worker records HTML and screenshots under `data/applications/<id>/`. Review and
scrub those files before adding captures to `tests/fixtures/ats/`; they may contain
personal or account data.

Not yet implemented (optional/later work): IMAP verification-code handling and
embedding-based answer-bank matching (the answer bank currently uses text similarity).
