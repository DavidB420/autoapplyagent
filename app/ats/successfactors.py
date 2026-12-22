"""SAP SuccessFactors apply adapter.

SuccessFactors tenants vary considerably, so this adapter deliberately uses the
shared label/input extractor for fields and limits ATS-specific code to
navigation, authentication and safety checks.
"""
import asyncio
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from playwright.async_api import Frame, Page, TimeoutError as PlaywrightTimeoutError

from . import form_extractor
from .base import ApplicationResult, CredentialStore, NeedsHuman, StepResult

BUTTONS = (
    "button:visible, input[type=submit]:visible, input[type=button]:visible, "
    "a[role=button]:visible, a.button:visible"
)
EMAIL_INPUT = "input[type=email]:visible, input[name*='email' i]:visible, input[id*='email' i]:visible"
PASSWORD_INPUT = "input[type=password]:visible"
CAPTCHA = "iframe[src*='captcha' i], iframe[title*='captcha' i], .g-recaptcha, .h-captcha"
ERRORS = (
    "[role=alert]:visible, .alert-danger:visible, .error:visible, "
    ".error-message:visible, .validation-error:visible"
)
NEXT_RE = re.compile(
    r"^(next|continue|save and continue|save & continue|proceed|apply now|"
    r"create (an )?account|create profile|sign in|log in|login)$", re.I
)
SUBMIT_RE = re.compile(
    r"^(submit|submit application|complete application|finish|apply)$", re.I
)
SUBMITTED_RE = re.compile(
    r"thank you for (applying|your application)|application (has been |was )?"
    r"(successfully )?(submitted|received)|you('ve| have) applied", re.I
)
VERIFY_RE = re.compile(
    r"verification code|verify your (email|identity)|activation (email|link)|"
    r"we (have )?sent (you )?(a|an) (code|email)", re.I
)
APPLY_LINK = (
    "a:has-text('Apply now'), button:has-text('Apply now'), "
    "a:has-text('Apply for this job'), button:has-text('Apply for this job')"
)


class SuccessFactorsAdapter:
    name = "successfactors"

    def __init__(self, page: Page, url: str):
        self.page = page
        self.url = url

    def tenant(self) -> str:
        parsed = urlparse(self.url)
        company = parse_qs(parsed.query).get("company", [None])[0]
        if company:
            return company.lower()
        host = parsed.netloc.lower().split(":")[0]
        labels = host.split(".")
        if labels and labels[0] in {"career", "careers", "jobs"} and len(labels) > 1:
            return labels[1]
        return labels[0]

    async def frame(self) -> Frame:
        # RMK pages and older SuccessFactors deployments may place the form in an iframe.
        frames = self.page.frames
        for frame in reversed(frames):
            if await frame.locator("form:visible").count():
                return frame
        return self.page.main_frame

    async def _settle(self) -> None:
        try:
            await self.page.wait_for_load_state("networkidle", timeout=15000)
        except PlaywrightTimeoutError:
            pass
        await asyncio.sleep(0.5)

    async def _buttons(self, frame: Frame) -> list[tuple[str, Any]]:
        result = []
        loc = frame.locator(BUTTONS)
        for i in range(await loc.count()):
            element = loc.nth(i)
            text = (await element.inner_text()).strip() or (
                await element.get_attribute("value") or ""
            ).strip()
            result.append((" ".join(text.split()), element))
        return result

    async def _button(self, frame: Frame, pattern: re.Pattern):
        for text, element in await self._buttons(frame):
            if pattern.match(text):
                return element
        return None

    async def _body_text(self, frame: Frame) -> str:
        try:
            return await frame.locator("body").inner_text()
        except PlaywrightTimeoutError:
            return ""

    async def _on_gate(self, frame: Frame) -> bool:
        if await frame.locator(PASSWORD_INPUT).count():
            return True
        if not await frame.locator(EMAIL_INPUT).count():
            return False
        controls = await frame.locator(
            "input:visible:not([type=hidden]):not([type=submit]):not([type=button]):not([type=checkbox]), "
            "select:visible, textarea:visible"
        ).count()
        return controls <= 2

    async def open(self, url: str) -> None:
        self.url = url
        await self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await self._settle()
        for frame in reversed(self.page.frames):
            apply = frame.locator(APPLY_LINK)
            if await apply.count():
                await apply.first.click()
                await self._settle()
                return

    async def ensure_authenticated(self, store: CredentialStore) -> None:
        frame = await self.frame()
        if not await self._on_gate(frame):
            return
        creds = store.get() or store.create()
        for _ in range(4):
            frame = await self.frame()
            if not await self._on_gate(frame):
                return
            if blocker := await self.detect_blocker():
                raise NeedsHuman(blocker)
            email = frame.locator(EMAIL_INPUT)
            if await email.count():
                await email.first.fill(creds.username)
            passwords = frame.locator(PASSWORD_INPUT)
            for i in range(await passwords.count()):
                await passwords.nth(i).fill(creds.password)
            button = await self._button(frame, NEXT_RE) or await self._button(
                frame, SUBMIT_RE
            )
            if button is None:
                raise NeedsHuman(
                    f"SuccessFactors login page for '{self.tenant()}' has no recognizable action"
                )
            await button.click()
            await self._settle()
            errors = await self._errors(await self.frame())
            if errors:
                raise NeedsHuman(
                    f"SuccessFactors login failed for '{self.tenant()}': {'; '.join(errors)}"
                )
        raise NeedsHuman(
            f"SuccessFactors login for '{self.tenant()}' did not leave the account gate"
        )

    async def section(self) -> str | None:
        frame = await self.frame()
        for selector in ("h1:visible", "h2:visible", "h3:visible", "legend:visible"):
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
        text = await self._body_text(frame)
        if VERIFY_RE.search(text):
            return "Email verification or activation required"
        return None

    async def _errors(self, frame: Frame) -> list[str]:
        values = []
        for value in await frame.locator(ERRORS).all_inner_texts():
            cleaned = " ".join(value.split())
            if cleaned and cleaned not in values:
                values.append(cleaned)
        return values

    async def current_step(self) -> StepResult:
        if await self.detect_blocker():
            return StepResult.NEEDS_HUMAN
        frame = await self.frame()
        if SUBMITTED_RE.search(await self._body_text(frame)) and not await self._button(
            frame, SUBMIT_RE
        ):
            return StepResult.SUBMITTED
        if await self._on_gate(frame):
            return StepResult.NEEDS_HUMAN
        if await self._button(frame, SUBMIT_RE):
            return StepResult.REVIEW_PAGE
        if await self._button(frame, NEXT_RE):
            return StepResult.NEXT_PAGE
        return StepResult.NEEDS_HUMAN

    async def extract_fields(self):
        frame = await self.frame()
        root = "form" if await frame.locator("form:visible").count() == 1 else None
        return await form_extractor.extract_fields(frame, root, await self.section())

    async def fill(self, field, value: Any) -> None:
        await form_extractor.fill_field(await self.frame(), field, value)

    async def advance(self) -> StepResult:
        frame = await self.frame()
        before = await self.section()
        button = await self._button(frame, NEXT_RE)
        if button is None:
            raise NeedsHuman(
                f"No Next/Continue button on SuccessFactors page '{before}'"
            )
        await button.click()
        await self._settle()
        errors = await self._errors(await self.frame())
        if errors:
            raise NeedsHuman(
                f"SuccessFactors rejected page '{before}': {'; '.join(errors)}"
            )
        return await self.current_step()

    async def submit(self) -> ApplicationResult:
        frame = await self.frame()
        button = await self._button(frame, SUBMIT_RE)
        if button is None:
            raise NeedsHuman(
                "Refusing to submit: no Submit button on the SuccessFactors page"
            )
        await button.click()
        await self._settle()
        for _ in range(20):
            if await self.current_step() == StepResult.SUBMITTED:
                return ApplicationResult(
                    True, message="SuccessFactors confirmation page shown"
                )
            await asyncio.sleep(1)
        errors = await self._errors(await self.frame())
        raise NeedsHuman(
            "Clicked Submit but saw no SuccessFactors confirmation"
            + (f": {'; '.join(errors)}" if errors else "; check the portal before retrying")
        )
