from pathlib import Path
from playwright.async_api import BrowserContext, Page, Playwright, async_playwright
from ..config import settings

class BrowserWorker:
    def __init__(self):
        self._playwright: Playwright | None = None
        self.context: BrowserContext | None = None
        self._active_page: Page | None = None

    async def start(self):
        if self.context:
            return
        self._playwright = await async_playwright().start()
        profile = Path("./browser-profile")
        profile.mkdir(parents=True, exist_ok=True)
        self.context = await self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            headless=settings.browser_headless,
            args=["--disable-dev-shm-usage"],
        )
        # A persistent Chromium profile can restore pages after an unclean exit.
        # This agent deliberately owns exactly one visible automation page.
        for page in self.context.pages:
            await page.close()

    async def stop(self):
        if self.context:
            await self.context.close()
        if self._playwright:
            await self._playwright.stop()
        self.context = None
        self._playwright = None
        self._active_page = None

    async def new_page(self) -> Page:
        if not self.context:
            raise RuntimeError("Browser worker is not started")
        if self._active_page and not self._active_page.is_closed():
            raise RuntimeError("An application page is already active")
        # Also close any page not created through this wrapper (for example a
        # popup that an ATS opened) before assigning the sole active page.
        for page in self.context.pages:
            await page.close()
        self._active_page = await self.context.new_page()
        return self._active_page

    async def open(self, url: str):
        page = await self.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        return page
