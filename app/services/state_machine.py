from sqlalchemy.orm import Session
from ..models import Application, ApplicationEvent, ApplicationStatus as S

# Per page the worker cycles QUESTIONS_EXTRACTED -> ANSWERS_GENERATED -> FORM_FILLED,
# then back to QUESTIONS_EXTRACTED for the next page, until the ATS review page.
# "-> QUEUED" from an in-progress or paused state restarts the run (worker restart,
# or /approve after the paused browser page was closed).
ALLOWED = {
    S.DISCOVERED: {S.EVALUATED, S.FAILED},
    S.EVALUATED: {S.QUEUED, S.FAILED},
    S.QUEUED: {S.BROWSER_STARTED, S.FAILED},
    S.BROWSER_STARTED: {S.QUESTIONS_EXTRACTED, S.NEEDS_REVIEW, S.NEEDS_HUMAN, S.DRY_RUN_COMPLETE, S.QUEUED, S.FAILED},
    S.QUESTIONS_EXTRACTED: {S.ANSWERS_GENERATED, S.NEEDS_HUMAN, S.QUEUED, S.FAILED},
    S.ANSWERS_GENERATED: {S.QUESTIONS_EXTRACTED, S.FORM_FILLED, S.NEEDS_REVIEW,
                          S.DRY_RUN_COMPLETE, S.NEEDS_HUMAN, S.QUEUED, S.FAILED},
    S.NEEDS_REVIEW: {S.ANSWERS_GENERATED, S.QUEUED, S.FAILED},
    S.FORM_FILLED: {S.QUESTIONS_EXTRACTED, S.AWAITING_APPROVAL, S.SUBMITTING, S.NEEDS_HUMAN, S.QUEUED, S.FAILED},
    S.AWAITING_APPROVAL: {S.SUBMITTING, S.QUEUED, S.FAILED},
    S.SUBMITTING: {S.SUBMITTED, S.NEEDS_HUMAN, S.FAILED},
    S.NEEDS_HUMAN: {S.QUESTIONS_EXTRACTED, S.SUBMITTED, S.QUEUED, S.FAILED},
    S.SUBMITTED: set(),
    S.DRY_RUN_COMPLETE: {S.QUEUED},
    S.FAILED: {S.QUEUED},
}

PAUSED = {S.NEEDS_REVIEW, S.NEEDS_HUMAN, S.AWAITING_APPROVAL}
IN_PROGRESS = {S.BROWSER_STARTED, S.QUESTIONS_EXTRACTED, S.ANSWERS_GENERATED, S.FORM_FILLED, S.SUBMITTING}
TERMINAL = {S.SUBMITTED, S.FAILED, S.DRY_RUN_COMPLETE}


def transition(db: Session, app: Application, target: S, message=""):
    current = S(app.status)
    if target not in ALLOWED[current]:
        raise ValueError(f"Invalid transition: {current.value} -> {target.value}")
    db.add(ApplicationEvent(
        application_id=app.id,
        from_status=current.value,
        to_status=target.value,
        message=message,
    ))
    app.status = target.value
    if target == S.FAILED:
        app.error = message
    db.commit()
    db.refresh(app)
    return app
