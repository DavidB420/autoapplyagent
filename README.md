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
- Copy discovery.example.json -> discovery.json and list the companies/searches
  you care about. Runs every DISCOVERY_INTERVAL_MINUTES, or on demand with
  POST /discovery/run (optionally ?source=greenhouse&source=lever).
  GET /discovery/sources shows configuration and the last run's results.
- Public ATS APIs (on by default): Greenhouse, Lever, Ashby, SmartRecruiters,
  Workday (careers-site JSON endpoints).
- LinkedIn and Indeed (OFF by default: LINKEDIN_ENABLED / INDEED_ENABLED).
  Their ToS prohibit scraping. Guest pages only, low volume, stops on the
  first block. Used mainly to resolve the employer ATS URL behind a listing.
- Jobs are deduped on a canonical ATS ID (e.g. workday:nvidia:JR123456), so
  the same posting found via LinkedIn and via the Workday board is one row.
- Filters: title include/exclude and location substrings. Easy Apply listings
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
