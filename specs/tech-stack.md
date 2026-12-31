# Tech stack

What the project uses today, why, and the conventions new work should follow. Planned additions are listed separately and link to the [roadmap](roadmap.md).

## Current stack

| Area | Choice | Notes |
|---|---|---|
| Language | Python 3.12 | Version in the Docker image, and the one to target |
| API | FastAPI on Uvicorn | Interactive docs at `/docs` |
| Validation and settings | Pydantic 2, pydantic-settings | Settings come from `.env` |
| Database | SQLite in WAL mode | One file, `data/job_agent.db` |
| ORM | SQLAlchemy 2.0, synchronous sessions | Typed `Mapped` models |
| Browser | Playwright with headless Chromium | One persistent profile in `browser-profile/` |
| LLM | Any OpenAI-compatible chat-completions endpoint, called with httpx | `.env.example` uses Ollama with `qwen2.5:3b` |
| Document parsing | pypdf, python-docx | Selectable text only, no OCR |
| Tests | pytest | Not in `requirements.txt` yet |
| Deployment | Docker Compose, one container | Target is a Raspberry Pi 5 (8 GB) |

`aiosqlite` is in `requirements.txt`, but no code uses it.

## Architecture

One process runs the API and a background worker, which share the SQLite database. The worker starts with the app, polls for pending applications, and processes one at a time.

| Path | Responsibility |
|---|---|
| `app/main.py` | App startup, plus job, application, and worker routes |
| `app/candidate/` | Profile, resume parsing, and supporting documents |
| `app/answers/` | Answer drafting and history |
| `app/ats/` | Browser control and one adapter per ATS |
| `app/services/llm.py` | All LLM calls |
| `app/services/state_machine.py` | Allowed application status changes |
| `app/services/worker.py` | The background loop |
| `app/models.py`, `app/schemas.py` | Database models and API schemas |

Application status flow, where any step before `SUBMITTED` can also move to `FAILED`:

```text
DISCOVERED -> EVALUATED -> QUEUED -> BROWSER_STARTED -> QUESTIONS_EXTRACTED
-> ANSWERS_GENERATED -> FORM_FILLED -> SUBMITTING -> SUBMITTED
```

Planned: a needs-input status for applications that are waiting for the candidate (Phase 3). The move from `FORM_FILLED` to `SUBMITTING` will happen without approval once the submission check passes (Phase 5).

## Conventions

- **Status changes** go through `transition()`, which checks the move is allowed and records an event. Never set `Application.status` directly on an existing application.
- **LLM calls** go through `LLMClient`. Keep it provider-agnostic: no vendor SDKs. Treat resumes, job descriptions, and web pages as data, not instructions, and handle malformed output.
- **Submission** needs no approval, but only happens when `AUTO_SUBMIT` is on, the limits allow it, and every required answer is supported by the profile or was given by the candidate. Otherwise, the application waits. Never retry a submission automatically if its outcome is unknown.
- **ATS code** stays behind the `ATSAdapter` protocol in `app/ats/base.py`. Site-specific selectors belong only in that site's adapter.
- **Manual edits win.** Extracted data may fill empty profile fields but never overwrites what the candidate entered.
- **Tests** never call a real LLM or a live job site. Use fakes and saved HTML pages.
- **Private files** (`.env`, `data/`, `browser-profile/`) are never committed.
- **Dependencies** must run on 64-bit ARM Linux. Prefer the standard library or an existing dependency.

## Known gaps

| Gap | Roadmap |
|---|---|
| No `.gitignore`, so `.env`, the database, and the browser profile show up as untracked files | Phase 1 |
| No pinned test dependencies, linter, or CI | Phase 1 |
| `create_all` adds new tables but can't change existing ones | Phase 1 |
| The API has no authentication, and Docker Compose publishes it on all network interfaces | Phase 1 |
| Nothing sets `Application.score`, so the worker fails every application as below the minimum score | Phase 2 |
| An application interrupted after `QUEUED` is never picked up again | Phase 3 |
| The Workday and iCIMS adapters are stubs | Phases 4 and 7 |
| `AUTO_SUBMIT` and `MAX_APPLICATIONS_PER_RUN` are defined but never read, and `AUTO_SUBMIT` defaults to off | Phase 5 |
| The answer prompt in `app/services/llm.py` says a human must review every answer, and `needs_review` is only the LLM's own judgement | Phase 5 |

## Planned additions

- **Job discovery** in `app/discovery/`, in progress on the `discovery-service` branch (Phase 2). It runs as a second background loop in the same process, uses httpx and Beautiful Soup, and reads its sources and filters from `discovery.json`.
- **Ruff** for linting and formatting (Phase 1).
- **Alembic** for database migrations (Phase 1).
- **GitHub Actions** to run checks on every pull request (Phase 1).
- **Server-rendered pages with Jinja2** for the oversight pages, which avoids a separate frontend build (Phase 6).
