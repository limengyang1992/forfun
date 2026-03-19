"""Concurrent PDF downloader with semaphore throttling."""

import asyncio
import logging
from pathlib import Path
from typing import Callable, Optional

import httpx

from base.scraper import browser_headers

logger = logging.getLogger(__name__)


class PDFDownloader:
    """Download multiple PDFs concurrently with a semaphore limit."""

    def __init__(
        self,
        max_concurrent: int = 3,
        proxy: Optional[str] = None,
        timeout: int = 60,
        on_progress: Optional[Callable[[str, bool], None]] = None,
    ):
        self.semaphore = asyncio.Semaphore(max_concurrent)
        self.proxy = proxy
        self.timeout = timeout
        self.on_progress = on_progress

    async def _download_one(self, url: str, dest: Path) -> bool:
        """Download a single PDF, skip if already exists."""
        if dest.exists() and dest.stat().st_size > 0:
            logger.debug("Skip (exists): %s", dest)
            return True

        dest.parent.mkdir(parents=True, exist_ok=True)
        proxies = {"all://": self.proxy} if self.proxy else None

        async with self.semaphore:
            try:
                async with httpx.AsyncClient(
                    headers=browser_headers({"Accept": "application/pdf,*/*"}),
                    follow_redirects=True,
                    timeout=self.timeout,
                    proxies=proxies,
                    http2=True,
                ) as client:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    dest.write_bytes(resp.content)
                    logger.info("✓ PDF: %s → %s", url, dest)
                    if self.on_progress:
                        self.on_progress(url, True)
                    return True
            except Exception as exc:
                logger.error("✗ PDF: %s — %s", url, exc)
                if self.on_progress:
                    self.on_progress(url, False)
                return False

    async def download_all(self, tasks: list[tuple[str, Path]]) -> dict[str, bool]:
        """
        Download all (url, dest_path) pairs concurrently.
        Returns {url: success_bool}.
        """
        coros = [self._download_one(url, dest) for url, dest in tasks]
        results = await asyncio.gather(*coros, return_exceptions=False)
        return {url: ok for (url, _), ok in zip(tasks, results)}
