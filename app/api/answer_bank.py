"""Manage the answer bank: answers reused across applications (see services/answer_bank.py)."""
import json

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import SessionLocal
from ..models import AnswerBankEntry
from ..schemas import AnswerBankResponse, AnswerBankUpdate

router = APIRouter(prefix="/answer-bank", tags=["answer bank"])


def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _out(entry: AnswerBankEntry) -> AnswerBankResponse:
    out = AnswerBankResponse.model_validate(entry)
    out.options = json.loads(entry.options_json) if entry.options_json else None
    return out


def _get(db: Session, entry_id: int) -> AnswerBankEntry:
    entry = db.get(AnswerBankEntry, entry_id)
    if entry is None:
        raise HTTPException(404, "Answer bank entry not found")
    return entry


@router.get("", response_model=list[AnswerBankResponse])
def list_entries(approved: bool | None = None, q: str | None = None, db: Session = Depends(db_session)):
    stmt = select(AnswerBankEntry).order_by(AnswerBankEntry.updated_at.desc())
    if approved is not None:
        stmt = stmt.where(AnswerBankEntry.approved_by_human.is_(approved))
    if q:
        stmt = stmt.where(AnswerBankEntry.question.ilike(f"%{q}%"))
    return [_out(e) for e in db.scalars(stmt)]


@router.patch("/{entry_id}", response_model=AnswerBankResponse)
def update_entry(entry_id: int, payload: AnswerBankUpdate, db: Session = Depends(db_session)):
    """Edit an answer and/or approve it for reuse (only approved entries are reused)."""
    entry = _get(db, entry_id)
    if payload.answer is not None:
        if not payload.answer.strip():
            raise HTTPException(422, "Answer cannot be empty; delete the entry instead")
        entry.answer = payload.answer
        entry.source = "human"
        entry.approved_by_human = True
    if payload.approved_by_human is not None:
        entry.approved_by_human = payload.approved_by_human
    db.commit()
    db.refresh(entry)
    return _out(entry)


@router.delete("/{entry_id}", status_code=204)
def delete_entry(entry_id: int, db: Session = Depends(db_session)):
    db.delete(_get(db, entry_id))
    db.commit()
