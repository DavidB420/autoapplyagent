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

This starter deliberately does not include site-specific ATS selectors or CAPTCHA
bypassing. Those belong in dedicated adapters and must respect each site's rules.

Job discovery (app/discovery/):
- Copy discovery.example.json -> discovery.json. Define keyword `searches`
  once; every enabled job board runs them. Runs every
  DISCOVERY_INTERVAL_MINUTES, or on demand with POST /discovery/run
  (optionally ?source=remotive&source=adzuna). GET /discovery/sources shows
  configuration and the last run's results.
- Job boards with official APIs: Remotive and RemoteOK (remote jobs, no key),
  Adzuna (broad general board, free key: ADZUNA_APP_ID / ADZUNA_APP_KEY).
- LinkedIn and Indeed: scraped from public pages. Their ToS prohibit this, so
  they also require LINKEDIN_ENABLED / INDEED_ENABLED=true in .env (default
  false). Guest pages only, low volume, stop on the first block. Detail pages
  are used to find the employer's own application URL.
- Job-alert emails: set up saved-search alerts on LinkedIn, Indeed and/or
  JobLeads; the `email_alerts` source reads them from your inbox over IMAP
  (read-only, nothing marked as read) and extracts each job. Needs
  EMAIL_IMAP_USER / EMAIL_IMAP_PASSWORD (Gmail: an app password). Dry run
  against your real inbox: `python -m app.discovery.email_alerts`.
  If LINKEDIN_ENABLED=true, LinkedIn jobs from emails are also enriched with
  the description and employer apply URL.
- JobLeads' site itself is not scraped: it sits behind a Cloudflare bot
  challenge and its robots.txt disallows its API and outbound-apply paths.
- Company job boards (`company_boards`, keyless): polls employers' own
  Greenhouse, Lever, Ashby, Workday and SmartRecruiters boards from a company
  registry that grows by itself:
  * seed list of large North American / European companies and multinationals
    (app/discovery/companies.seed.json),
  * HN "Who's Hiring" (`hn_whos_hiring`): job-board links in posts, plus the
    company sites they link to (checked for an embedded board); past months
    are backfilled once,
  * every job link any other source sees (e.g. a LinkedIn alert that points
    at a Workday posting adds that company's whole board),
  * manual adds: POST /companies {"url": "<careers page or board URL>"}.
  New boards are verified against their API first. Boards with no matching
  jobs are checked less often (up to weekly); failing boards are retired.
  GET /companies and /companies/stats show the registry.
  Companies on ATSes we can't poll yet (SuccessFactors, Oracle, iCIMS, Taleo,
  Avature, Eightfold) are recorded as "unsupported" for future adapters.
  Workday is behind Cloudflare, which rate-limits/challenges busy clients: it
  is polled slowly (6 s apart, at most `max_workday_boards_per_run`, default
  20) and on the first 429 all Workday sites pause for 6 h (doubling, up to
  48 h). Being rate limited never retires a board.
- Check one company now (top targets): POST /companies/check
  {"url": "https://adobe.wd5.myworkdayjobs.com/external_experienced"}.
  Uses the public API; for Workday, if the API is paused it opens the public
  careers page in the app's browser (one page per search, human pace) and
  reads the jobs it loads. No anti-detection: if the page shows a bot
  challenge the check stops and returns "challenged". `"mode": "api"` or
  `"browser"` forces one path. Matching jobs go through the normal filters.
- Workday job alerts: on a company's Workday careers site, use "Create Job
  Alert" (needs an account on that site) with the Gmail address the agent
  reads. The `email_alerts` source picks up those emails (sender
  myworkday.com) and any Greenhouse/Lever/Ashby/Workday job link in alert
  emails; they dedupe with the same jobs found by `company_boards`.
- Rebuilding the seed list (maintainers): `python -m app.discovery.seed_builder
  --contact <project URL or email>` pulls large companies from Wikidata (CC0),
  detects each one's job board from its careers page, verifies it and merges
  it into the seed file. `--from-file list.json` uses your own company list.
  Share what your instance discovered: `python -m app.discovery.companies export`.
- Jobs are deduped on a canonical ATS ID when the posting links to a known ATS
  (e.g. workday:nvidia:JR123456), so one posting found on two boards is one row.
- Location focus: set `"home"` in discovery.json, e.g.
  `{"location": "Toronto, ON, Canada", "radius_km": 50, "remote": "country"}`.
  Every job's location is classified as local (within radius_km), remote
  (open to your country/continent or worldwide), remote_unspecified,
  regional, unknown, or elsewhere. "elsewhere" is dropped; `remote` can be
  "country" (default), "anywhere", or "none"; `keep_unknown` keeps jobs with
  no readable location. Local jobs are listed first in GET /jobs and are
  applied to first. Keyword searches without a location default to your
  city and radius. Leave "location" empty to turn this off.
  City data: GeoNames (https://www.geonames.org, CC BY 4.0), downloaded once
  (~4 MB) into data/geonames/ on first use.
  Locations GeoNames can't read (nicknames, abbreviations, "NAMER and LatAm")
  are sent to the LLM from .env (LLM_BASE_URL = an OpenAI-compatible
  /v1/chat/completions URL, e.g. a local Ollama at
  http://host.docker.internal:11434/v1/chat/completions, plus LLM_MODEL).
  It only normalizes the text into city/region/country; distances still come
  from GeoNames. Answers are cached per location string. Without an LLM those
  jobs stay "unknown" (kept if keep_unknown). Saved jobs are re-checked when
  the home settings change; jobs outside your area are hidden from GET /jobs
  (?location_match=elsewhere shows them) and never applied to.
- Filters: title include/exclude and location substrings (used only when no "home" is set). Easy Apply listings
  are skipped unless include_easy_apply is true.
- DISCOVERY_AUTO_QUEUE=true creates an Application for every new job so the
  worker picks it up (leave off until ATS adapters exist).

Run:
    python -m venv .venv
    # Windows PowerShell: .venv\Scripts\Activate.ps1
    # Linux/macOS: source .venv/bin/activate
    pip install -r requirements.txt
    playwright install chromium
    cp .env.example .env
    uvicorn app.main:app --host 0.0.0.0 --port 8000

Tests:
    pip install pytest pytest-asyncio
    pytest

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
- `PUT /candidate/profile` — update contact details and structured profile facts.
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
The answer endpoint does not submit applications. The existing Workday/iCIMS classes
remain adapter stubs; ATS-specific question extraction, field mapping, and submission
still need to be implemented and tested separately.

The existing `candidate_profile` table is reused. The new `generated_answers` table is
created on startup; this is additive and does not require dropping or replacing the
existing database. For production use, add Alembic migrations before further schema
changes.


## Structured resume extraction and supporting documents (v0.3)

- `POST /candidate/resume` — extracts selectable text from PDF/DOCX/TXT, saves it in the candidate profile, and asks the configured LLM to produce structured JSON for contact details, summary, skills, education, experience, projects, certifications, and uncertain fields. The extraction is stored under `structured_profile.resume_extraction`; existing manually entered profile data is preserved. If the LLM is not configured or fails, the raw resume text is still saved and the response reports the extraction status.
- `POST /candidate/documents` — saves an original copy of a supporting document under `data/documents/` and stores its metadata in SQLite. Use multipart fields `file` and `document_type`. Supported document types: `cover_letter`, `transcript`, `certificate`, `portfolio`, `other`. PDF/DOCX/TXT/MD text is also extracted when possible, but the original file is retained regardless.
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
