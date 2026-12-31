"""Background apply worker.

One application at a time in one persistent browser. For each ATS page:
extract fields -> resolve answers -> fill -> screenshot -> advance, until the
ATS's review page. Then it pauses at AWAITING_APPROVAL (review mode) or submits
(auto mode, only with AUTO_SUBMIT=true and every required answer high-confidence).

Paused applications (NEEDS_REVIEW / NEEDS_HUMAN / AWAITING_APPROVAL) keep their
browser page open until /approve or PAUSED_SESSION_TIMEOUT_MINUTES. While one is
paused, no other application starts. If the page was closed (timeout or restart),
/approve re-runs the application from the start, reusing the saved answers.
"""
import asyncio
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..ats.base import ATSAdapter, FieldType, FormField, NeedsHuman, ResolvedAnswer, StepResult
from ..ats.playwright_worker import BrowserWorker
from ..ats.registry import ADAPTERS, detect_apply_ats, make_adapter
from ..candidate.service import (
    document_path,
    get_or_create_profile,
    select_document_for_job,
)
from ..config import settings
from ..db import SessionLocal
from ..models import (Application, ApplicationEvent, ApplicationField, ApplicationMode,
                      ApplicationStatus as S, CandidateDocument, Job)
from .answer_bank import AnswerBank
from .answers import AnswerResolver, encode_answer, field_signature
from .credentials import DbCredentialStore
from .cover_letters import ensure_generated_cover_letter
from .llm import LLMClient
from .state_machine import ALLOWED, IN_PROGRESS, PAUSED, TERMINAL, transition

logger = logging.getLogger(__name__)
MAX_PAGES = 25


class Cancelled(Exception):
    pass


@dataclass
class ActiveSession:
    application_id: int
    adapter: ATSAdapter
    page: Page
    authenticated: bool = False
    step: StepResult = StepResult.NEXT_PAGE
    fields: list[FormField] = field(default_factory=list)
    pages_seen: int = 0
    paused_at: float | None = None
    new_answers: bool = False  # any answer differs from what was saved before this run


def application_dir(application_id: int) -> Path:
    return settings.data_dir / "applications" / str(application_id)


def resolve_documents(db: Session, app: Application) -> dict[str, Path | None]:
    try:
        ids = json.loads(app.documents_json or "{}")
    except json.JSONDecodeError:
        ids = {}
    out: dict[str, Path | None] = {}
    for key in ("resume", "cover_letter", "transcript"):
        try:
            doc = select_document_for_job(
                db, key, app.job, ids.get(f"{key}_id")
            )
        except ValueError:
            doc = None
        out[key] = document_path(doc)
    return out


def resolve_document_texts(db: Session, app: Application) -> dict[str, str]:
    try:
        ids = json.loads(app.documents_json or "{}")
    except json.JSONDecodeError:
        ids = {}
    result = {}
    for key in ("resume", "cover_letter", "transcript"):
        try:
            document = select_document_for_job(
                db, key, app.job, ids.get(f"{key}_id")
            )
        except ValueError:
            document = None
        if document and document.document_text():
            result[key] = document.document_text()
    return result


class ApplicationWorker:
    def __init__(self):
        self.running = False
        self.browser = BrowserWorker()
        self.llm = LLMClient()
        self.session: ActiveSession | None = None
        self.next_start_at = 0.0

    async def start(self):
        try:
            await self.browser.start()
        except Exception:
            logger.exception("Browser failed to start (is Chromium installed?); worker not running")
            return
        self._recover_interrupted()
        self.running = True
        while self.running:
            try:
                processed = await self.process_one()
                if not processed:
                    await asyncio.sleep(settings.worker_poll_seconds)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Worker loop error")
                await asyncio.sleep(settings.worker_poll_seconds)
        await self._close()
        await self.browser.stop()

    async def stop(self):
        self.running = False

    def _recover_interrupted(self):
        """Runs cut off by a restart: restart them, except a submit whose outcome is unknown."""
        db = SessionLocal()
        try:
            stuck = db.scalars(select(Application).where(Application.status.in_([s.value for s in IN_PROGRESS])))
            for app in list(stuck):
                if app.status == S.SUBMITTING.value:
                    app.submit_approved = False
                    transition(db, app, S.NEEDS_HUMAN,
                               "Interrupted while submitting; check the ATS before approving a retry")
                else:
                    transition(db, app, S.QUEUED, "Worker restarted mid-run; starting over with saved answers")
        finally:
            db.close()

    async def process_one(self) -> bool:
        db = SessionLocal()
        try:
            if self.session:
                return await self._tick_session(db)
            return await self._start_next(db)
        finally:
            db.close()

    # ---- session lifecycle ---------------------------------------------------
    async def _tick_session(self, db: Session) -> bool:
        s = self.session
        app = db.get(Application, s.application_id)
        if app is None or S(app.status) in TERMINAL:
            await self._close()  # cancelled, or finished
            return True
        status = S(app.status)
        if status not in PAUSED:
            await self._close()
            return True
        if app.resume_requested:
            app.resume_requested = False
            app.error = None
            db.commit()
            s.paused_at = None
            await self._guarded(db, app, self._resume(db, app, status))
            return True
        if s.paused_at and time.monotonic() - s.paused_at > settings.paused_session_timeout_minutes * 60:
            app.error = (f"{app.error or status.value}. Browser page closed after "
                         f"{settings.paused_session_timeout_minutes:g} min; /approve restarts the run.")
            db.commit()
            await self._close()
            return True
        return False

    async def _resume(self, db: Session, app: Application, status: S):
        s = self.session
        if status == S.NEEDS_REVIEW:
            self._step(db, app, S.ANSWERS_GENERATED, "Answers approved")
            if not s.fields:
                if not s.authenticated:
                    await self._authenticate(db, app)
                await self._run(db, app)
            else:
                await self._run(db, app, fields=s.fields)
        elif status == S.AWAITING_APPROVAL:
            self._step(db, app, S.SUBMITTING, "Submission approved")
            await self._submit(db, app)
        elif status == S.NEEDS_HUMAN:
            if not s.authenticated:
                await self._authenticate(db, app)
            await self._run(db, app)

    async def _start_next(self, db: Session) -> bool:
        # A paused application owns the persistent browser and therefore blocks
        # every other application, even after its page timed out and was closed.
        blocked = db.scalar(select(Application).where(
            Application.status.in_([p.value for p in PAUSED]),
            Application.resume_requested.is_(False)
        ))
        if blocked:
            return False

        # Approved while its browser page was gone: restart the run with saved answers.
        app = db.scalar(select(Application).where(
            Application.status.in_([p.value for p in PAUSED]), Application.resume_requested.is_(True)
        ).order_by(Application.id))
        if app:
            app.resume_requested = False
            if app.status == S.AWAITING_APPROVAL.value:
                app.submit_approved = True
            transition(db, app, S.QUEUED, "Approved; browser page was closed, restarting with saved answers")
            return True

        # Never apply outside the user's area.
        in_area = or_(Job.location_match.is_(None), Job.location_match != "elsewhere")

        app = db.scalar(select(Application).join(Job).where(
            Application.status.in_([S.DISCOVERED.value, S.EVALUATED.value]), in_area
        ).order_by(Application.id))
        if app:
            if app.status == S.DISCOVERED.value:
                transition(db, app, S.EVALUATED, f"score={app.score}")
            if (app.score or 0) < 30:
                transition(db, app, S.FAILED, "Below minimum score")
            else:
                transition(db, app, S.QUEUED)
            return True

        # Jobs in the user's area first (location_rank 0 = local).
        app = db.scalar(select(Application).join(Job).where(
            Application.status == S.QUEUED.value, in_area
        ).order_by(func.coalesce(Job.location_rank, 5), Application.id))
        if not app or time.monotonic() < self.next_start_at:
            return False
        if self._started_today(db) >= settings.max_applications_per_day:
            return False

        ats = app.job.ats or detect_apply_ats(app.job.url)
        if ats not in ADAPTERS:
            transition(db, app, S.FAILED, f"No apply adapter for ATS {ats!r}")
            return True
        documents = resolve_documents(db, app)
        page = await self.browser.new_page()
        # Dry-run mode must not trigger an ATS resume-autofill upload.
        adapter = make_adapter(
            ats, page, app.job.url,
            has_resume=(app.mode != ApplicationMode.DRY_RUN.value and documents["resume"] is not None),
        )
        self.session = ActiveSession(app.id, adapter, page)
        self.next_start_at = time.monotonic() + random.uniform(
            settings.apply_delay_min_seconds, settings.apply_delay_max_seconds)
        transition(db, app, S.BROWSER_STARTED, f"{adapter.name} tenant={adapter.tenant()} mode={app.mode}")
        await self._guarded(db, app, self._open_and_run(db, app))
        return True

    def _started_today(self, db: Session) -> int:
        midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
        return db.scalar(select(func.count(func.distinct(ApplicationEvent.application_id))).where(
            ApplicationEvent.to_status == S.BROWSER_STARTED.value, ApplicationEvent.created_at >= midnight)) or 0

    async def _open_and_run(self, db: Session, app: Application):
        generated = await ensure_generated_cover_letter(db, app, self.llm)
        if generated and generated.needs_review and app.mode != ApplicationMode.DRY_RUN.value:
            await self._pause(
                db,
                app,
                S.NEEDS_REVIEW,
                "Review the generated cover letter in GET /applications/{id}/fields",
            )
            return
        await self.session.adapter.open(app.job.url)
        await self._authenticate(db, app)
        await self._run(db, app)

    async def _authenticate(self, db: Session, app: Application):
        adapter = self.session.adapter
        email = get_or_create_profile(db).email
        await adapter.ensure_authenticated(DbCredentialStore(db, adapter.name, adapter.tenant(), email))
        self.session.authenticated = True

    async def _guarded(self, db: Session, app: Application, work):
        try:
            await work
        except Cancelled:
            await self._close()
        except NeedsHuman as exc:
            await self._pause(db, app, S.NEEDS_HUMAN, str(exc))
        except PlaywrightTimeoutError as exc:
            await self._pause(db, app, S.NEEDS_HUMAN, f"Timed out on an unexpected page: {exc}".splitlines()[0])
        except Exception as exc:
            logger.exception("Application %s failed", app.id)
            await self._snapshot(app.id, "error")
            db.rollback()
            db.refresh(app)
            if S.FAILED in ALLOWED[S(app.status)]:
                transition(db, app, S.FAILED, f"{type(exc).__name__}: {exc}")
            await self._close()

    # ---- the page loop ----------------------------------------------------------
    async def _run(self, db: Session, app: Application, fields: list[FormField] | None = None):
        s = self.session
        adapter = s.adapter
        while True:
            if fields is None:
                step = await adapter.current_step()
                if step == StepResult.SUBMITTED and app.mode == ApplicationMode.DRY_RUN.value:
                    await self._dry_run_complete(db, app, "ATS already shows a submitted/confirmation boundary")
                    return
                if step == StepResult.SUBMITTED:
                    self._step(db, app, S.SUBMITTED, "ATS shows the application as submitted")
                    await self._close()
                    return
                if step == StepResult.NEEDS_HUMAN:
                    raise NeedsHuman(await adapter.detect_blocker() or "Unrecognised page")
                s.pages_seen += 1
                if s.pages_seen > MAX_PAGES:
                    raise NeedsHuman(f"More than {MAX_PAGES} pages; stopping to avoid a loop")
                s.step = step
                added = {}
                if app.mode != ApplicationMode.DRY_RUN.value and hasattr(adapter, "add_entries"):
                    # Workday "My Experience": one entry per profile job / school.
                    added = await adapter.add_entries(self._resolver(db, app).entry_counts())
                fields = await adapter.extract_fields()
                s.fields = fields
                section = fields[0].section if fields else await adapter.section()
                note = "".join(f"; added {n} {kind} entr{'y' if n == 1 else 'ies'}" for kind, n in added.items() if n)
                self._step(db, app, S.QUESTIONS_EXTRACTED,
                           f"Page {s.pages_seen} '{section}': {len(fields)} fields{note}")

            results = await self._resolve(db, app, fields)
            if app.status != S.ANSWERS_GENERATED.value:
                counts = {}
                for _, _, r in results:
                    counts[r.source] = counts.get(r.source, 0) + 1
                self._step(db, app, S.ANSWERS_GENERATED, json.dumps(counts))

            if app.mode == ApplicationMode.DRY_RUN.value:
                await self._snapshot(app.id, f"dry-run-page{s.pages_seen}-{section or 'page'}")
                if s.step == StepResult.REVIEW_PAGE:
                    await self._dry_run_complete(
                        db, app, "Reached the ATS review page; all fields proposed and nothing mutated")
                    return
                # Advance is the one application-form action allowed in dry runs.
                # Adapters may click Continue, but worker code never fills, uploads,
                # adds repeating entries, or submits.
                try:
                    next_step = await adapter.advance()
                except NeedsHuman as exc:
                    await self._dry_run_complete(
                        db,
                        app,
                        "Dry run stopped safely because the ATS requires form mutation "
                        f"before continuing: {exc}",
                    )
                    return
                if next_step == StepResult.SUBMITTED:
                    await self._dry_run_complete(db, app, "Reached the ATS submitted/confirmation boundary")
                    return
                fields = None
                continue

            pending = [rec.label for _, rec, _ in results if rec.needs_review]
            if pending:
                await self._pause(db, app, S.NEEDS_REVIEW, f"{len(pending)} field(s) need review: " + "; ".join(pending[:10]))
                return

            failed = await self._fill(db, results)
            if failed:
                await self._pause(db, app, S.NEEDS_REVIEW, "Could not fill: " + "; ".join(failed[:10]))
                return
            await self._snapshot(app.id, f"page{s.pages_seen}-filled")
            self._step(db, app, S.FORM_FILLED, f"Filled {sum(1 for *_, r in results if r.value is not None)} field(s)")

            if s.step == StepResult.REVIEW_PAGE:
                if self._may_submit(db, app):
                    self._step(db, app, S.SUBMITTING, "Auto-submit" if not app.submit_approved else "Previously approved")
                    await self._submit(db, app)
                else:
                    if app.submit_approved:
                        app.submit_approved = False  # answers changed since the approval
                    await self._pause(db, app, S.AWAITING_APPROVAL, "On the ATS review page; POST /approve to submit")
                return

            await adapter.advance()
            fields = None

    async def _dry_run_complete(self, db: Session, app: Application, message: str):
        await self._snapshot(app.id, "dry-run-complete")
        self._step(db, app, S.DRY_RUN_COMPLETE, message)
        await self._close()

    async def _resolve(self, db: Session, app: Application, fields: list[FormField]):
        s = self.session
        resolver = self._resolver(db, app)
        bank = resolver.bank
        results = []
        seen: dict[str, int] = {}
        for f in fields:
            sig = field_signature(f)
            seen[sig] = seen.get(sig, 0) + 1
            if seen[sig] > 1:
                sig = f"{sig}#{seen[sig]}"
            rec = db.scalar(select(ApplicationField).where(
                ApplicationField.application_id == app.id, ApplicationField.signature == sig))
            if rec and rec.answer_source == "llm" and rec.answer and not rec.needs_review and not rec.human_override:
                # Keep earlier LLM answers stable across re-runs, so an approval stays valid.
                r = ResolvedAnswer(rec.answer, "llm", rec.confidence or "medium", evidence=rec.evidence)
            else:
                r = await resolver.resolve(f, rec)
            answer = encode_answer(r.value)
            if r.source == "bank" and (rec is None or rec.answer_source != "bank"):
                bank.mark_reused(r.extra["bank_entry_id"])
            if rec is None:
                rec = ApplicationField(application_id=app.id, signature=sig)
                db.add(rec)
                s.new_answers = True
            elif rec.answer != answer:
                s.new_answers = True
            rec.page_index = s.pages_seen
            rec.section = f.section
            rec.field_key = f.id
            rec.label = f.label
            rec.field_type = f.type.value
            rec.required = f.required
            rec.options_json = json.dumps(f.options) if f.options is not None else None
            rec.group_key = f.group
            rec.current_value = f.current_value
            rec.answer = answer
            rec.answer_source = r.source
            rec.confidence = r.confidence
            rec.needs_review = r.needs_review and not rec.human_override
            rec.evidence = r.evidence
            results.append((f, rec, r))
        db.commit()
        return results

    def _resolver(self, db: Session, app: Application) -> AnswerResolver:
        return AnswerResolver(get_or_create_profile(db), app.job, resolve_documents(db, app), self.llm,
                              bank=AnswerBank(db), tenant=self.session.adapter.tenant(),
                              document_texts=resolve_document_texts(db, app))

    async def _fill(self, db: Session, results) -> list[str]:
        failed = []
        for f, rec, r in results:
            value = rec.answer
            if value is None or (f.current_value is not None and value == f.current_value):
                continue
            if f.type == FieldType.REPEATING_GROUP:
                continue
            try:
                await self.session.adapter.fill(f, value)
            except (ValueError, PlaywrightTimeoutError) as exc:
                rec.needs_review = True
                rec.evidence = f"Could not fill: {str(exc).splitlines()[0]}"
                failed.append(rec.label)
        db.commit()
        return failed

    def _may_submit(self, db: Session, app: Application) -> bool:
        if app.submit_approved and not self.session.new_answers:
            return True
        if app.mode != ApplicationMode.AUTO.value or not settings.auto_submit:
            return False
        required = db.scalars(select(ApplicationField).where(
            ApplicationField.application_id == app.id, ApplicationField.required.is_(True)))
        return all(f.human_override or (f.confidence == "high" and not f.needs_review) for f in required)

    async def _submit(self, db: Session, app: Application):
        result = await self.session.adapter.submit()
        await self._snapshot(app.id, "submitted")
        app.external_application_id = result.external_application_id
        app.submit_approved = False
        db.commit()
        self._step(db, app, S.SUBMITTED, result.message or "Submitted")
        await self._close()
        try:
            AnswerBank(db).record_application(app)
        except Exception:
            db.rollback()
            logger.exception("Could not save application %s answers to the answer bank", app.id)

    # ---- helpers ----------------------------------------------------------------
    def _step(self, db: Session, app: Application, target: S, message: str = ""):
        db.refresh(app)
        if app.status == S.FAILED.value:
            raise Cancelled()
        transition(db, app, target, message)

    async def _pause(self, db: Session, app: Application, target: S, message: str):
        await self._snapshot(app.id, target.value.lower())
        db.refresh(app)
        if app.status == S.FAILED.value:
            await self._close()
            return
        if target == S.NEEDS_HUMAN and app.status == S.SUBMITTING.value:
            app.submit_approved = False
        if app.status == target.value:
            db.add(ApplicationEvent(application_id=app.id, from_status=app.status, to_status=target.value, message=message))
        else:
            transition(db, app, target, message)
        app.error = message
        db.commit()
        if self.session:
            self.session.paused_at = time.monotonic()

    async def _snapshot(self, application_id: int, label: str):
        """Screenshot + HTML of every frame, for the audit trail and for building test fixtures."""
        if not self.session:
            return
        page = self.session.page
        try:
            folder = application_dir(application_id)
            folder.mkdir(parents=True, exist_ok=True)
            seq = len(list(folder.glob("*.png"))) + 1
            stem = f"{seq:03d}-{re.sub(r'[^a-z0-9-]+', '-', label.lower()).strip('-')}"
            await page.screenshot(path=str(folder / f"{stem}.png"), full_page=True)
            parts = []
            for frame in page.frames:
                parts.append(f"<!-- frame: {frame.url} -->\n{await frame.content()}")
            (folder / f"{stem}.html").write_text("\n".join(parts), encoding="utf-8")
        except Exception:
            logger.warning("Snapshot failed for application %s", application_id, exc_info=True)

    async def _close(self):
        if self.session:
            try:
                await self.session.page.close()
            except Exception:
                pass
            self.session = None