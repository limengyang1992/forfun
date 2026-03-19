"""
Base scraper with anti-detection features.

Strategy:
  1. Playwright (headless Chromium) as primary engine — passes JS challenges
  2. httpx with browser-like headers as fallback
  3. Polite crawling: random delays, exponential backoff, retry logic
"""

import asyncio
import logging
import random
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Browser-like header pool
# ---------------------------------------------------------------------------
_UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2.1 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:123.0) Gecko/20100101 Firefox/123.0",
]

_SEC_HEADERS_CHROME = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Sec-Ch-Ua": '"Chromium";v="122", "Not(A:Brand";v="24", "Google Chrome";v="122"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "max-age=0",
}


def random_ua() -> str:
    return random.choice(_UA_POOL)


def browser_headers(extra: Optional[dict] = None) -> dict:
    headers = {"User-Agent": random_ua(), **_SEC_HEADERS_CHROME}
    if extra:
        headers.update(extra)
    return headers


# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------
class RateLimiter:
    """Token-bucket style rate limiter with per-domain tracking."""

    def __init__(self, min_delay: float = 1.5, max_delay: float = 4.0):
        self.min_delay = min_delay
        self.max_delay = max_delay
        self._last: dict[str, float] = {}

    async def wait(self, url: str) -> None:
        domain = urlparse(url).netloc
        last = self._last.get(domain, 0)
        elapsed = time.monotonic() - last
        delay = random.uniform(self.min_delay, self.max_delay)
        if elapsed < delay:
            await asyncio.sleep(delay - elapsed)
        self._last[domain] = time.monotonic()


# ---------------------------------------------------------------------------
# Playwright page helper
# ---------------------------------------------------------------------------
async def _scroll_page(page) -> None:
    """Simulate human scrolling to trigger lazy-loaded content."""
    height = await page.evaluate("document.body.scrollHeight")
    for pos in range(0, height, random.randint(300, 600)):
        await page.evaluate(f"window.scrollTo(0, {pos})")
        await asyncio.sleep(random.uniform(0.1, 0.3))


async def fetch_with_playwright(
    url: str,
    *,
    proxy: Optional[str] = None,
    headless: bool = True,
    wait_selector: Optional[str] = None,
    scroll: bool = False,
    timeout: int = 30_000,
) -> str:
    """Fetch a page using Playwright Chromium. Returns page HTML."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise RuntimeError("playwright not installed. Run: pip install playwright && playwright install chromium")

    async with async_playwright() as pw:
        launch_opts = {
            "headless": headless,
            "args": [
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
                "--disable-dev-shm-usage",
                "--window-size=1920,1080",
            ],
        }
        if proxy:
            launch_opts["proxy"] = {"server": proxy}

        browser = await pw.chromium.launch(**launch_opts)
        context = await browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent=random_ua(),
            locale="en-US",
            timezone_id="America/New_York",
            extra_http_headers={
                "Accept-Language": "en-US,en;q=0.9",
            },
        )

        # Mask automation signals
        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
            Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3]});
            Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
            window.chrome = {runtime: {}};
        """)

        page = await context.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)

            # Wait for specific element if requested
            if wait_selector:
                await page.wait_for_selector(wait_selector, timeout=timeout)

            if scroll:
                await _scroll_page(page)

            # Extra pause to let XHR/fetch requests settle
            await asyncio.sleep(random.uniform(1.5, 3.0))
            return await page.content()
        finally:
            await browser.close()


# ---------------------------------------------------------------------------
# httpx fallback fetcher
# ---------------------------------------------------------------------------
class HttpFetcher:
    """Async HTTP fetcher with retry and anti-bot headers."""

    def __init__(
        self,
        proxy: Optional[str] = None,
        timeout: int = 30,
        max_retries: int = 3,
    ):
        self.proxy = proxy
        self.timeout = timeout
        self.max_retries = max_retries
        self._client: Optional[httpx.AsyncClient] = None

    async def __aenter__(self):
        proxies = {"all://": self.proxy} if self.proxy else None
        self._client = httpx.AsyncClient(
            headers=browser_headers(),
            follow_redirects=True,
            timeout=self.timeout,
            proxies=proxies,
            http2=True,
        )
        return self

    async def __aexit__(self, *_):
        if self._client:
            await self._client.aclose()

    async def get(self, url: str, **kwargs) -> httpx.Response:
        """GET with retry on transient errors."""
        headers = browser_headers(kwargs.pop("extra_headers", None))

        @retry(
            retry=retry_if_exception_type((httpx.HTTPStatusError, httpx.TransportError)),
            stop=stop_after_attempt(self.max_retries),
            wait=wait_exponential(multiplier=1, min=2, max=30),
            reraise=True,
        )
        async def _do_get():
            resp = await self._client.get(url, headers=headers, **kwargs)
            if resp.status_code == 429:
                retry_after = int(resp.headers.get("Retry-After", "60"))
                logger.warning("Rate limited. Sleeping %ds", retry_after)
                await asyncio.sleep(retry_after)
                resp.raise_for_status()
            if resp.status_code >= 500:
                resp.raise_for_status()
            return resp

        return await _do_get()


# ---------------------------------------------------------------------------
# Base scraper class
# ---------------------------------------------------------------------------
class BaseScraper(ABC):
    """Abstract base class for site-specific scrapers."""

    def __init__(self, config: dict):
        self.cfg = config
        self.rate = RateLimiter(
            min_delay=config.get("anti_detection", {}).get("min_delay", 1.5),
            max_delay=config.get("anti_detection", {}).get("max_delay", 4.0),
        )
        self.use_playwright = config.get("anti_detection", {}).get("use_playwright", True)
        self.headless = config.get("anti_detection", {}).get("headless", True)
        self.proxy = config.get("proxy", {}).get("url") or None
        self.timeout = config.get("general", {}).get("timeout", 30)
        self.max_retries = config.get("anti_detection", {}).get("max_retries", 3)
        self.output_dir = Path(config.get("general", {}).get("output_dir", "./output"))

    async def _fetch_html(self, url: str, wait_selector: Optional[str] = None, scroll: bool = False) -> str:
        """Fetch page HTML, using Playwright if available, else httpx."""
        await self.rate.wait(url)
        if self.use_playwright:
            try:
                return await fetch_with_playwright(
                    url,
                    proxy=self.proxy,
                    headless=self.headless,
                    wait_selector=wait_selector,
                    scroll=scroll,
                    timeout=self.timeout * 1000,
                )
            except RuntimeError:
                logger.warning("Playwright unavailable, falling back to httpx")
                self.use_playwright = False

        async with HttpFetcher(
            proxy=self.proxy,
            timeout=self.timeout,
            max_retries=self.max_retries,
        ) as fetcher:
            resp = await fetcher.get(url)
            resp.raise_for_status()
            return resp.text

    async def _download_binary(self, url: str, dest: Path) -> bool:
        """Download a binary file (e.g. PDF) to disk."""
        await self.rate.wait(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            async with HttpFetcher(
                proxy=self.proxy,
                timeout=self.timeout * 2,
                max_retries=self.max_retries,
            ) as fetcher:
                resp = await fetcher.get(url)
                resp.raise_for_status()
                dest.write_bytes(resp.content)
                logger.info("Downloaded %s → %s", url, dest)
                return True
        except Exception as exc:
            logger.error("Failed to download %s: %s", url, exc)
            return False

    @abstractmethod
    async def scrape_products(self) -> list[dict]:
        """Return list of product dicts with at minimum: name, part_number, url."""

    @abstractmethod
    async def scrape_pdfs(self, product: dict) -> list[dict]:
        """Return list of PDF dicts for a product: {title, url, local_path}."""

    async def run(self) -> dict:
        """Full pipeline: scrape products → scrape PDFs → download."""
        raise NotImplementedError
