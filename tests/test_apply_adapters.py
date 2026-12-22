"""Workday / iCIMS adapters and the full worker against HTML fixtures in a real Chromium.

The fixtures in tests/fixtures/ats/ are synthetic pages that mirror each ATS's DOM
conventions (data-automation-id attributes, listbox widgets, split date inputs,
the iCIMS content iframe). Real captures can be added: the worker saves an HTML
snapshot of every page under data/applications/<id>/ (scrub personal data first).
"""
import json

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from playwright.async_api import async_playwright

import app.services.worker as worker_mod
from app.ats import form_extractor
from app.ats.base import FieldType, NeedsHuman, StepResult, TenantCredentials
from app.ats.icims import ICIMSAdapter
from app.ats.successfactors import SuccessFactorsAdapter
from app.ats.workday import WorkdayAdapter
from app.config import settings
from app.main import app as fastapi_app
from app.models import Application, TenantCredential
from conftest import FakeLLM, fixture_context, needs_chromium, run

pytestmark = needs_chromium

WD_URL = "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Remote/Software-Engineer_JR1"
IC_URL = "https://careers-acme.icims.com/jobs/1234/software-engineer/job"
SF_URL = "https://career5.successfactors.com/career?company=acme&career_job_req_id=12345"


class MemoryStore:
    def __init__(self, creds=None):
        self.creds, self.created = creds, None

    def get(self):
        return self.creds

    def create(self):
        self.created = self.creds = TenantCredentials("casey@example.com", "Gen3rated-Pass!")
        return self.created


async def with_page(ats, fn):
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        context = await fixture_context(browser, ats)
        page = await context.new_page()
        try:
            return await fn(page)
        finally:
            await browser.close()


def test_extractor_on_workday_page():
    async def go(page):
        await page.goto("https://acme.wd5.myworkdayjobs.com/fx/step2")
        fields = await form_extractor.extract_fields(page, "[data-automation-id='applyFlowPage']", "My Experience")
        return {f.label: f for f in fields}

    fields = run(with_page("workday", go))
    # Month and Year inputs both carry the container label "From"; the Workday adapter merges them.
    assert set(fields) == {"Job Title", "Company", "I currently work here", "From", "To", "Resume/CV",
                           "Are you legally authorized to work in the country where this job is located?",
                           "Why do you want to work here?"}
    title = fields["Job Title"]
    assert (title.type, title.required, title.current_value, title.group) == \
        (FieldType.TEXT, True, "Engineer (parsed wrong)", "workExperience-1")
    radio = fields["Are you legally authorized to work in the country where this job is located?"]
    assert radio.type == FieldType.RADIO and radio.options == ["Yes", "No"] and radio.required
    assert fields["Resume/CV"].type == FieldType.FILE  # hidden file input is still found
    assert not fields["Why do you want to work here?"].required


def test_extractor_skips_page_chrome():
    async def go(page):
        await page.goto(WD_URL)
        return await form_extractor.extract_fields(page)
    assert run(with_page("workday", go)) == []  # the header search box is not a form field


def test_workday_create_account_then_wizard():
    store = MemoryStore()

    async def go(page):
        wd = WorkdayAdapter(page, WD_URL)
        await wd.open(WD_URL)
        await wd.ensure_authenticated(store)
        step = await wd.current_step()
        section = await wd.section()
        account = await page.evaluate("localStorage.getItem('wd:account')")
        fields = {f.label: f for f in await wd.extract_fields()}
        return step, section, json.loads(account), fields

    step, section, account, fields = run(with_page("workday", go))
    assert store.created is not None and account == {"email": "casey@example.com"}
    assert (step, section) == (StepResult.NEXT_PAGE, "My Information")
    src = fields["How Did You Hear About Us?"]
    assert src.type == FieldType.SELECT and src.options == ["Job Board", "LinkedIn", "Referral"]
    assert src.current_value is None  # "Select One" placeholder is not a value


def test_workday_bad_password_needs_human():
    async def go(page):
        wd = WorkdayAdapter(page, WD_URL)
        await wd.open(WD_URL)
        with pytest.raises(NeedsHuman, match="Wrong email address or password"):
            await wd.ensure_authenticated(MemoryStore(TenantCredentials("casey@example.com", "nope")))
    run(with_page("workday", go))


def test_workday_fill_widgets_and_validation():
    async def go(page):
        wd = WorkdayAdapter(page, WD_URL)
        await wd.open(WD_URL)
        await wd.ensure_authenticated(MemoryStore(TenantCredentials("casey@example.com", "Correct-Horse-1")))
        fields = {f.label: f for f in await wd.extract_fields()}
        # Required fields empty -> Workday error -> NeedsHuman, never a silent skip
        with pytest.raises(NeedsHuman, match="required"):
            await wd.advance()
        with pytest.raises(ValueError):
            await wd.fill(fields["Country"], "Atlantis")
        for label, value in [("How Did You Hear About Us?", "LinkedIn"), ("Country", "canada"),
                             ("First Name", "Casey"), ("Last Name", "Example"),
                             ("Email Address", "casey@example.com"), ("Phone Number", "555-0100")]:
            await wd.fill(fields[label], value)
        assert await wd.advance() == StepResult.NEXT_PAGE
        fields = {f.label: f for f in await wd.extract_fields()}
        assert fields["From"].type == FieldType.DATE  # month + year merged
        await wd.fill(fields["From"], "2021-06")
        return json.loads(await page.evaluate("localStorage.getItem('wd:step1')")), \
            await page.locator("[data-automation-id='dateSectionMonth-input']").first.input_value(), \
            await page.locator("[data-automation-id='dateSectionYear-input']").first.input_value()

    step1, month, year = run(with_page("workday", go))
    assert step1["sourcePrompt"] == "LinkedIn" and step1["country"] == "Canada"
    assert step1["legalNameSection_firstName"] == "Casey"
    assert (month, year) == ("06", "2021")


def test_workday_add_entries_is_idempotent():
    async def go(page):
        wd = WorkdayAdapter(page, WD_URL)
        await page.goto("https://acme.wd5.myworkdayjobs.com/fx/step2")
        first = await wd.add_entries({"workExperience": 3, "education": 1})
        again = await wd.add_entries({"workExperience": 3, "education": 1})
        fewer = await wd.add_entries({"workExperience": 1})  # never removes entries
        groups = {f.group for f in await wd.extract_fields() if f.group}
        await page.goto("https://acme.wd5.myworkdayjobs.com/fx/step1")
        elsewhere = await wd.add_entries({"workExperience": 3})
        return first, again, fewer, groups, elsewhere

    first, again, fewer, groups, elsewhere = run(with_page("workday", go))
    assert first == {"workExperience": 2, "education": 1}  # entry 1 already existed
    assert again == {"workExperience": 0, "education": 0} and fewer == {"workExperience": 0}
    assert groups == {"workExperience-1", "workExperience-2", "workExperience-3", "education-1"}
    assert elsewhere == {}  # no Work Experience section on this page


def test_icims_add_entries_is_idempotent():
    async def go(page):
        ic = ICIMSAdapter(page, IC_URL)
        await page.goto("https://careers-acme.icims.com/fx/experience")
        first = await ic.add_entries({"workExperience": 2, "education": 1})
        again = await ic.add_entries({"workExperience": 2, "education": 1})
        fields = await ic.extract_fields()
        await page.goto("https://careers-acme.icims.com/fx/questions")
        elsewhere = await ic.add_entries({"workExperience": 2})
        return first, again, fields, elsewhere

    first, again, fields, elsewhere = run(with_page("icims", go))
    assert first == {"workExperience": 1, "education": 1}  # one empty job entry was already there
    assert again == {"workExperience": 0, "education": 0}
    grouped = {(f.group, f.label) for f in fields if f.group}
    assert ("workExperience-2", "Employer") in grouped and ("education-1", "Graduation Year") in grouped
    assert {f.group for f in fields if f.group} == {"workExperience-1", "workExperience-2", "education-1"}
    assert elsewhere == {}  # no repeating sections on this page


def test_icims_gate_and_pages():
    store = MemoryStore()

    async def go(page):
        ic = ICIMSAdapter(page, IC_URL)
        await ic.open(IC_URL)
        await ic.ensure_authenticated(store)
        step = await ic.current_step()
        fields = {f.label: f for f in await ic.extract_fields()}
        frame = await ic.frame()
        login = json.loads(await frame.evaluate("localStorage.getItem('ic:login')"))
        return step, fields, login, ic.tenant()

    step, fields, login, tenant = run(with_page("icims", go))
    assert tenant == "careers-acme" and login == {"email": "casey@example.com"}
    assert step == StepResult.NEXT_PAGE
    assert fields["Country"].options == ["Canada", "United States"] and fields["Country"].required
    assert fields["Upload your resume"].type == FieldType.FILE
    assert not fields["Phone"].required and "Search jobs" not in fields


def test_successfactors_gate_fields_and_submit(tmp_path):
    store = MemoryStore()
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 fixture")

    async def go(page):
        sf = SuccessFactorsAdapter(page, SF_URL)
        await sf.open(SF_URL)
        await sf.ensure_authenticated(store)
        step = await sf.current_step()
        fields = {f.label: f for f in await sf.extract_fields()}
        login = json.loads(await page.evaluate("localStorage.getItem('sf:login')"))
        await sf.fill(fields["First Name"], "Casey")
        await sf.fill(fields["Email Address"], "casey@example.com")
        await sf.fill(fields["Resume"], str(resume))
        assert await sf.advance() == StepResult.REVIEW_PAGE
        result = await sf.submit()
        return step, fields, login, result, await sf.current_step()

    step, fields, login, result, final_step = run(with_page("successfactors", go))
    assert store.created is not None
    assert step == StepResult.NEXT_PAGE and final_step == StepResult.SUBMITTED
    assert fields["Resume"].type == FieldType.FILE and login["email"] == "casey@example.com"
    assert result.submitted


# ---- full worker runs against the fixtures --------------------------------------


class FixtureBrowser:
    def __init__(self, ats):
        self.ats = ats

    async def start(self):
        self._p = await async_playwright().start()
        self._browser = await self._p.chromium.launch()
        self.context = await fixture_context(self._browser, self.ats)

    async def new_page(self):
        return await self.context.new_page()

    async def stop(self):
        await self._browser.close()
        await self._p.stop()


@pytest.fixture
def e2e(db_factory, candidate, monkeypatch):
    monkeypatch.setattr(settings, "credentials_key", Fernet.generate_key().decode())
    return TestClient(fastapi_app), db_factory


def _approve_all_flagged(client, app_id, answers):
    for f in client.get(f"/applications/{app_id}/fields").json():
        if f["needs_review"]:
            r = client.patch(f"/applications/{app_id}/fields/{f['id']}", json={"answer": answers[f["label"]]})
            assert r.status_code == 200, r.text
    assert client.post(f"/applications/{app_id}/approve").status_code == 200


def test_workday_end_to_end(e2e):
    client, db = e2e
    app_id = client.post("/applications/requests", json={"url": WD_URL}).json()["id"]

    async def go():
        w = worker_mod.ApplicationWorker()
        w.browser = FixtureBrowser("workday")
        w.llm = FakeLLM()
        await w.browser.start()
        try:
            await w.process_one()
            first_pause = db().get(Application, app_id).status
            _approve_all_flagged(client, app_id, {"I have read and consent to the terms and conditions": "true"})
            await w.process_one()
            second_pause = db().get(Application, app_id).status
            client.post(f"/applications/{app_id}/approve")
            await w.process_one()
            storage = await w.browser.context.storage_state()
            return first_pause, second_pause, storage
        finally:
            await w.browser.stop()

    first, second, storage = run(go())
    row = db().get(Application, app_id)
    assert (first, second, row.status) == ("NEEDS_REVIEW", "AWAITING_APPROVAL", "SUBMITTED"), row.error
    saved = {i["name"]: i["value"] for o in storage["origins"] for i in o["localStorage"]}
    step1, step2, step3 = (json.loads(saved[f"wd:step{n}"]) for n in (1, 2, 3))
    assert step1 == {"sourcePrompt": "LinkedIn", "country": "Canada", "legalNameSection_firstName": "Casey",
                     "legalNameSection_lastName": "Example", "email": "casey@example.com", "phone-number": "555-0100"}
    assert step2 == {
        # entry 1 came from resume autofill: title corrected, current role so no To date
        "workExperience-1.jobTitle": "Software Engineer", "workExperience-1.companyName": "Acme",
        "workExperience-1.currentlyWorkHere": "true", "workExperience-1.startDate": "06/2021",
        # entries added with "Add Another" / "Add"
        "workExperience-2.jobTitle": "Intern", "workExperience-2.companyName": "Globex",
        "workExperience-2.currentlyWorkHere": "", "workExperience-2.startDate": "05/2019",
        "workExperience-2.endDate": "08/2019",
        "education-1.school": "University of Toronto", "education-1.degree": "Bachelor's Degree",
        "education-1.fieldOfStudy": "Computer Science",
        "resume": "resume.pdf", "authorized": "Yes", "motivation": "I enjoy building reliable software."}
    assert step3 == {"gender": "I do not wish to answer", "agreementCheckbox": "true"}
    assert saved["wd:submitted"] == "1"
    cred = db().query(TenantCredential).one()
    assert (cred.ats, cred.tenant, cred.username, cred.created_by_agent) == ("workday", "acme", "casey@example.com", True)
    assert len(client.get(f"/applications/{app_id}/screenshots").json()) >= 5


def test_icims_end_to_end(e2e):
    client, db = e2e
    app_id = client.post("/applications/requests", json={"url": IC_URL}).json()["id"]

    async def go():
        w = worker_mod.ApplicationWorker()
        w.browser = FixtureBrowser("icims")
        w.llm = FakeLLM()
        await w.browser.start()
        try:
            await w.process_one()
            first_pause = db().get(Application, app_id).status
            flagged = sorted(f["label"] for f in client.get(f"/applications/{app_id}/fields").json() if f["needs_review"])
            _approve_all_flagged(client, app_id, {
                "Electronic Signature (type your full legal name)": "Casey Example",
                "I certify that the information provided is true and complete": "true"})
            await w.process_one()
            second_pause = db().get(Application, app_id).status
            client.post(f"/applications/{app_id}/approve")
            await w.process_one()
            storage = await w.browser.context.storage_state()
            return first_pause, flagged, second_pause, storage
        finally:
            await w.browser.stop()

    first, flagged, second, storage = run(go())
    row = db().get(Application, app_id)
    assert (first, second, row.status) == ("NEEDS_REVIEW", "AWAITING_APPROVAL", "SUBMITTED"), row.error
    assert flagged == ["Electronic Signature (type your full legal name)",
                       "I certify that the information provided is true and complete"]
    saved = {i["name"]: i["value"] for o in storage["origins"] for i in o["localStorage"]}
    profile = json.loads(saved["ic:profile"])
    assert profile == {"firstname": "Casey", "lastname": "Example", "email": "casey@example.com",
                       "phone": "555-0100", "city": "Toronto", "country": "Canada", "resume": "resume.pdf"}
    experience = json.loads(saved["ic:experience"])
    assert experience == {
        "we_employer_1": "Acme", "we_title_1": "Software Engineer", "we_start_1": "06/2021", "we_end_1": "",
        "we_current_1": True,
        "we_employer_2": "Globex", "we_title_2": "Intern", "we_start_2": "05/2019", "we_end_2": "08/2019",
        "we_current_2": False,
        "edu_school_1": "University of Toronto", "edu_degree_1": "Bachelor's Degree",
        "edu_major_1": "Computer Science", "edu_year_1": "2020"}
    questions = json.loads(saved["ic:questions"])
    assert questions == {"auth": "Yes", "sponsor": "No", "years": "5+", "why": "I enjoy building reliable software."}
    final = json.loads(saved["ic:final"])
    assert final == {"gender": "I do not wish to self-identify", "signature": "Casey Example", "certify": True}


def test_successfactors_end_to_end(e2e):
    client, db = e2e
    app_id = client.post("/applications/requests", json={"url": SF_URL}).json()["id"]

    async def go():
        w = worker_mod.ApplicationWorker()
        w.browser = FixtureBrowser("successfactors")
        w.llm = FakeLLM()
        await w.browser.start()
        try:
            await w.process_one()
            first_pause = db().get(Application, app_id).status
            _approve_all_flagged(
                client,
                app_id,
                {"I certify that the information is true": "true"},
            )
            await w.process_one()
            second_pause = db().get(Application, app_id).status
            client.post(f"/applications/{app_id}/approve")
            await w.process_one()
            return first_pause, second_pause
        finally:
            await w.browser.stop()

    first, second = run(go())
    assert (first, second, db().get(Application, app_id).status) == (
        "NEEDS_REVIEW",
        "AWAITING_APPROVAL",
        "SUBMITTED",
    )


def test_workday_dry_run_fills_nothing(e2e):
    client, db = e2e
    app_id = client.post("/applications/requests", json={"url": WD_URL, "mode": "dry_run"}).json()["id"]

    async def go():
        w = worker_mod.ApplicationWorker()
        w.browser = FixtureBrowser("workday")
        w.llm = FakeLLM()
        await w.browser.start()
        try:
            await w.process_one()
            return await w.browser.context.storage_state()
        finally:
            await w.browser.stop()

    storage = run(go())
    assert db().get(Application, app_id).status == "DRY_RUN_COMPLETE"
    keys = {i["name"] for o in storage["origins"] for i in o["localStorage"]}
    assert "wd:step1" not in keys
    answers = {f["label"]: f["answer"] for f in client.get(f"/applications/{app_id}/fields").json()}
    assert answers["First Name"] == "Casey" and answers["Country"] == "Canada"
