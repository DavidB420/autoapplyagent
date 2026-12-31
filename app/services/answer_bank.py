"""Answer bank: reuse answers a person approved on earlier applications.

Questions are compared after normalisation (lowercase, no punctuation, employer
name removed), so "Have you ever worked for Acme?" and "Have you ever worked for
Globex?" are the same question. Matching:
  - exact normalised text           -> confidence high
  - similar text (ratio >= SIMILAR) -> confidence medium
Only entries with approved_by_human are reused. For select/radio fields the answer
must still be one of the new field's options. Questions that named the employer
are reused at medium confidence only, and not at all when the candidate's work
history includes the new employer (the answer to "worked for X before?" differs).

Attestations, signatures, consents, self-identification and file uploads are never
stored: each application needs its own human answer or the profile's.
"""
import json
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ats.base import FieldType, FormField
from ..ats.form_extractor import match_option
from ..models import AnswerBankEntry, Application, ApplicationField

SIMILAR = 0.9
NEVER_BANKED_TYPES = {FieldType.FILE.value, FieldType.REPEATING_GROUP.value}
BANKABLE_SOURCES = {"human", "llm", "bank"}
_SUFFIXES = re.compile(r"\b(inc|incorporated|corp|corporation|co|company|llc|ltd|limited|plc|gmbh|group|holdings)\b")


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower())).strip()


def company_names(company: str | None, tenant: str | None = None) -> list[str]:
    names = set()
    for raw in (company, tenant):
        n = _norm(raw)
        if len(n) >= 3:
            names.add(n)
            bare = re.sub(r"\s+", " ", _SUFFIXES.sub(" ", n)).strip()
            if len(bare) >= 3:
                names.add(bare)
    return sorted(names, key=len, reverse=True)


def normalize_question(label: str, companies: list[str]) -> tuple[str, bool]:
    """Return (normalized text, whether the question named the employer)."""
    text = _norm(re.sub(r"\(optional\)|\*", " ", label or "", flags=re.I))
    specific = False
    for name in companies:
        new = re.sub(rf"\b{re.escape(name)}\b", " ", text)
        if new != text:
            specific, text = True, new
    return re.sub(r"\s+", " ", text).strip(), specific


@dataclass
class BankMatch:
    entry: AnswerBankEntry
    answer: str
    confidence: str  # high | medium
    exact: bool

    @property
    def evidence(self) -> str:
        kind = "Same" if self.exact else "Similar"
        origin = f"application #{self.entry.application_id}" if self.entry.application_id else "the answer bank"
        return (f"{kind} question answered on {origin} ({self.entry.company or 'unknown employer'}): "
                f"{self.entry.question!r}")


def _is_excluded(label: str) -> bool:
    from .answers import ATTESTATION, SELF_ID  # resolver owns these rules
    return bool(ATTESTATION.search(label or "") or SELF_ID.search(label or ""))


class AnswerBank:
    def __init__(self, db: Session):
        self.db = db

    # ---- lookup ---------------------------------------------------------------
    def lookup(self, field: FormField, company: str | None, tenant: str | None = None,
               candidate_employers: list[str] | None = None, exact_only: bool = False) -> BankMatch | None:
        if field.type.value in NEVER_BANKED_TYPES or _is_excluded(field.label):
            return None
        companies = company_names(company, tenant)
        text, _ = normalize_question(field.label, companies)
        if not text:
            return None
        entries = self.db.scalars(select(AnswerBankEntry).where(
            AnswerBankEntry.field_type == field.type.value, AnswerBankEntry.approved_by_human.is_(True))).all()
        scored = []
        for entry in entries:
            ratio = 1.0 if entry.normalized_text == text else SequenceMatcher(None, entry.normalized_text, text).ratio()
            if ratio >= (1.0 if exact_only else SIMILAR):
                scored.append((ratio, entry))
        scored.sort(key=lambda pair: (-pair[0], -pair[1].id))
        employers = {_norm(e) for e in candidate_employers or []}
        for ratio, entry in scored:
            if entry.company_specific and employers & set(companies):
                continue  # "Have you worked for X before?": the candidate has, so a past "No" is wrong
            answer = self._fit(field, entry.answer)
            if answer is None:
                continue
            exact = ratio == 1.0
            confidence = "high" if exact and not entry.company_specific else "medium"
            return BankMatch(entry, answer, confidence, exact)
        return None

    @staticmethod
    def _fit(field: FormField, answer: str) -> str | None:
        if field.type in (FieldType.SELECT, FieldType.RADIO) and field.options:
            return match_option(answer, field.options)
        if field.type == FieldType.MULTISELECT and field.options:
            picks = [match_option(a, field.options) for a in answer.split(";") if a.strip()]
            return "; ".join(picks) if picks and None not in picks else None
        return answer

    def mark_reused(self, entry_id: int) -> None:
        entry = self.db.get(AnswerBankEntry, entry_id)
        if entry:
            entry.times_reused = (entry.times_reused or 0) + 1

    def context_for(self, field: FormField, company: str | None,
                    tenant: str | None = None, limit: int = 3) -> str:
        """Return the closest approved snippets as supplemental LLM context."""
        if field.type.value in NEVER_BANKED_TYPES or _is_excluded(field.label):
            return ""
        text, _ = normalize_question(field.label, company_names(company, tenant))
        if not text:
            return ""
        entries = self.db.scalars(select(AnswerBankEntry).where(
            AnswerBankEntry.field_type == field.type.value,
            AnswerBankEntry.approved_by_human.is_(True),
        )).all()
        scored = sorted(
            [
                (
                SequenceMatcher(None, entry.normalized_text, text).ratio(),
                entry,
                )
                for entry in entries
            ],
            key=lambda pair: (-pair[0], -pair[1].id),
        )
        lines = []
        for ratio, entry in scored[:limit]:
            if ratio < 0.35:
                continue
            answer = self._fit(field, entry.answer)
            if answer is not None:
                lines.append(
                    f"Q: {entry.question}\nA: {answer}\nSimilarity: {ratio:.2f}"
                )
        return "\n\n".join(lines)

    # ---- recording --------------------------------------------------------------
    def record(self, record: ApplicationField, app: Application, approved: bool) -> AnswerBankEntry | None:
        """Save one application field's answer. An approved entry is never replaced by an unapproved one."""
        if (record.signature == "generated-cover-letter"
                or record.answer in (None, "") or record.field_type in NEVER_BANKED_TYPES
                or _is_excluded(record.label) or record.answer_source not in BANKABLE_SOURCES):
            return None
        companies = company_names(app.job.company, _tenant_of(app))
        text, specific = normalize_question(record.label, companies)
        if not text:
            return None
        entry = self.db.scalar(select(AnswerBankEntry).where(
            AnswerBankEntry.normalized_text == text, AnswerBankEntry.field_type == record.field_type))
        if entry is not None and entry.approved_by_human and not approved:
            return entry
        if entry is None:
            entry = AnswerBankEntry(normalized_text=text, field_type=record.field_type, times_reused=0)
            self.db.add(entry)
        entry.question = record.label
        entry.company_specific = specific
        entry.options_json = record.options_json
        entry.answer = record.answer
        entry.source = record.answer_source if record.answer_source != "bank" else entry.source or "bank"
        entry.approved_by_human = approved
        entry.ats = app.job.ats
        entry.company = app.job.company
        entry.application_id = app.id
        self.db.flush()
        return entry

    def record_application(self, app: Application) -> int:
        """After submission: save every bankable answer the application used."""
        saved = 0
        for record in self.db.scalars(select(ApplicationField).where(ApplicationField.application_id == app.id)):
            if self.record(record, app, approved=record.human_override):
                saved += 1
        self.db.commit()
        return saved


def _tenant_of(app: Application) -> str | None:
    from urllib.parse import urlparse
    host = urlparse(app.job.url or "").netloc.lower()
    return host.split(".")[0].removeprefix("careers-") if host else None


def options_of(entry: AnswerBankEntry) -> list[str] | None:
    return json.loads(entry.options_json) if entry.options_json else None
