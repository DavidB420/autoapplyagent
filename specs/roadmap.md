# Roadmap

Phases are in build order, and each item is sized to be one feature spec and one branch. Tick an item when its branch merges. The goals behind this order are in [mission.md](mission.md), and the technical conventions are in [tech-stack.md](tech-stack.md).

## Done

- [x] API, database, application state machine, and background worker
- [x] Persistent Playwright browser that can open a job page
- [x] Resume upload with text extraction and structured LLM extraction
- [x] Supporting document storage
- [x] Answer drafting with evidence and a review flag
- [x] Local LLM support through Ollama

## Phase 1: Solid foundation

Make the project safe to change and safe to run.

- [ ] Project hygiene: add a `.gitignore` for secrets and personal data, development dependencies, Ruff, and a CI check
- [ ] API access: listen on localhost by default and require a token for access from other devices
- [ ] Database migrations with Alembic, including a baseline for existing databases
- [ ] API and worker tests using a temporary database and a fake LLM

## Phase 2: Job discovery and evaluation

Find jobs automatically, then fix the main blocker: applications never get a score, so the worker rejects all of them.

- [ ] Job discovery (in progress on `discovery-service`): find jobs on a schedule from configured sources, filter them by title and location, and save each posting once. LinkedIn and Indeed stay off by default because their terms prohibit scraping
- [ ] Job scoring: compare the job description with the profile, then save a score and the reasons for it
- [ ] Configurable minimum score, with a way to queue a low-scoring job anyway
- [ ] Skipped status, so a poor fit is no longer recorded as a failure

## Phase 3: Reliable worker

Prepare the pipeline for real forms.

- [ ] Adapter selection: choose the ATS adapter from the job's URL or `ats` field, and fail clearly if there isn't one
- [ ] Application questions: save each question and its drafted answer against the application
- [ ] Needs-input status: set an application aside with a recorded reason when it needs the candidate, continue with other jobs, and resume it through the API once they respond
- [ ] Recovery after a restart: resume or fail interrupted applications, and never automatically retry one that was already submitting
- [ ] Manual retry for failed applications

## Phase 4: First ATS, up to a filled form

Support Workday from start to filled form. Submission comes in Phase 5.

- [ ] Workday sign-in handover: move the application to needs-input when a login, CAPTCHA, or verification step needs the candidate
- [ ] Workday question extraction, including field types, choices, and required fields
- [ ] Workday form filling, including resume upload, with a screenshot of the result

## Phase 5: Autonomous submission

Submit applications without approval, within limits the candidate sets.

- [ ] Submission check: submit only if every required question has an answer supported by the profile or given by the candidate, without relying only on the LLM's own `needs_review` flag; otherwise move to needs-input
- [ ] Limits and stop control: enforce `MAX_APPLICATIONS_PER_RUN`, define what counts as a run, and let the candidate pause all submissions
- [ ] Workday submission, with confirmation captured, a record of exactly what was sent, and protection against duplicates
- [ ] Autonomous mode: turn `AUTO_SUBMIT` on by default once the items above are done; turning it off stops at the filled form
- [ ] Hands-off pipeline: turn `DISCOVERY_AUTO_QUEUE` on by default, and queue only discovered jobs that have a working ATS adapter

## Phase 6: Candidate oversight

Let the candidate see what the agent did and unblock it. None of this is required before an application is submitted.

- [ ] Activity page: list applications with their score, status, history, and submitted answers
- [ ] Needs-input queue: see why an application is waiting, then answer the question or finish the browser step
- [ ] Profile review: correct extracted resume facts and resolve uncertain ones
- [ ] Answer reuse: use answers the candidate already gave for matching questions, so the same question doesn't block twice

## Phase 7: Wider reach

- [ ] iCIMS adapter
- [ ] Add a job from its URL, filling in the title, company, and description automatically

## Later

Ideas that aren't scheduled yet:

- OCR for scanned resumes
- Tailored cover letters
- Notifications when an application needs attention
- Backup and export of the candidate's data
