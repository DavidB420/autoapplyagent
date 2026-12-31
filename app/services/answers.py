"""Answer resolver: decide what to put in each extracted ATS form field.

Sources, in order; the first that gives an answer wins:
  1. human      - an answer a person entered/approved for this application (PATCH /fields)
  2. document   - file uploads (resume / cover letter / transcript)
  3. attestation- signatures, certifications, consents: always routed to a human
  4. default    - voluntary self-identification: the profile's explicit choice, else "decline"
  5. profile    - deterministic mapping from the candidate profile (contact, work
                  authorization, preferences, work history / education entries)
  6. bank       - a human-approved answer to the same (high) or a similar (medium)
                  question on an earlier application; see answer_bank.py. For legal and
                  preference questions the profile lacks, only an exact match is used.
  7. prefilled  - a value the ATS already filled (e.g. from resume parsing); kept as-is
  8. llm        - LLMClient with candidate context; select/radio answers must be an option
Required fields with no answer get needs_review=True, which pauses the application.
Optional fields with no confident answer are left blank instead of guessed.

Profile facts are read from CandidateProfile columns and these optional keys of
profile_json (anything missing is simply not answered deterministically):
  contact: first_name, last_name, address_line1, address_line2, city, state,
           postal_code, country, linkedin, github, website
  work_authorization: authorized_to_work (bool), requires_sponsorship (bool)
  preferences: salary_expectation, willing_to_relocate, start_date, notice_period
  self_identification: gender, race_ethnicity, veteran_status, disability_status
  experience / education: lists; fall back to resume_extraction's lists
"""
import calendar
import json
import re
from pathlib import Path
from typing import Any

from ..ats.base import FieldType, FormField, ResolvedAnswer
from ..ats.form_extractor import match_option
from ..models import ApplicationField, CandidateProfile, Job
from .answer_bank import AnswerBank
from .llm import LLMClient

ATTESTATION = re.compile(
    r"\b(signature|e-?sign|sign(ed)? (here|name)|certif(y|ication that)|attest|acknowledge|"
    r"consent|background check|i (have read|agree|understand)|terms (and|&) conditions|"
    r"privacy (policy|notice|statement)|true and (complete|correct|accurate))\b", re.I)
SELF_ID = re.compile(
    r"\b(gender|sex|race|ethnic|hispanic|latin[oax]|veteran|disabilit|disabled|pronoun|"
    r"sexual orientation|transgender)\b", re.I)
DECLINE = re.compile(r"(not|n't) (wish|want) to|decline|prefer not|choose not|do not want|rather not|not to (self|disclose|answer)", re.I)
RESUME = re.compile(r"\b(resume|résumé|cv|curriculum vitae)\b", re.I)
COVER = re.compile(r"cover\s*letter", re.I)
TRANSCRIPT = re.compile(r"transcript", re.I)
YES_NO = {True: "Yes", False: "No"}
CURRENT = {"", "present", "current", "now", "ongoing", "today"}
CURRENT_ROLE = r"currently (work|employed)|current (job|position|employer|role)|i still work|still employed"
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def normalize_date(value) -> str | None:
    """'June 2021', 'Jun. 2021', '06/2021', '2021-06', '2021-06-15', '2021' -> 'YYYY-MM' or 'YYYY'."""
    text = str(value).strip().lower()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})(-\d{1,2})?", text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2}/)?(\d{4})", text)
    if m:
        return f"{m.group(3)}-{int(m.group(1)):02d}"
    m = re.fullmatch(r"([a-z]{3})[a-z]*\.?,? (\d{4})", text)
    if m and m.group(1) in MONTHS:
        return f"{m.group(2)}-{MONTHS[m.group(1)]:02d}"
    m = re.fullmatch(r"\d{4}", text)
    return text if m else None

# (pattern on label, profile getter name). First match wins, so order matters.
CONTACT_RULES = [
    (r"\b(first|given) name\b", "first_name"),
    (r"\b(last|family) name\b|\bsurname\b", "last_name"),
    (r"^(full |legal )?name$|^your name$", "full_name"),
    (r"e-?mail", "email"),
    (r"\b(phone|mobile|telephone)( number)?$|^phone$", "phone"),
    (r"address( line)? ?1|street", "address_line1"),
    (r"address( line)? ?2", "address_line2"),
    (r"\bcity\b|\btown\b", "city"),
    (r"\bstate\b|\bprovince\b|\bregion\b", "state"),
    (r"postal|zip", "postal_code"),
    (r"^country$|country of residence", "country"),
    (r"linkedin", "linkedin"),
    (r"github", "github"),
    (r"website|portfolio|personal (site|url)", "website"),
]
AUTH_RULES = [
    (r"sponsor", "requires_sponsorship"),
    (r"(legally )?(authori[sz]ed|eligible|permitted)( to work)?|right to work", "authorized_to_work"),
]
PREFERENCE_RULES = [
    (r"salary|compensation|pay expectation", "salary_expectation"),
    (r"relocat", "willing_to_relocate"),
    (r"start date|available to start|availability date|when can you start", "start_date"),
    (r"notice period", "notice_period"),
]
EXPERIENCE_RULES = [
    (r"job title|^title$|position", "title"),
    (r"company|employer|organi[sz]ation", "company"),
    (r"location", "location"),
    (r"^from$|start", "start_date"),
    (r"^to$|end", "end_date"),
    (r"description|responsibilit|role description", "highlights"),
]
EDUCATION_RULES = [
    (r"school|university|institution|college", "institution"),
    (r"degree", "degree"),
    (r"field of study|major|discipline", "field"),
    (r"gpa|grade|overall result", "gpa"),
    (r"^from$|start", "start_date"),
    (r"^to$|end|graduat", "end_date"),
]
SELF_ID_KEYS = [
    (r"gender|sex\b|pronoun|transgender|sexual orientation", "gender"),
    (r"race|ethnic|hispanic|latin", "race_ethnicity"),
    (r"veteran", "veteran_status"),
    (r"disab", "disability_status"),
]


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower())).strip()


def field_signature(field: FormField) -> str:
    return "|".join([_norm(field.section), field.group or "", _norm(field.label), field.type.value])[:1000]


def encode_answer(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, list):
        return "; ".join(str(v) for v in value)
    return str(value)


class AnswerResolver:
    def __init__(self, profile: CandidateProfile, job: Job, documents: dict[str, Path | None],
                 llm: LLMClient | None = None, bank: AnswerBank | None = None, tenant: str | None = None,
                 document_texts: dict[str, str] | None = None):
        self.profile = profile
        self.job = job
        self.documents = documents
        self.llm = llm or LLMClient()
        self.bank = bank
        self.tenant = tenant
        self.document_texts = document_texts or {}
        try:
            data = json.loads(profile.profile_json or "{}")
        except json.JSONDecodeError:
            data = {}
        self.data = data if isinstance(data, dict) else {}
        self.extraction = self.data.get("resume_extraction") if isinstance(self.data.get("resume_extraction"), dict) else {}

    # ---- profile lookups -------------------------------------------------
    def _section(self, key: str) -> dict:
        value = self.data.get(key)
        return value if isinstance(value, dict) else {}

    def _links(self) -> list[str]:
        contact = self.extraction.get("contact") if isinstance(self.extraction.get("contact"), dict) else {}
        links = contact.get("links") or []
        return [str(l) for l in links if l]

    def contact(self, key: str) -> str | None:
        explicit = self._section("contact").get(key)
        if explicit:
            return str(explicit)
        name_parts = (self.profile.full_name or "").split()
        location = [p.strip() for p in (self.profile.location or "").split(",") if p.strip()]
        derived = {
            "full_name": self.profile.full_name,
            "first_name": name_parts[0] if len(name_parts) >= 2 else None,
            "last_name": name_parts[-1] if len(name_parts) >= 2 else None,
            "email": self.profile.email,
            "phone": self.profile.phone,
            "city": location[0] if len(location) >= 2 else None,
            "state": location[1] if len(location) >= 2 else None,
        }
        if key in derived:
            return derived[key]
        if key in {"linkedin", "github"}:
            return next((l for l in self._links() if key in l.lower()), None)
        if key == "website":
            return next((l for l in self._links() if "linkedin" not in l.lower() and "github" not in l.lower()), None)
        return None

    def _entries(self, key: str) -> list[dict]:
        entries = self.data.get(key)
        if not isinstance(entries, list) or not entries:
            entries = self.extraction.get(key)
        names = ("company", "title") if key == "experience" else ("institution", "degree")
        return [e for e in entries or [] if isinstance(e, dict) and any(e.get(n) for n in names)]

    # ---- resolution -------------------------------------------------------
    async def resolve(self, field: FormField, stored: ApplicationField | None = None) -> ResolvedAnswer:
        if stored is not None and stored.human_override:
            return ResolvedAnswer(stored.answer, "human", "high", evidence="Entered or approved by a person")
        label = field.label or ""
        text = _norm(label)

        if field.type == FieldType.FILE:
            return self._file(field, label)
        if ATTESTATION.search(label):
            return self._review(field, "Legal attestation, signature or consent: a person must answer this")
        if SELF_ID.search(label):
            return self._self_id(field, text)
        if field.group:
            mapped = self._repeating(field, text)
            if mapped is not None:
                return mapped
        mapped = self._profile_mapping(field, text)
        if mapped is not None:
            return mapped
        banked = self._from_bank(field)
        if banked is not None:
            return banked

        if field.current_value and field.type not in (FieldType.CHECKBOX,):
            return ResolvedAnswer(None, "prefilled", "medium", evidence=f"Kept value pre-filled by the ATS: {field.current_value}")
        if field.type == FieldType.CHECKBOX:
            if field.required:
                return self._review(field, "Required checkbox with no profile mapping")
            return ResolvedAnswer(None, "none", "none")
        return await self._llm(field)

    def _profile_mapping(self, field: FormField, text: str) -> ResolvedAnswer | None:
        for pattern, key in CONTACT_RULES:
            if re.search(pattern, text):
                value = self.contact(key)
                # A missing contact fact falls through to the ATS prefill / LLM.
                return self._fit(field, value, "profile", "high", f"profile contact.{key}") if value else None
        for rules, getter, kind in ((AUTH_RULES, self._auth, "work_authorization"),
                                    (PREFERENCE_RULES, self._preference, "preferences")):
            for pattern, key in rules:
                if re.search(pattern, text):
                    value = getter(key)
                    if value is None:
                        # Legal and preference facts are never guessed; a person's earlier
                        # answer to the very same question is the only other source.
                        return (self._from_bank(field, exact_only=True)
                                or self._review(field, f"Profile has no {kind}.{key}; fill it in or answer here"))
                    return self._fit(field, value, "profile", "high", f"profile {kind}.{key}")
        return None

    def _from_bank(self, field: FormField, exact_only: bool = False) -> ResolvedAnswer | None:
        if self.bank is None:
            return None
        employers = [str(e.get("company")) for e in self._entries("experience") if e.get("company")]
        match = self.bank.lookup(field, self.job.company, self.tenant, employers, exact_only=exact_only)
        if match is None:
            return None
        return ResolvedAnswer(match.answer, "bank", match.confidence, evidence=match.evidence,
                              extra={"bank_entry_id": match.entry.id})

    def _auth(self, key: str):
        value = self._section("work_authorization").get(key)
        return YES_NO[value] if isinstance(value, bool) else value

    def _preference(self, key: str):
        value = self._section("preferences").get(key)
        return YES_NO[value] if isinstance(value, bool) else value

    def _review(self, field: FormField, why: str) -> ResolvedAnswer:
        if field.required:
            return ResolvedAnswer(None, "none", "none", needs_review=True, evidence=why)
        return ResolvedAnswer(None, "none", "none", evidence=f"Optional; left blank. {why}")

    def _fit(self, field: FormField, value: Any, source: str, confidence: str, evidence: str) -> ResolvedAnswer:
        """Constrain a value to the field's options when it has them."""
        if field.options and field.type in (FieldType.SELECT, FieldType.RADIO):
            choice = match_option(value, field.options)
            if choice is None:
                return self._review(field, f"{evidence} = {value!r}, which matches none of the options")
            value = choice
        return ResolvedAnswer(value, source, confidence, evidence=evidence)

    def _fit_month(self, field: FormField, month: int, where: str) -> ResolvedAnswer:
        names = list(calendar.month_name)[month], list(calendar.month_abbr)[month]
        if not field.options:
            return ResolvedAnswer(f"{month:02d}", "profile", "high", evidence=where)
        for candidate in (f"{month:02d}", str(month), *names):
            choice = match_option(candidate, field.options)
            if choice is not None:
                return ResolvedAnswer(choice, "profile", "high", evidence=where)
        return self._review(field, f"{where}: month {month} matches none of the options")

    def _file(self, field: FormField, label: str) -> ResolvedAnswer:
        hint = f"{label} {field.id}"
        for pattern, key in ((COVER, "cover_letter"), (TRANSCRIPT, "transcript"), (RESUME, "resume")):
            if pattern.search(hint):
                path = self.documents.get(key)
                if path:
                    return ResolvedAnswer(str(path), "document", "high", evidence=f"{key} document")
                return self._review(field, f"No {key} document selected for this application")
        # Unlabelled upload: Workday's autofill page and many iCIMS resume steps.
        if self.documents.get("resume") and (field.required or "upload" in hint.lower() or "file" in hint.lower()):
            return ResolvedAnswer(str(self.documents["resume"]), "document", "medium", evidence="Unlabelled upload; used the resume")
        return self._review(field, "File upload with no matching document")

    def _self_id(self, field: FormField, text: str) -> ResolvedAnswer:
        chosen = self._section("self_identification")
        for pattern, key in SELF_ID_KEYS:
            if re.search(pattern, text) and chosen.get(key):
                return self._fit(field, chosen[key], "profile", "high", f"profile self_identification.{key}")
        if field.options:
            decline = next((o for o in field.options if DECLINE.search(o)), None)
            if decline:
                return ResolvedAnswer(decline, "default", "high", evidence="Voluntary self-identification: declined by default")
        return self._review(field, "Self-identification question without a 'decline' option")

    def entry_counts(self) -> dict[str, int]:
        """How many work-history / education entries the ATS form should have (Workday group names)."""
        return {"workExperience": len(self._entries("experience")), "education": len(self._entries("education"))}

    def _repeating(self, field: FormField, text: str) -> ResolvedAnswer | None:
        m = re.match(r"^(workExperience|education)-(\d+)$", field.group or "", re.I)
        if not m:
            return None
        kind, index = m.group(1).lower(), int(m.group(2)) - 1
        section = "experience" if kind == "workexperience" else "education"
        entries = self._entries(section)
        if index >= len(entries):
            # An entry the ATS created (e.g. resume autofill) that the profile doesn't have.
            if field.current_value:
                return ResolvedAnswer(None, "prefilled", "medium",
                                      evidence=f"{section} entry {index + 1} is not in the profile; kept the ATS value")
            return self._review(field, f"{section} entry {index + 1} is not in the profile")
        entry = entries[index]
        current_role = str(entry.get("end_date") or "").strip().lower() in CURRENT
        if kind == "workexperience" and field.type == FieldType.CHECKBOX and re.search(CURRENT_ROLE, text):
            return ResolvedAnswer("true" if current_role else "false", "profile", "high",
                                  evidence=f"profile experience[{index}].end_date")
        rules = EXPERIENCE_RULES if kind == "workexperience" else EDUCATION_RULES
        for pattern, key in rules:
            if not re.search(pattern, text):
                continue
            where = f"profile {section}[{index}].{key}"
            if key == "end_date" and kind == "workexperience" and current_role:
                # Workday hides "To" once "I currently work here" is ticked.
                return ResolvedAnswer(None, "profile", "high", evidence=f"{where}: current role, no end date")
            value = entry.get(key)
            if isinstance(value, list):
                value = "\n".join(f"- {v}" for v in value if v) or None
            if value in (None, ""):
                return self._review(field, f"{where} is empty")
            if field.type == FieldType.DATE or key in ("start_date", "end_date"):
                date = normalize_date(value)
                if date is None:
                    return self._review(field, f"{where} = {value!r} is not a date the form can take")
                # Some forms split a date into separate Month / Year inputs or selects.
                if re.search(r"\bmonth\b", text):
                    if len(date) != 7:
                        return self._review(field, f"{where} = {value!r} has no month")
                    return self._fit_month(field, int(date[5:]), where)
                value = date[:4] if re.search(r"\byear\b", text) else date
            return self._fit(field, value, "profile", "high", where)
        return None

    def _context(self) -> str:
        parts = [
            f"Applying to: {self.job.title} at {self.job.company}",
            f"Name: {self.profile.full_name or ''}",
            f"Location: {self.profile.location or ''}",
            f"Resume:\n{(self.document_texts.get('resume') or self.profile.resume_text or '')[:12000]}",
            "Structured profile:\n" + json.dumps(
                {k: v for k, v in self.data.items() if k != "resume_extraction"}, ensure_ascii=False)[:6000],
        ]
        for key, label in (("cover_letter", "Base/generated cover letter"),
                           ("transcript", "Transcript")):
            text = self.document_texts.get(key)
            if text:
                parts.append(f"{label}:\n{text[:8000]}")
        return "\n\n".join(parts)

    async def _llm(self, field: FormField) -> ResolvedAnswer:
        question = field.label + (f" (section: {field.section})" if field.section else "")
        options = field.options if field.type in (FieldType.SELECT, FieldType.RADIO, FieldType.MULTISELECT) else None
        retrieved = self.bank.context_for(field, self.job.company, self.tenant, limit=3) if self.bank else ""
        context = self._context()
        if retrieved:
            context += f"\n\nSimilar human-approved past answers:\n{retrieved}"
        result = await self.llm.answer(question, context, options)
        answer = (result.answer or "").strip()
        if not answer or result.source != "llm":
            return self._review(field, result.evidence or "The LLM gave no answer")
        if options:
            if field.type == FieldType.MULTISELECT:
                picks = [match_option(a, options) for a in answer.split(";")]
                if not picks or any(p is None for p in picks):
                    return self._review(field, f"LLM answer {answer!r} is not among the options")
                answer = "; ".join(picks)
            else:
                choice = match_option(answer, options)
                if choice is None:
                    return self._review(field, f"LLM answer {answer!r} is not among the options")
                answer = choice
        if result.needs_review:
            if not field.required:
                return ResolvedAnswer(None, "llm", "none", evidence=f"Optional; LLM unsure, left blank. {result.evidence or ''}")
            return ResolvedAnswer(answer, "llm", "medium", needs_review=True, evidence=result.evidence)
        return ResolvedAnswer(answer, "llm", "medium", evidence=result.evidence)
