"""iCIMS (*.icims.com) apply adapter.

iCIMS portals render the job and the application inside
`#icims_content_iframe`, and every customer configures different fields, so
this adapter relies on the generic label -> input extractor and only handles
navigation and the email/password gate. Typical flow: email gate -> resume
upload -> profile pages -> screening questions -> EEO -> e-signature + Submit.
"""
import asyncio
import re
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import Frame, Page, TimeoutError as PlaywrightTimeoutError

from . import form_extractor
from .base import ApplicationResult, CredentialStore, FieldType, FormField, NeedsHuman, StepResult

IFRAME = "#icims_content_iframe"
APPLY_LINK = ("a.iCIMS_ApplyOnlineButton, a[title*='Apply' i][href*='login'], "
              "a[href*='/login']:has-text('Apply'), a:has-text('Apply for this job')")
EMAIL_INPUT = "input[type=email]:visible, input#email:visible, input[name*='email' i]:visible, input[name='loginName']:visible"
PASSWORD_INPUT = "input[type=password]:visible"
BUTTONS = "button:visible, input[type=submit]:visible, input[type=button]:visible, a.iCIMS_PrimaryButton:visible"
ERRORS = ".iCIMS_Error:visible, .iCIMS_ErrorMessage:visible, [role=alert]:visible, .error:visible, .errorMessage:visible"
CAPTCHA = "iframe[src*='captcha'], iframe[title*='captcha' i], .g-recaptcha, .h-captcha"

NEXT_RE = re.compile(r"^(next|continue|save (and|&) continue|save & next|proceed|login|log in|sign in)$", re.I)
SUBMIT_RE = re.compile(r"^(submit|submit application|submit my application|finish|complete application)$", re.I)
SUBMITTED_RE = re.compile(r"thank you for (applying|your (application|interest))|application (has been |was )?"
                          r"(successfully )?(submitted|received)|you('ve| have) applied", re.I)
# Repeating sections, found by heading. Group names match Workday's so the resolver's
# work-history / education mapping applies unchanged.
SECTION_PATTERNS = {
    "workExperience": r"^(work experience|work history|employment( history)?|professional experience|"
                      r"previous employment|experience)\b",
    "education": r"^(education|educational (background|history)|academic (background|history))\b",
}
ADD_RE = re.compile(r"^\+?\s*add( another| more| new)?( (work )?(experience|employment|employer|position|job|"
                    r"education|school|degree|entry))?$", re.I)
MAX_ENTRIES = 10
VERIFY_RE = re.compile(r"verification code|verify your (email|identity)|we (have )?sent (you )?(a|an) (code|email)", re.I)


class ICIMSAdapter:
    name = "icims"

    def __init__(self, page: Page, url: str):
        self.page = page
        self.url = url

    def tenant(self) -> str:
        host = urlparse(self.url).netloc.lower()
        return host.removesuffix(".icims.com")

    async def frame(self) -> Frame:
        handle = await self.page.query_selector(IFRAME)
        if handle:
            frame = await handle.content_frame()
            if frame:
                return frame
        return self.page.main_frame

    async def _settle(self):
        try:
            await self.page.wait_for_load_state("networkidle", timeout=15000)
        except PlaywrightTimeoutError:
            pass
        await asyncio.sleep(0.5)

    async def _buttons(self, frame: Frame) -> list[tuple[str, Any]]:
        loc = frame.locator(BUTTONS)
        out = []
        for i in range(await loc.count()):
            el = loc.nth(i)
            text = (await el.inner_text()).strip() or (await el.get_attribute("value") or "").strip()
            out.append((" ".join(text.split()), el))
        return out

    async def _button(self, frame: Frame, pattern: re.Pattern):
        for text, el in await self._buttons(frame):
            if pattern.match(text):
                return el
        return None

    async def _body_text(self, frame: Frame) -> str:
        try:
            return await frame.locator("body").inner_text()
        except PlaywrightTimeoutError:
            return ""

    async def open(self, url: str) -> None:
        self.url = url
        await self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await self._settle()
        frame = await self.frame()
        apply = frame.locator(APPLY_LINK)
        if await apply.count():
            await apply.first.click()
            await self._settle()

    async def _on_gate(self, frame: Frame) -> bool:
        """Login gate = a password box, or an email box that is (nearly) alone on the page.

        Profile pages also ask for email, so an email box among many fields is not a gate.
        """
        if await frame.locator(PASSWORD_INPUT).count():
            return True
        if not await frame.locator(EMAIL_INPUT).count():
            return False
        visible_inputs = await frame.locator(
            "input:visible:not([type=hidden]):not([type=submit]):not([type=button]):not([type=checkbox]), "
            "select:visible, textarea:visible").count()
        return visible_inputs <= 2

    async def ensure_authenticated(self, store: CredentialStore) -> None:
        frame = await self.frame()
        if not await self._on_gate(frame):
            return
        creds = store.get() or store.create()
        for _ in range(3):  # email page, then password/create-profile page
            frame = await self.frame()
            if not await self._on_gate(frame):
                return
            if blocker := await self.detect_blocker():
                raise NeedsHuman(blocker)
            email = frame.locator(EMAIL_INPUT)
            if await email.count():
                await email.first.fill(creds.username)
            passwords = frame.locator(PASSWORD_INPUT)
            for i in range(await passwords.count()):  # password, and confirm password on profile creation
                await passwords.nth(i).fill(creds.password)
            button = await self._button(frame, NEXT_RE) or await self._button(frame, SUBMIT_RE)
            if button is None:
                raise NeedsHuman(f"iCIMS login page for '{self.tenant()}' has no recognisable Next/Login button")
            await button.click()
            await self._settle()
            frame = await self.frame()
            errors = await self._errors(frame)
            if errors:
                raise NeedsHuman(f"iCIMS login failed for '{self.tenant()}': {'; '.join(errors)}")
        raise NeedsHuman(f"iCIMS login for '{self.tenant()}' did not get past the email/password gate")

    async def section(self) -> str | None:
        frame = await self.frame()
        for selector in (".iCIMS_Header:visible", "h1:visible", "h2:visible", "legend:visible"):
            loc = frame.locator(selector)
            if await loc.count():
                text = " ".join((await loc.first.inner_text()).split())
                if text:
                    return text[:200]
        return None

    async def detect_blocker(self) -> str | None:
        frame = await self.frame()
        if await self.page.locator(CAPTCHA).count() or await frame.locator(CAPTCHA).count():
            return "CAPTCHA shown"
        if VERIFY_RE.search(await self._body_text(frame)):
            return "Email verification code required"
        return None

    async def _errors(self, frame: Frame) -> list[str]:
        texts = []
        for t in await frame.locator(ERRORS).all_inner_texts():
            t = " ".join(t.split())
            if t and t not in texts:
                texts.append(t)
        return texts

    async def current_step(self) -> StepResult:
        if await self.detect_blocker():
            return StepResult.NEEDS_HUMAN
        frame = await self.frame()
        if SUBMITTED_RE.search(await self._body_text(frame)) and not await self._button(frame, SUBMIT_RE):
            return StepResult.SUBMITTED
        if await self._on_gate(frame):
            return StepResult.NEEDS_HUMAN
        if await self._button(frame, SUBMIT_RE):
            return StepResult.REVIEW_PAGE  # final page; may still carry e-signature fields
        if await self._button(frame, NEXT_RE):
            return StepResult.NEXT_PAGE
        return StepResult.NEEDS_HUMAN

    async def extract_fields(self) -> list[FormField]:
        fields, _ = await self._extract_with_sections()
        return fields

    async def _extract_with_sections(self) -> tuple[list[FormField], dict[str, int]]:
        """Fields with work-history / education entries grouped, plus entries per section present."""
        frame = await self.frame()
        root = "form" if await frame.locator("form").count() == 1 else None
        fields = await form_extractor.extract_fields(frame, root, await self.section())
        kinds = await form_extractor.mark_sections(frame, SECTION_PATTERNS)
        counts = form_extractor.group_by_recurrence(fields, kinds)
        for kind in SECTION_PATTERNS:  # a section with only an Add button has 0 entries
            if kind not in counts and await frame.locator(f'[data-aa-section="{kind}"]').count():
                counts[kind] = 0
        return fields, counts

    async def add_entries(self, wanted: dict[str, int]) -> dict[str, int]:
        """Click the section's Add button until it has `wanted[kind]` entries. Existing entries
        are kept and counted, so calling it again on the same page adds nothing."""
        _, counts = await self._extract_with_sections()
        added = {}
        for kind, want in wanted.items():
            if kind not in counts:
                continue
            added[kind] = 0
            while counts[kind] < min(want, MAX_ENTRIES):
                frame = await self.frame()
                button = await self._section_add_button(frame, kind)
                if button is None:
                    raise NeedsHuman(f"No Add button in the iCIMS {kind} section")
                before = counts[kind]
                await button.click()
                await self._settle()
                for _ in range(20):
                    _, counts = await self._extract_with_sections()
                    if counts.get(kind, 0) > before:
                        break
                    await asyncio.sleep(0.25)
                else:
                    raise NeedsHuman(f"Clicking Add in the iCIMS {kind} section did not add an entry")
                added[kind] += 1
        return added

    async def _section_add_button(self, frame: Frame, kind: str):
        loc = frame.locator(f'[data-aa-section="{kind}"]').first.locator(
            "button:visible, a:visible, input[type=button]:visible, input[type=submit]:visible")
        for i in range(await loc.count()):
            el = loc.nth(i)
            text = " ".join(((await el.inner_text()).strip() or (await el.get_attribute("value") or "")).split())
            if ADD_RE.match(text):
                return el
        return None

    async def fill(self, field: FormField, value: Any) -> None:
        frame = await self.frame()
        if field.group and isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}", value):
            value = await self._format_month(frame, field, value)
        await form_extractor.fill_field(frame, field, value)

    @staticmethod
    async def _format_month(frame: Frame, field: FormField, value: str) -> str:
        """Profile dates are YYYY-MM; write them the way the input asks (default MM/YYYY)."""
        year, month = value[:4], value[5:]
        if field.type == FieldType.DATE:
            return f"{value}-01"  # native <input type=date>
        placeholder = (await frame.locator(f'[data-aa-key="{field.id}"]').first.get_attribute("placeholder") or "").lower()
        if "yyyy-mm" in placeholder:
            return value
        if "dd" in placeholder:
            return f"{month}/01/{year}"
        return f"{month}/{year}"

    async def advance(self) -> StepResult:
        frame = await self.frame()
        before = await self.section()
        button = await self._button(frame, NEXT_RE)
        if button is None:
            raise NeedsHuman(f"No Next/Continue button on iCIMS page '{before}'")
        await button.click()
        await self._settle()
        frame = await self.frame()
        errors = await self._errors(frame)
        if errors:
            raise NeedsHuman(f"iCIMS rejected page '{before}': {'; '.join(errors)}")
        return await self.current_step()

    async def submit(self) -> ApplicationResult:
        frame = await self.frame()
        button = await self._button(frame, SUBMIT_RE)
        if button is None:
            raise NeedsHuman("Refusing to submit: no Submit button on the iCIMS page")
        await button.click()
        await self._settle()
        for _ in range(20):
            if await self.current_step() == StepResult.SUBMITTED:
                return ApplicationResult(True, message="iCIMS confirmation page shown")
            await asyncio.sleep(1)
        errors = await self._errors(await self.frame())
        raise NeedsHuman("Clicked Submit but saw no iCIMS confirmation"
                         + (f": {'; '.join(errors)}" if errors else "; check the portal before retrying"))
