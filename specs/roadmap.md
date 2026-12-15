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

## Phase 2: Job evaluation

Fix the main blocker: applications never get a score, so the worker rejects all of them.

- [ ] Job scoring: compare the job description with the profile, then save a score and the reasons for it
- [ ] Configurable minimum score, with a way to queue a low-scoring job anyway
- [ ] Skipped status, so a poor fit is no longer recorded as a failure

## Phase 3: Reliable worker

Prepare the pipeline for real forms.

- [ ] Adapter selection: choose the ATS adapter from the job's URL or `ats` field, and fail clearly if there isn't one
- [ ] Application questions: save each question and its drafted answer against the application
- [ ] Recovery after a restart: resume or fail interrupted applications, and never automatically retry one that was already submitting
- [ ] Manual retry for failed applications

## Phase 4: First ATS, up to a filled form

Support Workday from start to filled form, with submission disabled.

- [ ] Workday sign-in handover: pause when a login, CAPTCHA, or verification step needs the candidate
- [ ] Workday question extraction, including field types, choices, and required fields
- [ ] Workday form filling, including resume upload, with a screenshot of the result

## Phase 5: Candidate review

Give the candidate one place to check everything before it is sent.

- [ ] Review page: list applications with their score, status, and history
- [ ] Answer review: see the evidence, then edit and approve each answer
- [ ] Profile review: correct extracted resume facts and resolve uncertain ones
- [ ] Answer reuse: suggest previously approved answers for similar questions

## Phase 6: Submission

Submit only what the candidate approved.

- [ ] Approval step: require approval of the filled application before it can be submitted
- [ ] Workday submission, with confirmation captured and protection against duplicates
- [ ] Limits: enforce `MAX_APPLICATIONS_PER_RUN` and define what `AUTO_SUBMIT` may do, keeping it off by default

## Phase 7: Wider reach

- [ ] iCIMS adapter
- [ ] Add a job from its URL, filling in the title, company, and description automatically
- [ ] Job discovery from sources whose terms allow it

## Later

Ideas that aren't scheduled yet:

- OCR for scanned resumes
- Tailored cover letters
- Notifications when an application needs attention
- Backup and export of the candidate's data
