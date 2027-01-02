import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from fastapi import FastAPI, Depends, HTTPException, Query
from sqlalchemy import or_, func, select
from sqlalchemy.orm import Session
from .db import SessionLocal, init_db
from pydantic import BaseModel, Field
from .discovery.check import check_company
from .models import Job, Application, ApplicationStatus, ApplicationEvent, Company
from .discovery import companies as company_registry
from .schemas import JobCreate, JobResponse, ApplicationResponse
from .services.worker import ApplicationWorker
from .config import settings
from .discovery import DiscoveryService
from .discovery.service import SOURCE_REGISTRY, load_config
from .candidate.routes import router as candidate_router
from .answers.routes import router as answers_router
from .api.applications import router as applications_router
from .api.answer_bank import router as answer_bank_router

worker = ApplicationWorker()
discovery = DiscoveryService()

def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    task = asyncio.create_task(worker.start())
    discovery_task = (
        asyncio.create_task(discovery.loop()) if settings.discovery_enabled else None
    )
    yield
    await worker.stop()
    discovery.stop()
    for t in (task, discovery_task):
        if t is None:
            continue
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass

app = FastAPI(title="ApplyPilot", version="0.2.0", lifespan=lifespan)
app.include_router(candidate_router)
app.include_router(answers_router)
app.include_router(applications_router)
app.include_router(answer_bank_router)

@app.get("/health")
def health():
    return {"status": "ok", "worker_running": worker.running}

@app.post("/jobs", response_model=JobResponse)
def create_job(payload: JobCreate, db: Session = Depends(db_session)):
    existing = db.scalar(select(Job).where(Job.external_id == payload.external_id))
    if existing:
        return existing
    job = Job(**payload.model_dump(mode="json"))
    db.add(job)
    db.commit()
    db.refresh(job)
    return job

@app.post("/jobs/{job_id}/queue", response_model=ApplicationResponse)
def queue_job(job_id: int, db: Session = Depends(db_session)):
    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    existing = db.scalar(select(Application).where(Application.job_id == job_id))
    if existing:
        return existing
    application = Application(job_id=job_id, status=ApplicationStatus.DISCOVERED.value)
    db.add(application)
    db.commit()
    db.refresh(application)
    return application

@app.get("/applications", response_model=list[ApplicationResponse])
def list_applications(db: Session = Depends(db_session)):
    return list(db.scalars(select(Application).order_by(Application.id.desc())))

@app.get("/applications/{application_id}", response_model=ApplicationResponse)
def get_application(application_id: int, db: Session = Depends(db_session)):
    application = db.get(Application, application_id)
    if not application:
        raise HTTPException(404, "Application not found")
    return application

@app.get("/applications/{application_id}/events")
def application_events(application_id: int, db: Session = Depends(db_session)):
    if not db.get(Application, application_id):
        raise HTTPException(404, "Application not found")
    events = db.scalars(
        select(ApplicationEvent)
        .where(ApplicationEvent.application_id == application_id)
        .order_by(ApplicationEvent.id)
    )
    return [
        {"id": e.id, "from": e.from_status, "to": e.to_status,
         "message": e.message, "created_at": e.created_at}
        for e in events
    ]

@app.get("/jobs", response_model=list[JobResponse])
def list_jobs(
    source: str | None = None,
    location_match: str | None = None,
    sort: str = Query("local", pattern="^(local|newest)$"),
    limit: int = Query(100, le=1000),
    db: Session = Depends(db_session),
):
    order = [Job.id.desc()] if sort == "newest" else \
        [func.coalesce(Job.location_rank, 5), Job.distance_km.is_(None), Job.distance_km, Job.id.desc()]
    stmt = select(Job).order_by(*order).limit(limit)
    if location_match:
        stmt = stmt.where(Job.location_match == location_match)
    else:  # outside your area: hidden unless asked for (?location_match=elsewhere)
        stmt = stmt.where(or_(Job.location_match.is_(None), Job.location_match != "elsewhere"))
    if source:
        stmt = stmt.where(Job.source == source)
    return list(db.scalars(stmt))

@app.get("/discovery/sources")
def discovery_sources():
    config = load_config()
    configured = (config.get("sources") or {})
    # Env-level switches. LinkedIn/Indeed: ToS gate. Adzuna/email: need credentials.
    allowed = {
        "linkedin": settings.linkedin_enabled,
        "indeed": settings.indeed_enabled,
        "adzuna": bool(settings.adzuna_app_id and settings.adzuna_app_key),
        "email_alerts": bool(settings.email_imap_user and settings.email_imap_password),
    }
    return {
        "loop_running": discovery.running,
        "interval_minutes": settings.discovery_interval_minutes,
        "searches": config.get("searches") or [],
        "sources": {
            name: {
                "enabled_in_config": bool((configured.get(name) or {}).get("enabled")),
                "allowed_by_env": allowed.get(name, True),
            }
            for name in SOURCE_REGISTRY
        },
        "last_run": [asdict(r) for r in discovery.last_reports],
        # Per-ATS access state. When an ATS is "blocked", polling won't get
        # through (Cloudflare bot challenge): set up job alerts on the company's
        # careers site instead - the email_alerts source reads those.
        "ats_access": {
            ats: company_registry.cooldown_status(ats)
            for ats in company_registry.SUPPORTED_ATS
            if company_registry.cooldown_status(ats)["state"] != "ok"
        } or {"state": "all ok"},
    }

@app.post("/discovery/run")
async def run_discovery(source: list[str] | None = Query(None)):
    unknown = set(source or []) - SOURCE_REGISTRY.keys()
    if unknown:
        raise HTTPException(400, f"Unknown sources: {sorted(unknown)}")
    try:
        reports = await discovery.run_once(set(source) if source else None)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return [asdict(r) for r in reports]

class CompanyAdd(BaseModel):
    url: str
    name: str | None = None

class CompanyCheck(BaseModel):
    url: str | None = None          # any job-board URL for the company
    company_id: int | None = None   # or an id from GET /companies
    mode: str = Field("auto", pattern="^(auto|api|browser)$")

@app.get("/companies")
def list_companies(
    status: str | None = None,
    ats: str | None = None,
    limit: int = Query(200, le=5000),
    db: Session = Depends(db_session),
):
    stmt = select(Company).order_by(Company.id.desc()).limit(limit)
    if status:
        stmt = stmt.where(Company.status == status)
    if ats:
        stmt = stmt.where(Company.ats == ats)
    return [
        {"id": c.id, "name": c.name, "ats": c.ats, "board": c.board, "status": c.status,
         "found_via": c.found_via, "last_job_count": c.last_job_count,
         "last_checked_at": c.last_checked_at, "next_check_at": c.next_check_at}
        for c in db.scalars(stmt)
    ]

@app.get("/companies/stats")
def companies_stats():
    return company_registry.stats()

@app.post("/companies")
def add_company(payload: CompanyAdd):
    """Add a company by any job-board URL, or by its website/careers page."""
    ref = company_registry.board_from_url(payload.url, payload.name)
    if ref:
        added = company_registry.add_refs([ref], "manual")
        return {"added": bool(added), "ats": ref.ats, "board": ref.board,
                "note": None if ref.ats in company_registry.SUPPORTED_ATS
                else f"{ref.ats} boards can't be polled yet; saved for later"}
    added = company_registry.add_careers_pages([(payload.url, payload.name)], "manual")
    return {"added": bool(added), "ats": None,
            "note": "Not a known job board URL; queued to check this page for one on the next run"}

@app.post("/companies/check")
async def check_company_now(payload: CompanyCheck, db: Session = Depends(db_session)):
    """Check one company's board right now (top targets). Uses the public API,
    falling back to the careers page in the browser for Workday when the API
    is rate limited. One check at a time; not for bulk use."""
    company_id = payload.company_id
    if company_id is None:
        if not payload.url:
            raise HTTPException(400, "Give a url or company_id")
        ref = company_registry.board_from_url(payload.url)
        if not ref:
            raise HTTPException(400, "Not a recognized job-board URL (use POST /companies to "
                                     "queue a careers page instead)")
        company_registry.add_refs([ref], "manual")
        company_id = db.scalar(select(Company.id).where(Company.ats == ref.ats,
                                                         Company.board == ref.board))
    try:
        # check_company launches its own dedicated browser for the Workday path.
        return await check_company(discovery, company_id, payload.mode)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))

@app.post("/worker/stop")
async def stop_worker():
    await worker.stop()
    return {"worker_running": worker.running}
