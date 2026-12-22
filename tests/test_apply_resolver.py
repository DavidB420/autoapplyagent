import json

import pytest

from app.ats.base import FieldType, FormField
from app.ats.form_extractor import match_option
from app.models import ApplicationField, CandidateProfile, Job
from app.services.answers import AnswerResolver, field_signature, normalize_date
from app.services.llm import AnswerResult
from conftest import FakeLLM, run

PROFILE = CandidateProfile(
    full_name="Casey Q Example", email="casey@example.com", phone="555-0100", location="Toronto, ON",
    profile_json=json.dumps({
        "contact": {"linkedin": "https://linkedin.com/in/casey"},
        "work_authorization": {"authorized_to_work": True},
        "self_identification": {"veteran_status": "I am not a protected veteran"},
        "experience": [{"company": "Acme", "title": "Engineer", "start_date": "2021-06", "end_date": "Present"}],
        "resume_extraction": {"contact": {"links": ["https://github.com/casey"]},
                              "education": [{"institution": "U of T", "degree": "BSc"}]},
    }),
)
JOB = Job(title="Software Engineer", company="Acme", url="https://acme.wd5.myworkdayjobs.com/x")


def resolve(field, stored=None, llm=None, documents=None):
    resolver = AnswerResolver(PROFILE, JOB, documents or {}, llm or FakeLLM())
    return run(resolver.resolve(field, stored))


def f(label, type=FieldType.TEXT, required=True, options=None, group=None, current=None, id="x"):
    return FormField(id=id, label=label, type=type, required=required, options=options, group=group,
                     current_value=current, section="My Information")


@pytest.mark.parametrize("label,expected", [
    ("First Name", "Casey"), ("Last Name", "Example"), ("Email Address", "casey@example.com"),
    ("Phone Number", "555-0100"), ("City", "Toronto"), ("State/Province", "ON"),
    ("LinkedIn Profile", "https://linkedin.com/in/casey"), ("GitHub", "https://github.com/casey"),
])
def test_profile_contact_mapping(label, expected):
    r = resolve(f(label))
    assert (r.value, r.source, r.confidence, r.needs_review) == (expected, "profile", "high", False)


def test_work_authorization_is_constrained_to_options():
    r = resolve(f("Are you legally authorized to work in Canada?", FieldType.RADIO, options=["Yes", "No"]))
    assert (r.value, r.source) == ("Yes", "profile")


def test_missing_legal_fact_goes_to_review_never_llm():
    llm = FakeLLM()
    r = resolve(f("Will you now or in the future require sponsorship?", FieldType.SELECT, options=["Yes", "No"]), llm=llm)
    assert r.needs_review and r.value is None
    assert llm.questions == []


def test_attestation_always_needs_a_human():
    r = resolve(f("I certify that the information provided is true and complete", FieldType.CHECKBOX))
    assert r.needs_review and r.value is None


@pytest.mark.parametrize("label,type,options", [
    ("Electronic Signature (type your full legal name)", FieldType.TEXT, None),
    ("I acknowledge that I have read the job description", FieldType.RADIO, ["Yes", "No"]),
    ("Do you consent to a background check?", FieldType.SELECT, ["Yes", "No"]),
])
def test_attestations_never_reach_the_llm(label, type, options):
    llm = FakeLLM()
    r = resolve(f(label, type, options=options), llm=llm)
    assert r.needs_review and r.value is None
    assert llm.questions == []


def test_optional_attestation_is_left_blank_not_paused():
    r = resolve(f("I consent to the privacy policy", FieldType.CHECKBOX, required=False))
    assert not r.needs_review and r.value is None


def test_self_identification_declines_by_default():
    r = resolve(f("Gender", FieldType.SELECT, options=["Male", "Female", "I do not wish to answer"]))
    assert (r.value, r.source, r.needs_review) == ("I do not wish to answer", "default", False)


def test_self_identification_uses_explicit_profile_choice():
    options = ["I am a protected veteran", "I am not a protected veteran", "I don't wish to answer"]
    r = resolve(f("Veteran Status", FieldType.SELECT, options=options))
    assert (r.value, r.source) == ("I am not a protected veteran", "profile")


def test_self_identification_without_decline_option_needs_review():
    r = resolve(f("Race", FieldType.SELECT, options=["A", "B"]))
    assert r.needs_review


def test_repeating_group_corrects_bad_autofill():
    r = resolve(f("Job Title", group="workExperience-1", current="Engineer (parsed wrong)"))
    assert (r.value, r.source) == ("Engineer", "profile")
    assert resolve(f("From", FieldType.DATE, group="workExperience-1")).value == "2021-06"
    # Current role: the To date is deliberately left empty, and never sent to the LLM
    llm = FakeLLM()
    to = resolve(f("To", FieldType.DATE, group="workExperience-1"), llm=llm)
    assert (to.value, to.source, to.needs_review, llm.questions) == (None, "profile", False, [])
    assert resolve(f("I currently work here", FieldType.CHECKBOX, group="workExperience-1")).value == "true"
    # education falls back to the resume extraction
    assert resolve(f("School or University", group="education-1")).value == "U of T"


def test_file_fields_use_documents():
    docs = {"resume": "/data/r.pdf", "cover_letter": None}
    assert resolve(f("Resume/CV", FieldType.FILE), documents=docs).value == "/data/r.pdf"
    r = resolve(f("Cover Letter", FieldType.FILE), documents=docs)
    assert r.needs_review
    assert not resolve(f("Cover Letter", FieldType.FILE, required=False), documents=docs).needs_review


def test_prefilled_value_is_kept():
    r = resolve(f("Preferred Name", current="Case"))
    assert r.value is None and r.source == "prefilled"


def test_llm_answer_must_be_an_option():
    class BadLLM:
        async def answer(self, question, context, options=None):
            return AnswerResult("Maybe", "llm", False, "made up")
    r = resolve(f("How Did You Hear About Us?", FieldType.SELECT, options=["LinkedIn", "Referral"]), llm=BadLLM())
    assert r.needs_review and r.value is None


def test_llm_answer_matched_to_option():
    r = resolve(f("How Did You Hear About Us?", FieldType.SELECT, options=["Job Board", "LinkedIn"]))
    assert (r.value, r.source, r.confidence) == ("LinkedIn", "llm", "medium")


def test_llm_context_includes_selected_documents():
    class CapturingLLM(FakeLLM):
        async def answer(self, question, context, options=None):
            self.context = context
            return AnswerResult("answer", "llm", False, "fake")

    llm = CapturingLLM()
    resolver = AnswerResolver(
        PROFILE,
        JOB,
        {},
        llm,
        document_texts={
            "resume": "Selected resume text",
            "cover_letter": "Reviewed base letter",
            "transcript": "Transcript grades",
        },
    )
    run(resolver.resolve(f("Why should we hire you?", FieldType.TEXTAREA)))
    assert "Selected resume text" in llm.context
    assert "Reviewed base letter" in llm.context
    assert "Transcript grades" in llm.context


def test_unsure_llm_on_optional_field_leaves_it_blank():
    class UnsureLLM:
        async def answer(self, question, context, options=None):
            return AnswerResult("Something", "llm", True, "not in resume")
    r = resolve(f("Anything else?", FieldType.TEXTAREA, required=False), llm=UnsureLLM())
    assert r.value is None and not r.needs_review
    r = resolve(f("Anything else?", FieldType.TEXTAREA, required=True), llm=UnsureLLM())
    assert r.value == "Something" and r.needs_review


def test_unconfigured_llm_routes_required_to_review():
    class NoLLM:
        async def answer(self, question, context, options=None):
            return AnswerResult("", "unconfigured", True, "LLM endpoint or model is not configured")
    assert resolve(f("Why us?", FieldType.TEXTAREA), llm=NoLLM()).needs_review


def test_human_answer_wins():
    stored = ApplicationField(answer="Custom", human_override=True)
    r = resolve(f("First Name"), stored=stored)
    assert (r.value, r.source) == ("Custom", "human")


def test_signature_is_stable_and_ignores_dom_id():
    a = f("First Name *", id="input-1")
    b = f("first name", id="input-99")
    assert field_signature(a) == field_signature(b)


@pytest.mark.parametrize("value,options,expected", [
    ("yes", ["Yes", "No"], "Yes"),
    ("United States", ["Canada", "United States of America"], "United States of America"),
    ("I do not wish to answer", ["Male", "I do not wish to answer"], "I do not wish to answer"),
    ("Maybe", ["Yes", "No"], None),
    ("No", ["No", "Not applicable"], "No"),
    ("Not applicable", ["Yes", "No"], None),
    ("Yes", ["Y", "N"], None),
])
def test_match_option(value, options, expected):
    assert match_option(value, options) == expected


HISTORY = CandidateProfile(full_name="Casey Example", profile_json=json.dumps({
    "experience": [
        {"company": "Acme", "title": "Engineer", "start_date": "June 2021", "end_date": "Present"},
        {"company": "Globex", "title": "Intern", "start_date": "Jan. 2019", "end_date": "05/2021"},
        {"company": None, "title": None, "highlights": ["stray bullet"]},
    ],
    "education": [{"institution": "U of T", "degree": "BSc", "end_date": "Spring"}],
}))


def resolve_history(field, llm=None):
    return run(AnswerResolver(HISTORY, JOB, {}, llm or FakeLLM()).resolve(field))


def test_entry_counts_ignore_empty_entries():
    assert AnswerResolver(HISTORY, JOB, {}).entry_counts() == {"workExperience": 2, "education": 1}


def test_second_entry_dates_are_normalized():
    assert resolve_history(f("From", FieldType.DATE, group="workExperience-2")).value == "2019-01"
    assert resolve_history(f("To", FieldType.DATE, group="workExperience-2")).value == "2021-05"
    assert resolve_history(f("Company", group="workExperience-2")).value == "Globex"
    assert resolve_history(f("I currently work here", FieldType.CHECKBOX, group="workExperience-2")).value == "false"
    assert resolve_history(f("From", FieldType.DATE, group="workExperience-1")).value == "2021-06"


def test_unparseable_or_missing_entry_fact_goes_to_review_not_llm():
    llm = FakeLLM()
    r = resolve_history(f("To", FieldType.DATE, group="education-1"), llm=llm)
    assert r.needs_review and "Spring" in r.evidence
    r = resolve_history(f("Location", group="workExperience-1"), llm=llm)
    assert r.needs_review
    assert not resolve_history(f("Location", group="workExperience-1", required=False), llm=llm).needs_review
    assert llm.questions == []


def test_entries_beyond_the_profile_keep_ats_values():
    r = resolve_history(f("Job Title", group="workExperience-3", current="Barista"))
    assert (r.value, r.source) == (None, "prefilled")
    assert resolve_history(f("Job Title", group="workExperience-3")).needs_review


@pytest.mark.parametrize("raw,expected", [
    ("2021-06", "2021-06"), ("2021-6-15", "2021-06"), ("06/2021", "2021-06"), ("6/15/2021", "2021-06"),
    ("June 2021", "2021-06"), ("Sept. 2020", "2020-09"), ("dec, 2018", "2018-12"), ("2019", "2019"),
    ("Present", None), ("Spring 2020", None), ("", None),
])
def test_normalize_date(raw, expected):
    assert normalize_date(raw) == expected


def test_group_by_recurrence_splits_entries_on_first_label():
    from app.ats.form_extractor import group_by_recurrence
    labels = ["Employer", "Title", "Month", "Year", "Month", "Year", "Employer *", "Title", "School", "Degree", "Other"]
    fields = [f(label, id=f"k{i}") for i, label in enumerate(labels)]
    kinds = {f"k{i}": "workExperience" for i in range(8)} | {"k8": "education", "k9": "education"}
    counts = group_by_recurrence(fields, kinds)
    assert counts == {"workExperience": 2, "education": 1}
    assert [x.group for x in fields] == ["workExperience-1"] * 6 + ["workExperience-2"] * 2 + \
        ["education-1"] * 2 + [None]


@pytest.mark.parametrize("label,options,expected", [
    ("Start Month", None, "06"),
    ("Start Month", ["January", "February", "March", "April", "May", "June"], "June"),
    ("Start Month", ["Jan", "Feb", "Mar", "Apr", "May", "Jun"], "Jun"),
    ("Start Month", [str(m) for m in range(1, 13)], "6"),
    ("Start Year", ["2020", "2021"], "2021"),
    ("Start Date", None, "2021-06"),
])
def test_split_month_and_year_inputs(label, options, expected):
    type = FieldType.SELECT if options else FieldType.TEXT
    r = resolve_history(f(label, type, options=options, group="workExperience-1"))
    assert (r.value, r.source, r.needs_review) == (expected, "profile", False)


def test_month_of_a_year_only_date_needs_review():
    profile = CandidateProfile(profile_json=json.dumps({"education": [{"institution": "U", "end_date": "2020"}]}))
    r = run(AnswerResolver(profile, JOB, {}, FakeLLM()).resolve(f("Graduation Month", group="education-1")))
    assert r.needs_review
    r = run(AnswerResolver(profile, JOB, {}, FakeLLM()).resolve(f("Graduation Year", group="education-1")))
    assert r.value == "2020"


@pytest.mark.parametrize("label", ["I currently work here", "Currently employed here", "This is my current job"])
def test_current_role_checkbox_wording(label):
    assert resolve_history(f(label, FieldType.CHECKBOX, group="workExperience-1")).value == "true"
