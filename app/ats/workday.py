"""Workday (*.myworkdayjobs.com, *.myworkdaysite.com) apply adapter.

Selectors are data-automation-id attributes, which are stable across tenants
(CSS classes are not). Flow: job page -> Apply -> Autofill with Resume / Apply
Manually -> sign in or create account -> wizard (My Information, My Experience,
Application Questions, Voluntary Disclosures, Self Identify, Review).

Anything unexpected raises NeedsHuman rather than guessing.
"""
import asyncio
import re
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError

from . import form_extractor
from .base import (ApplicationResult, CredentialStore, FieldType, FormField,
                   NeedsHuman, StepResult)

A = "[data-automation-id='{}']"
APPLY_BUTTON = A.format("adventureButton")
APPLY_MANUALLY = A.format("applyManually")
AUTOFILL_RESUME = A.format("autofillWithResume")
PROGRESS_BAR = A.format("progressBar")
ACTIVE_STEP = A.format("progressBarActiveStep")
NEXT_BUTTON = A.format("bottom-navigation-next-button")
ERROR_MESSAGES = f"{A.format('errorMessage')}, {A.format('errorBanner')} li, {A.format('inputAlert')}"
SIGN_IN_PAGE = f"{A.format('signInContent')}, {A.format('signInFormo')}, {A.format('signInSubmitButton')}"
CREATE_ACCOUNT_PAGE = f"{A.format('createAccountPage')}, {A.format('createAccountSubmitButton')}"
CREATE_ACCOUNT_LINK = A.format("createAccountLink")
SIGN_IN_LINK = A.format("signInLink")
EMAIL = f"input{A.format('email')}"
PASSWORD = f"input{A.format('password')}"
VERIFY_PASSWORD = f"input{A.format('verifyPassword')}"
CREATE_ACCOUNT_CHECKBOX = f"input{A.format('createAccountCheckbox')}"
SIGN_IN_SUBMIT = A.format("signInSubmitButton")
CREATE_ACCOUNT_SUBMIT = A.format("createAccountSubmitButton")
CLICK_FILTER = A.format("click_filter")  # transparent overlay that intercepts clicks on Workday buttons
PROMPT_OPTION = f"{A.format('promptOption')}, [role='option']"
FORM_ROOT = "[data-automation-id='applyFlowPage'], main, body"
# "My Experience" repeating sections; entries inside are [data-automation-id=workExperience-N].
REPEATING_SECTIONS = {
    "workExperience": "[data-automation-id='workExperienceSection']",
    "education": "[data-automation-id='educationSection']",
}
ADD_ENTRY_BUTTON = ("button[data-automation-id='Add'], button[data-automation-id='Add Another'], "
                    "button[aria-label^='Add' i]")
MAX_ENTRIES = 10

CAPTCHA = "iframe[src*='captcha'], iframe[title*='captcha' i], .g-recaptcha, .h-captcha, [data-automation-id*='captcha' i]"
SUBMITTED_TEXT = re.compile(r"application (was |has been )?(successfully )?submitted|thank you for applying|"
                            r"you('ve| have) (successfully )?applied|congratulations", re.I)
VERIFY_TEXT = re.compile(r"verify your (email|account)|verification (email|link|code)|check your email", re.I)
MFA_TEXT = re.compile(r"(one[- ]time|security|verification) (passcode|code)|two[- ]factor|multi[- ]factor", re.I)


class WorkdayAdapter:
    name = "workday"

    def __init__(self, page: Page, url: str, use_resume_autofill: bool = True):
        self.page = page
        self.url = url
        self.use_resume_autofill = use_resume_autofill
        # Workday splits dates into month/day/year inputs; maps the merged field id to its parts.
        self._date_parts: dict[str, list[str]] = {}
        self._listbox_ids: set[str] = set()
        self._typeahead_ids: set[str] = set()

    # ---- identity -------------------------------------------------------
    def tenant(self) -> str:
        parsed = urlparse(self.url)
        host = parsed.netloc.lower()
        if "myworkdaysite.com" in host:
            # https://wd3.myworkdaysite.com/[locale/]recruiting/{tenant}/{site}/...
            parts = [p for p in parsed.path.split("/") if p]
            if "recruiting" in parts and parts.index("recruiting") + 1 < len(parts):
                return parts[parts.index("recruiting") + 1].lower()
        return host.split(".")[0]

    # ---- navigation -----------------------------------------------------
    async def _settle(self, timeout: int = 15000):
        try:
            await self.page.wait_for_load_state("networkidle", timeout=timeout)
        except PlaywrightTimeoutError:
            pass  # Workday keeps long-polling; fall back to a short pause
        await asyncio.sleep(0.5)

    async def _visible(self, selector: str) -> bool:
        loc = self.page.locator(selector)
        try:
            return await loc.count() > 0 and await loc.first.is_visible()
        except PlaywrightTimeoutError:
            return False

    async def _click(self, selector: str):
        """Click a Workday button, working around the click_filter overlay."""
        loc = self.page.locator(selector).first
        try:
            await loc.click(timeout=5000)
        except PlaywrightTimeoutError:
            await loc.click(force=True, timeout=5000)

    async def open(self, url: str) -> None:
        self.url = url
        await self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await self._settle()
        if urlparse(self.page.url).path.rstrip("/").split("/")[-1] not in {"apply", "applyManually", "autofillWithResume"}:
            if not await self._visible(APPLY_BUTTON):
                if await self._visible(PROGRESS_BAR) or await self._visible(SIGN_IN_PAGE):
                    return
                raise NeedsHuman("Workday job page has no Apply button (posting closed, or already applied?)")
            await self._click(APPLY_BUTTON)
            await self._settle()
        # Modal: "Autofill with Resume" / "Apply Manually" / "Use My Last Application".
        choice = AUTOFILL_RESUME if self.use_resume_autofill else APPLY_MANUALLY
        if await self._visible(choice):
            await self._click(choice)
            await self._settle()
        elif await self._visible(APPLY_MANUALLY):
            await self._click(APPLY_MANUALLY)
            await self._settle()

    async def ensure_authenticated(self, store: CredentialStore) -> None:
        if await self._visible(PROGRESS_BAR):
            return  # saved session cookie already signed us in
        on_sign_in = await self._visible(SIGN_IN_PAGE)
        on_create = await self._visible(CREATE_ACCOUNT_PAGE)
        if not on_sign_in and not on_create:
            if await self._visible(SIGN_IN_LINK):
                await self._click(SIGN_IN_LINK)
                await self._settle()
                on_sign_in = await self._visible(SIGN_IN_PAGE)
            if not on_sign_in:
                raise NeedsHuman(await self._blocker_or("Workday page is neither the application wizard nor a sign-in page"))

        creds = store.get()
        if creds:
            if on_create and await self._visible(SIGN_IN_LINK):
                await self._click(SIGN_IN_LINK)
                await self._settle()
            await self.page.locator(EMAIL).first.fill(creds.username)
            await self.page.locator(PASSWORD).first.fill(creds.password)
            await self._click(SIGN_IN_SUBMIT)
            action = "sign-in"
        else:
            if not on_create:
                if not await self._visible(CREATE_ACCOUNT_LINK):
                    raise NeedsHuman(f"No stored credentials for Workday tenant '{self.tenant()}' and no "
                                     "Create Account link; add credentials with PUT /credentials/workday/{tenant}")
                await self._click(CREATE_ACCOUNT_LINK)
                await self._settle()
            creds = store.create()  # persisted before submitting, so a crash never loses the password
            await self.page.locator(EMAIL).first.fill(creds.username)
            await self.page.locator(PASSWORD).first.fill(creds.password)
            if await self._visible(VERIFY_PASSWORD):
                await self.page.locator(VERIFY_PASSWORD).first.fill(creds.password)
            if await self._visible(CREATE_ACCOUNT_CHECKBOX):
                await self.page.locator(CREATE_ACCOUNT_CHECKBOX).first.check()
            await self._click(CREATE_ACCOUNT_SUBMIT)
            action = "account creation"

        await self._settle()
        try:
            await self.page.locator(PROGRESS_BAR).first.wait_for(state="visible", timeout=20000)
            return
        except PlaywrightTimeoutError:
            pass
        errors = await self._error_texts()
        if errors:
            raise NeedsHuman(f"Workday {action} failed for tenant '{self.tenant()}': {'; '.join(errors)}")
        raise NeedsHuman(await self._blocker_or(f"Workday {action} did not reach the application wizard"))

    async def section(self) -> str | None:
        loc = self.page.locator(ACTIVE_STEP)
        if await loc.count():
            # e.g. "current step 2 of 6\nMy Information" - the labels are inline, so there
            # may be no newline between the counter and the step name.
            text = re.sub(r"(current )?step \d+ of \d+", "\n", await loc.first.inner_text(), flags=re.I)
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if lines:
                return lines[-1]
        heading = self.page.locator("[data-automation-id='applyFlowPage'] h2, h2").first
        return (await heading.inner_text()).strip() if await heading.count() else None

    async def current_step(self) -> StepResult:
        if await self.detect_blocker():
            return StepResult.NEEDS_HUMAN
        body = await self.page.locator("body").inner_text()
        if SUBMITTED_TEXT.search(body) and not await self._visible(NEXT_BUTTON):
            return StepResult.SUBMITTED
        if not await self._visible(PROGRESS_BAR):
            return StepResult.NEEDS_HUMAN
        section = (await self.section() or "").lower()
        button = (await self.page.locator(NEXT_BUTTON).first.inner_text()).strip().lower() \
            if await self._visible(NEXT_BUTTON) else ""
        if section == "review" or button == "submit":
            return StepResult.REVIEW_PAGE
        return StepResult.NEXT_PAGE

    async def detect_blocker(self) -> str | None:
        if await self.page.locator(CAPTCHA).count():
            return "CAPTCHA shown"
        body = await self.page.locator("body").inner_text()
        if VERIFY_TEXT.search(body) and not await self._visible(PROGRESS_BAR):
            return "Email verification required"
        if MFA_TEXT.search(body) and not await self._visible(PROGRESS_BAR):
            return "Verification code / MFA required"
        return None

    async def _blocker_or(self, fallback: str) -> str:
        return await self.detect_blocker() or fallback

    async def _error_texts(self) -> list[str]:
        loc = self.page.locator(ERROR_MESSAGES)
        texts = []
        for i in range(await loc.count()):
            item = loc.nth(i)
            if await item.is_visible():
                text = " ".join((await item.inner_text()).split())
                if text and text not in texts:
                    texts.append(text)
        return texts

    # ---- fields ---------------------------------------------------------
    async def extract_fields(self) -> list[FormField]:
        section = await self.section()
        root = None
        for candidate in FORM_ROOT.split(", "):
            if await self.page.locator(candidate).count():
                root = candidate
                break
        fields = await form_extractor.extract_fields(self.page, root, section)
        self._listbox_ids = set(await self.page.evaluate(
            "() => Array.from(document.querySelectorAll('button[aria-haspopup=listbox][data-aa-key]'))"
            ".map(e => e.getAttribute('data-aa-key'))"))
        self._typeahead_ids = set(await self.page.evaluate(
            "() => Array.from(document.querySelectorAll("
            "'[data-aa-key][data-uxi-widget-type=selectinput], "
            "[data-automation-id=multiselectInputContainer] input[data-aa-key]'))"
            ".map(e => e.getAttribute('data-aa-key'))"))
        fields = self._merge_date_parts(fields)
        for f in fields:
            if f.id in self._typeahead_ids:
                f.type = FieldType.MULTISELECT if "multiselect" in f.id.lower() else FieldType.SELECT
            if f.id in self._listbox_ids and f.current_value and re.match(r"^select one$", f.current_value, re.I):
                f.current_value = None
            if f.id in self._listbox_ids and f.options is None:
                f.options = await self._listbox_options(f.id)
        return fields

    def _merge_date_parts(self, fields: list[FormField]) -> list[FormField]:
        self._date_parts = {}
        merged: list[FormField] = []
        current: FormField | None = None
        for f in fields:
            part = re.search(r"dateSection(Month|Day|Year)", f.id)
            if not part:
                merged.append(f)
                current = None
                continue
            kind = part.group(1)
            if current is None or any(f"dateSection{kind}" in p for p in self._date_parts[current.id]):
                current = FormField(id=f.id, label=f.label, type=FieldType.DATE, required=f.required,
                                    section=f.section, current_value=None, group=f.group)
                self._date_parts[current.id] = []
                merged.append(current)
            self._date_parts[current.id].append(f.id)
            if f.current_value:
                current.current_value = "/".join(filter(None, [current.current_value, f.current_value]))
        return merged

    async def _listbox_options(self, field_id: str) -> list[str] | None:
        button = self.page.locator(f'[data-aa-key="{field_id}"]').first
        try:
            await button.click(timeout=5000)
            listbox = self.page.locator("[role='listbox']:visible").last
            await listbox.wait_for(state="visible", timeout=5000)
            options = [" ".join(t.split()) for t in await listbox.locator(PROMPT_OPTION).all_inner_texts()]
        except PlaywrightTimeoutError:
            options = None
        finally:
            await self.page.keyboard.press("Escape")
        return [o for o in options if o] if options else None

    async def fill(self, field: FormField, value: Any) -> None:
        loc = self.page.locator(f'[data-aa-key="{field.id}"]').first
        if field.id in self._date_parts:
            await self._fill_date(field, value)
        elif field.id in self._listbox_ids:
            await loc.click()
            listbox = self.page.locator("[role='listbox']:visible").last
            await listbox.wait_for(state="visible", timeout=5000)
            options = [" ".join(t.split()) for t in await listbox.locator(PROMPT_OPTION).all_inner_texts()]
            choice = form_extractor.match_option(value, options)
            if choice is None:
                await self.page.keyboard.press("Escape")
                raise ValueError(f"{value!r} is not one of the options for {field.label!r}")
            await listbox.locator(PROMPT_OPTION).nth(options.index(choice)).click()
        elif field.id in self._typeahead_ids:
            values = value if isinstance(value, list) else [v.strip() for v in str(value).split(";") if v.strip()]
            for v in values:
                await loc.fill(v)
                await loc.press("Enter")
                await asyncio.sleep(1)
                options_loc = self.page.locator(f"{A.format('promptOption')}:visible")
                texts = [" ".join(t.split()) for t in await options_loc.all_inner_texts()]
                choice = form_extractor.match_option(v, texts)
                if choice is None:
                    raise ValueError(f"No search result matching {v!r} for {field.label!r}")
                await options_loc.nth(texts.index(choice)).click()
        else:
            await form_extractor.fill_field(self.page, field, value)

    async def _fill_date(self, field: FormField, value: Any) -> None:
        text = str(value).strip()
        m = (re.match(r"^(?P<y>\d{4})-(?P<m>\d{1,2})(-(?P<d>\d{1,2}))?$", text)
             or re.match(r"^(?P<m>\d{1,2})/((?P<d>\d{1,2})/)?(?P<y>\d{4})$", text)
             or re.match(r"^(?P<y>\d{4})$", text))
        if not m:
            raise ValueError(f"Cannot read {value!r} as a date for {field.label!r} (use YYYY-MM or MM/YYYY)")
        parts = m.groupdict()
        for part_id in self._date_parts[field.id]:
            kind = re.search(r"dateSection(Month|Day|Year)", part_id).group(1)
            v = {"Month": parts.get("m"), "Day": parts.get("d"), "Year": parts.get("y")}[kind]
            if not v:
                continue
            loc = self.page.locator(f'[data-aa-key="{part_id}"]').first
            await loc.click()
            await loc.press_sequentially(v.zfill(2) if kind != "Year" else v)

    # ---- repeating groups -------------------------------------------------
    async def _entry_count(self, kind: str) -> int:
        return await self.page.evaluate(
            "(kind) => Array.from(document.querySelectorAll('[data-automation-id]'))"
            ".filter(e => new RegExp('^' + kind + '-\\\\d+$').test(e.getAttribute('data-automation-id'))).length",
            kind)

    async def add_entries(self, wanted: dict[str, int]) -> dict[str, int]:
        """Click "Add" in the Work Experience / Education sections until the form has
        `wanted[kind]` entries. Existing entries (e.g. from resume autofill) are kept and
        counted, so this is safe to call again on the same page. Returns entries added."""
        added = {}
        for kind, count in wanted.items():
            section = self.page.locator(REPEATING_SECTIONS.get(kind, "_none_"))
            if not await section.count() or not await section.first.is_visible():
                continue
            target = min(count, MAX_ENTRIES)
            existing = await self._entry_count(kind)
            added[kind] = 0
            while existing < target:
                button = section.first.locator(ADD_ENTRY_BUTTON)
                if not await button.count():
                    raise NeedsHuman(f"No Add button in the Workday {kind} section")
                await button.last.click()
                for _ in range(20):
                    if await self._entry_count(kind) > existing:
                        break
                    await asyncio.sleep(0.25)
                else:
                    raise NeedsHuman(f"Clicking Add in the Workday {kind} section did not add an entry")
                existing += 1
                added[kind] += 1
        return added

    # ---- progression ----------------------------------------------------
    async def advance(self) -> StepResult:
        before = await self.section()
        if not await self._visible(NEXT_BUTTON):
            raise NeedsHuman(f"No Save and Continue button on Workday step '{before}'")
        await self._click(NEXT_BUTTON)
        await self._settle()
        errors = await self._error_texts()
        if errors:
            raise NeedsHuman(f"Workday rejected step '{before}': {'; '.join(errors)}")
        if await self.section() == before and await self.current_step() == StepResult.NEXT_PAGE:
            raise NeedsHuman(f"Workday stayed on step '{before}' after Save and Continue")
        return await self.current_step()

    async def submit(self) -> ApplicationResult:
        if await self.current_step() != StepResult.REVIEW_PAGE:
            raise NeedsHuman("Refusing to submit: Workday is not on the Review step")
        await self._click(NEXT_BUTTON)
        await self._settle()
        for _ in range(20):
            if await self.current_step() == StepResult.SUBMITTED:
                return ApplicationResult(True, message="Workday confirmation page shown")
            await asyncio.sleep(1)
        errors = await self._error_texts()
        raise NeedsHuman("Clicked Submit but saw no Workday confirmation"
                         + (f": {'; '.join(errors)}" if errors else "; check the tenant's candidate home before retrying"))
