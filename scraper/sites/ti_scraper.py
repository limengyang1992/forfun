"""
Texas Instruments (www.ti.com) scraper.

Architecture
------------
TI uses a combination of server-side rendered HTML and React-powered
parametric search tables. The scraper follows this flow:

  1. Load each product-category overview page via Playwright.
  2. Parse the category navigation to discover sub-category links.
  3. For each sub-category, parse the product listing table (or load
     additional pages through TI's internal REST API).
  4. Visit each product page and extract:
       - Part number, description, category
       - Datasheet PDF link  (ti.com/lit/ds/symlink/<part>.pdf)
       - User guide, application note, EVM guide, etc.
  5. Download all discovered PDFs.

TI's internal API endpoints (discovered via browser DevTools):
  - Product search  : GET /en-us/products.html?keyMatch=<part>
  - Product detail  : GET /product/<PART_NUMBER>
  - PDF direct URL  : https://www.ti.com/lit/ds/symlink/<partnumber>.pdf
  - Lit redirect    : https://www.ti.com/lit/<type>/symlink/<partnumber>.pdf
"""

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse, urlencode, parse_qs

from bs4 import BeautifulSoup

from base.scraper import BaseScraper
from utils.downloader import PDFDownloader
from utils.storage import save_json, save_csv

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Selectors & patterns (update if TI changes their HTML structure)
# ---------------------------------------------------------------------------
# Product link pattern on category pages
_PRODUCT_LINK_RE = re.compile(r"/product/([A-Z0-9\-]+)$", re.IGNORECASE)

# PDF URL patterns on product pages
_PDF_URL_RE = re.compile(
    r"https?://www\.ti\.com/lit/[a-z]+/(?:symlink/)?[\w\-]+\.pdf",
    re.IGNORECASE,
)

# TI's parametric table uses this data attribute for product rows
_PARAM_TABLE_SELECTOR = "table.results tbody tr, div[data-part-number], li[data-part-number]"

# Sub-nav links on category overview pages
_SUBNAV_SELECTOR = "a[href*='/products/'], a[href*='/overview.html'], nav.subnav a"


class TIScraper(BaseScraper):
    """Scraper for www.ti.com."""

    def __init__(self, config: dict):
        super().__init__(config)
        self.ti_cfg = config.get("ti", {})
        self.base_url = self.ti_cfg.get("base_url", "https://www.ti.com")
        self.category_urls: list[str] = self.ti_cfg.get("category_urls", [])
        self.max_products: int = self.ti_cfg.get("max_products", 0)
        self.output_subdir = self.output_dir / self.ti_cfg.get("output_subdir", "ti")
        self.output_subdir.mkdir(parents=True, exist_ok=True)
        self._seen_parts: set[str] = set()

    # -----------------------------------------------------------------------
    # Internal helpers
    # -----------------------------------------------------------------------

    def _abs(self, href: str) -> str:
        """Make a relative URL absolute."""
        if href.startswith("http"):
            return href
        return urljoin(self.base_url, href)

    def _part_from_url(self, url: str) -> Optional[str]:
        m = _PRODUCT_LINK_RE.search(urlparse(url).path)
        return m.group(1).upper() if m else None

    def _parse_products_from_html(self, html: str, source_url: str) -> list[dict]:
        """
        Parse product entries from a TI category/search results page.
        TI renders products as:
          - <a href="/product/PARTNO"> tags in listing tables
          - JSON blobs embedded in <script> tags
          - Parametric search tables with data-* attributes
        """
        soup = BeautifulSoup(html, "lxml")
        products = []

        # Strategy 1: JSON data embedded in <script type="application/json">
        for script in soup.find_all("script", {"type": "application/json"}):
            try:
                data = json.loads(script.string or "")
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and "partNumber" in item:
                            products.append(self._normalize_ti_product(item, source_url))
                elif isinstance(data, dict):
                    # Sometimes wrapped in a key like "products" or "items"
                    for key in ("products", "items", "results", "data"):
                        if key in data and isinstance(data[key], list):
                            for item in data[key]:
                                if isinstance(item, dict) and ("partNumber" in item or "part_number" in item):
                                    products.append(self._normalize_ti_product(item, source_url))
            except (json.JSONDecodeError, TypeError):
                pass

        # Strategy 2: data-part-number attributes
        for el in soup.select("[data-part-number]"):
            part = el.get("data-part-number", "").upper()
            if part and part not in self._seen_parts:
                self._seen_parts.add(part)
                products.append({
                    "part_number": part,
                    "name": el.get("data-product-name") or el.get_text(strip=True)[:80],
                    "url": self._abs(f"/product/{part}"),
                    "category": source_url,
                    "description": el.get("data-product-description", ""),
                    "source": "ti",
                })

        # Strategy 3: Anchor links matching /product/<PART>
        for a in soup.select("a[href]"):
            href = a["href"]
            part = self._part_from_url(href)
            if part and part not in self._seen_parts:
                self._seen_parts.add(part)
                products.append({
                    "part_number": part,
                    "name": a.get_text(strip=True) or part,
                    "url": self._abs(href),
                    "category": source_url,
                    "description": a.get("title") or a.get("aria-label") or "",
                    "source": "ti",
                })

        return products

    def _normalize_ti_product(self, raw: dict, source_url: str) -> dict:
        """Normalize a raw JSON product record from TI's embedded data."""
        part = (raw.get("partNumber") or raw.get("part_number") or "").upper()
        if part:
            self._seen_parts.add(part)
        return {
            "part_number": part,
            "name": raw.get("name") or raw.get("productName") or part,
            "url": self._abs(raw.get("url") or f"/product/{part}"),
            "category": source_url,
            "description": raw.get("description") or raw.get("productDescription") or "",
            "datasheet_url": raw.get("datasheetUrl") or self._guess_datasheet_url(part),
            "source": "ti",
        }

    def _guess_datasheet_url(self, part: str) -> str:
        """
        TI follows a predictable URL pattern for datasheets.
        This is a best-guess; the actual URL is confirmed on the product page.
        """
        if not part:
            return ""
        return f"https://www.ti.com/lit/ds/symlink/{part.lower()}.pdf"

    def _extract_pdfs_from_product_html(self, html: str, part: str) -> list[dict]:
        """
        Parse a TI product page and extract all PDF documentation links.
        TI groups docs under sections like:
          - Datasheet
          - Application Notes
          - User Guides
          - Technical Articles
        """
        soup = BeautifulSoup(html, "lxml")
        pdfs = []
        seen_urls: set[str] = set()

        # --- Method 1: Scan all <a href="*.pdf"> links ---
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not href.lower().endswith(".pdf"):
                continue
            url = self._abs(href)
            if url in seen_urls:
                continue
            seen_urls.add(url)
            # Try to determine document type from surrounding context
            doc_type = self._infer_doc_type(a)
            title = (
                a.get("aria-label")
                or a.get("title")
                or a.get_text(strip=True)
                or doc_type
            )
            pdfs.append({
                "title": title,
                "url": url,
                "doc_type": doc_type,
                "part_number": part,
                "filename": Path(urlparse(url).path).name,
            })

        # --- Method 2: Scan JSON blobs for PDF references ---
        for script in soup.find_all("script", {"type": "application/json"}):
            try:
                data = json.loads(script.string or "")
                self._extract_pdfs_from_json(data, part, seen_urls, pdfs)
            except (json.JSONDecodeError, TypeError):
                pass

        # --- Method 3: TI PDF URL patterns in page text ---
        for url in _PDF_URL_RE.findall(html):
            if url not in seen_urls:
                seen_urls.add(url)
                pdfs.append({
                    "title": Path(urlparse(url).path).name,
                    "url": url,
                    "doc_type": self._type_from_url(url),
                    "part_number": part,
                    "filename": Path(urlparse(url).path).name,
                })

        return pdfs

    def _extract_pdfs_from_json(
        self, data, part: str, seen: set, out: list
    ) -> None:
        """Recursively search JSON structures for PDF URLs."""
        if isinstance(data, dict):
            # Check if this dict represents a document
            if "fileUrl" in data or "pdfUrl" in data or "documentUrl" in data:
                url = data.get("fileUrl") or data.get("pdfUrl") or data.get("documentUrl", "")
                if url and url.lower().endswith(".pdf") and url not in seen:
                    seen.add(url)
                    out.append({
                        "title": data.get("title") or data.get("name") or Path(url).name,
                        "url": self._abs(url),
                        "doc_type": data.get("type") or data.get("docType") or self._type_from_url(url),
                        "part_number": part,
                        "filename": Path(urlparse(url).path).name,
                    })
            for v in data.values():
                self._extract_pdfs_from_json(v, part, seen, out)
        elif isinstance(data, list):
            for item in data:
                self._extract_pdfs_from_json(item, part, seen, out)

    def _infer_doc_type(self, a_tag) -> str:
        """Guess document type from the anchor element's context."""
        # Walk up to find a section header
        el = a_tag
        for _ in range(5):
            el = el.parent
            if el is None:
                break
            heading = el.find(re.compile(r"h[1-6]"))
            if heading:
                text = heading.get_text(strip=True).lower()
                for kw, dt in [
                    ("datasheet", "Datasheet"),
                    ("application note", "App Note"),
                    ("user guide", "User Guide"),
                    ("reference design", "Reference Design"),
                    ("evm", "EVM Guide"),
                    ("technical article", "Technical Article"),
                    ("white paper", "White Paper"),
                ]:
                    if kw in text:
                        return dt
        return self._type_from_url(a_tag.get("href", ""))

    @staticmethod
    def _type_from_url(url: str) -> str:
        """Infer document type from URL path components."""
        url_lower = url.lower()
        mapping = {
            "/lit/ds/": "Datasheet",
            "/lit/an/": "App Note",
            "/lit/ug/": "User Guide",
            "/lit/spma": "Reference Design",
            "/lit/slau": "User Guide",
            "/lit/slvs": "Datasheet",
        }
        for pattern, dtype in mapping.items():
            if pattern in url_lower:
                return dtype
        return "Document"

    def _discover_subcategories(self, html: str, parent_url: str) -> list[str]:
        """Find sub-category links on a TI category overview page."""
        soup = BeautifulSoup(html, "lxml")
        urls = []
        seen = set()

        for a in soup.select("a[href]"):
            href = a["href"]
            url = self._abs(href)
            parsed = urlparse(url)
            # Keep only TI internal links that look like category or product pages
            if (
                "ti.com" in parsed.netloc
                and url not in seen
                and (
                    "/products/" in parsed.path
                    or "/en-us/" in parsed.path
                )
                and parsed.path.endswith(".html")
                and url != parent_url
            ):
                seen.add(url)
                urls.append(url)

        return urls

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------

    async def scrape_products(self) -> list[dict]:
        """Crawl all configured TI category pages and return product list."""
        all_products: list[dict] = []
        visited: set[str] = set()
        queue: list[str] = list(self.category_urls)

        while queue:
            url = queue.pop(0)
            if url in visited:
                continue
            visited.add(url)

            logger.info("[TI] Category: %s", url)
            try:
                html = await self._fetch_html(url, scroll=True)
            except Exception as exc:
                logger.error("[TI] Failed to fetch %s: %s", url, exc)
                continue

            # Extract products from this page
            products = self._parse_products_from_html(html, url)
            logger.info("[TI] Found %d products on %s", len(products), url)
            all_products.extend(products)

            if self.max_products and len(all_products) >= self.max_products:
                logger.info("[TI] Reached max_products limit (%d)", self.max_products)
                all_products = all_products[: self.max_products]
                break

        # Remove duplicates (same part number)
        seen: set[str] = set()
        unique: list[dict] = []
        for p in all_products:
            key = p.get("part_number", "")
            if key and key not in seen:
                seen.add(key)
                unique.append(p)
            elif not key:
                unique.append(p)

        logger.info("[TI] Total unique products: %d", len(unique))
        return unique

    async def scrape_pdfs(self, product: dict) -> list[dict]:
        """Visit a product page and return all PDF document records."""
        url = product.get("url", "")
        part = product.get("part_number", "")
        if not url:
            return []

        logger.info("[TI] Product page: %s", url)
        try:
            html = await self._fetch_html(url, wait_selector="main, #product-details, body")
        except Exception as exc:
            logger.error("[TI] Failed to fetch product %s: %s", part, exc)
            return []

        pdfs = self._extract_pdfs_from_product_html(html, part)
        logger.info("[TI] Found %d PDFs for %s", len(pdfs), part)
        return pdfs

    async def run(self) -> dict:
        """
        Full pipeline:
          1. Scrape all product listings
          2. For each product, scrape PDF links
          3. Download all PDFs
          4. Save summary JSON and CSV
        """
        logger.info("=== TI Scraper Start ===")

        # Step 1: product list
        products = await self.scrape_products()
        save_json(products, self.output_subdir / "products.json")
        save_csv(products, self.output_subdir / "products.csv")

        # Step 2: PDF metadata per product
        all_pdfs: list[dict] = []
        for product in products:
            pdfs = await self.scrape_pdfs(product)
            for pdf in pdfs:
                # Build local save path: output/ti/<category>/<part>/<filename>
                category_slug = re.sub(r"[^a-z0-9]", "_", product.get("category", "misc").lower())[:30]
                part = product.get("part_number", "unknown")
                pdf["local_path"] = str(
                    self.output_subdir / "pdfs" / category_slug / part / pdf["filename"]
                )
            all_pdfs.extend(pdfs)

        save_json(all_pdfs, self.output_subdir / "pdfs_metadata.json")
        save_csv(all_pdfs, self.output_subdir / "pdfs_metadata.csv")

        # Step 3: Download PDFs
        max_dl = self.cfg.get("general", {}).get("max_concurrent_downloads", 3)
        downloader = PDFDownloader(max_concurrent=max_dl, proxy=self.proxy)
        tasks = [(p["url"], Path(p["local_path"])) for p in all_pdfs if p.get("url")]
        results = await downloader.download_all(tasks)

        # Step 4: Summary
        success = sum(1 for v in results.values() if v)
        summary = {
            "site": "ti",
            "total_products": len(products),
            "total_pdfs": len(all_pdfs),
            "downloaded_ok": success,
            "downloaded_fail": len(results) - success,
        }
        save_json(summary, self.output_subdir / "summary.json")
        logger.info("=== TI Scraper Done: %s ===", summary)
        return summary
