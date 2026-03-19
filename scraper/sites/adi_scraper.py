"""
Analog Devices / Analog.com (www.analog.com) scraper.

Architecture
------------
ADI's website uses a parametric search system backed by their own API.
The scraper follows this flow:

  1. Load each product-category page via Playwright.
  2. Use ADI's internal parametric search API to retrieve the full product
     table as JSON (avoids parsing HTML tables page by page).
  3. For each product, visit the product detail page and collect:
       - Part number, description, category
       - Datasheet PDF (typically /media/en/technical-documentation/data-sheets/...)
       - App notes, reference designs, evaluation board manuals, etc.
  4. Download all discovered PDFs.

ADI Internal API (discovered via browser DevTools):
  Base: https://www.analog.com/api/
  - Parametric search : /parametric/search?category=<slug>&format=json
  - Product detail    : /en/products/<part-number>.html
  - Lit search API    : /en/search.html?query=<PART>&type=Application+Notes
"""

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from base.scraper import BaseScraper, HttpFetcher, browser_headers
from utils.downloader import PDFDownloader
from utils.storage import save_json, save_csv

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Selectors & patterns
# ---------------------------------------------------------------------------
_PDF_MIME_SUFFIX = re.compile(r"\.pdf($|\?)", re.IGNORECASE)

# ADI document section headings
_DOC_SECTIONS = {
    "datasheet": "Datasheet",
    "data sheet": "Datasheet",
    "application note": "App Note",
    "app note": "App Note",
    "reference circuit": "Reference Circuit",
    "reference design": "Reference Design",
    "evaluation board": "Eval Board",
    "user guide": "User Guide",
    "getting started": "User Guide",
    "white paper": "White Paper",
    "technical article": "Technical Article",
}

# ADI parametric search API (found via DevTools network tab)
_PARAM_API = "https://www.analog.com/en/parametricsearch/data.json"


class ADIScraper(BaseScraper):
    """Scraper for www.analog.com."""

    def __init__(self, config: dict):
        super().__init__(config)
        self.adi_cfg = config.get("adi", {})
        self.base_url = self.adi_cfg.get("base_url", "https://www.analog.com")
        self.category_urls: list[str] = self.adi_cfg.get("category_urls", [])
        self.max_products: int = self.adi_cfg.get("max_products", 0)
        self.output_subdir = self.output_dir / self.adi_cfg.get("output_subdir", "adi")
        self.output_subdir.mkdir(parents=True, exist_ok=True)
        self._seen_parts: set[str] = set()

    # -----------------------------------------------------------------------
    # Internal helpers
    # -----------------------------------------------------------------------

    def _abs(self, href: str) -> str:
        if href.startswith("http"):
            return href
        return urljoin(self.base_url, href)

    @staticmethod
    def _slug_from_category_url(url: str) -> str:
        """
        Extract ADI's internal category ID from a URL.
        e.g. /en/parametricsearch/11021 → 11021
             /en/products/amplifiers.html → amplifiers
        """
        path = urlparse(url).path
        # Parametric search IDs
        m = re.search(r"/parametricsearch/(\d+)", path)
        if m:
            return m.group(1)
        # Product category slugs
        m = re.search(r"/products/([^/]+?)(?:\.html)?$", path)
        if m:
            return m.group(1)
        return path.strip("/").replace("/", "_")

    async def _fetch_parametric_json(self, category_url: str) -> list[dict]:
        """
        Try ADI's parametric search JSON API for a given category.
        ADI's frontend JavaScript POSTs to an internal endpoint;
        we replicate the request.
        """
        slug = self._slug_from_category_url(category_url)

        # Endpoint variants found in ADI's JavaScript bundle
        candidate_urls = [
            f"https://www.analog.com/en/parametricsearch/{slug}#/",
            f"https://www.analog.com/api/parametric/search?category={slug}&start=0&limit=500&format=json",
            f"https://www.analog.com/en/search.html?query={slug}&term={slug}&type=product",
        ]

        await self.rate.wait(candidate_urls[0])
        async with HttpFetcher(proxy=self.proxy, timeout=self.timeout, max_retries=self.max_retries) as fetcher:
            for url in candidate_urls:
                try:
                    resp = await fetcher.get(
                        url,
                        extra_headers={
                            "Accept": "application/json, text/javascript, */*",
                            "X-Requested-With": "XMLHttpRequest",
                            "Referer": category_url,
                        },
                    )
                    if resp.status_code == 200:
                        try:
                            data = resp.json()
                            products = self._parse_parametric_json(data, category_url)
                            if products:
                                logger.info("[ADI] Parametric API returned %d products for %s", len(products), slug)
                                return products
                        except Exception:
                            pass  # Not JSON or unexpected structure
                except Exception as exc:
                    logger.debug("[ADI] API %s failed: %s", url, exc)

        return []  # API unavailable; fall back to HTML parsing

    def _parse_parametric_json(self, data: dict | list, category_url: str) -> list[dict]:
        """Normalize ADI parametric search API response."""
        items = []
        if isinstance(data, list):
            raw_list = data
        elif isinstance(data, dict):
            raw_list = (
                data.get("products")
                or data.get("items")
                or data.get("results")
                or data.get("data")
                or []
            )
        else:
            return []

        for raw in raw_list:
            if not isinstance(raw, dict):
                continue
            part = (
                raw.get("partNumber")
                or raw.get("part_number")
                or raw.get("sku")
                or ""
            ).upper()
            if not part or part in self._seen_parts:
                continue
            self._seen_parts.add(part)
            items.append({
                "part_number": part,
                "name": raw.get("name") or raw.get("productName") or raw.get("title") or part,
                "url": self._abs(raw.get("url") or raw.get("productUrl") or f"/en/products/{part.lower()}.html"),
                "category": category_url,
                "description": raw.get("description") or raw.get("productDescription") or "",
                "datasheet_url": raw.get("datasheetUrl") or raw.get("datasheet_url") or "",
                "source": "adi",
            })
        return items

    def _parse_products_from_html(self, html: str, source_url: str) -> list[dict]:
        """
        Parse ADI product list from category page HTML.
        ADI lists products in:
          - <table class="parametric-table"> rows
          - <div class="product-item"> cards
          - JSON embedded in <script type="application/json">
        """
        soup = BeautifulSoup(html, "lxml")
        products = []

        # --- JSON blobs ---
        for script in soup.find_all("script", {"type": "application/json"}):
            try:
                data = json.loads(script.string or "")
                products.extend(self._parse_parametric_json(data, source_url))
            except (json.JSONDecodeError, TypeError):
                pass

        # --- <script> tags with JavaScript object literals ---
        for script in soup.find_all("script"):
            text = script.string or ""
            # ADI sometimes serialises products as JS: var products = [{...}];
            m = re.search(r"var\s+products\s*=\s*(\[.*?\]);", text, re.DOTALL)
            if m:
                try:
                    data = json.loads(m.group(1))
                    products.extend(self._parse_parametric_json(data, source_url))
                except Exception:
                    pass

        # --- Parametric table rows ---
        for row in soup.select("table.results tr[data-part], tr[data-adi-part]"):
            part = (row.get("data-part") or row.get("data-adi-part") or "").upper()
            if not part or part in self._seen_parts:
                continue
            self._seen_parts.add(part)
            products.append({
                "part_number": part,
                "name": row.get_text(" ", strip=True)[:80],
                "url": self._abs(f"/en/products/{part.lower()}.html"),
                "category": source_url,
                "description": "",
                "source": "adi",
            })

        # --- Generic product links matching /en/products/<part>.html ---
        part_link_re = re.compile(r"/en/products/([\w\-]+)\.html$", re.IGNORECASE)
        for a in soup.find_all("a", href=True):
            href = a["href"]
            m = part_link_re.search(href)
            if not m:
                continue
            part = m.group(1).upper()
            # Filter out category pages (they don't look like part numbers)
            if len(part) > 25 or part in self._seen_parts:
                continue
            # ADI part numbers typically contain digits
            if not re.search(r"\d", part):
                continue
            self._seen_parts.add(part)
            products.append({
                "part_number": part,
                "name": a.get_text(strip=True) or part,
                "url": self._abs(href),
                "category": source_url,
                "description": a.get("title") or "",
                "source": "adi",
            })

        return products

    def _extract_pdfs_from_product_html(self, html: str, part: str) -> list[dict]:
        """
        Parse an ADI product detail page for all PDF links.
        Sections to check:
          - 'Technical Documentation' tab
          - 'Design Resources' section
          - Datasheet link in the product header
        """
        soup = BeautifulSoup(html, "lxml")
        pdfs = []
        seen: set[str] = set()

        # --- Structured JSON in page (ADI uses Next.js / SSR) ---
        for script in soup.find_all("script", id="__NEXT_DATA__"):
            try:
                data = json.loads(script.string or "")
                self._recurse_json_for_pdfs(data, part, seen, pdfs)
            except Exception:
                pass

        for script in soup.find_all("script", {"type": "application/json"}):
            try:
                data = json.loads(script.string or "")
                self._recurse_json_for_pdfs(data, part, seen, pdfs)
            except Exception:
                pass

        # --- Direct <a href="*.pdf"> links ---
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not _PDF_MIME_SUFFIX.search(href):
                continue
            url = self._abs(href)
            if url in seen:
                continue
            seen.add(url)
            doc_type = self._infer_doc_type_adi(a)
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

        # --- ADI media CDN links in page source ---
        cdn_re = re.compile(
            r"https?://(?:www\.)?analog\.com/media/en/[^\s\"'<>]+\.pdf",
            re.IGNORECASE,
        )
        for url in cdn_re.findall(html):
            if url not in seen:
                seen.add(url)
                pdfs.append({
                    "title": Path(urlparse(url).path).name,
                    "url": url,
                    "doc_type": self._type_from_path(urlparse(url).path),
                    "part_number": part,
                    "filename": Path(urlparse(url).path).name,
                })

        return pdfs

    def _recurse_json_for_pdfs(self, data, part: str, seen: set, out: list) -> None:
        """Walk any JSON structure and collect PDF URL entries."""
        if isinstance(data, dict):
            url = (
                data.get("pdfUrl")
                or data.get("fileUrl")
                or data.get("downloadUrl")
                or data.get("url")
                or ""
            )
            if url and _PDF_MIME_SUFFIX.search(url) and url not in seen:
                seen.add(url)
                out.append({
                    "title": data.get("title") or data.get("name") or Path(url).name,
                    "url": self._abs(url),
                    "doc_type": data.get("type") or data.get("docType") or self._type_from_path(url),
                    "part_number": part,
                    "filename": Path(urlparse(url).path).name,
                })
            for v in data.values():
                self._recurse_json_for_pdfs(v, part, seen, out)
        elif isinstance(data, list):
            for item in data:
                self._recurse_json_for_pdfs(item, part, seen, out)

    @staticmethod
    def _infer_doc_type_adi(a_tag) -> str:
        """Walk up the DOM tree to find a section heading for context."""
        el = a_tag
        for _ in range(6):
            el = el.parent
            if el is None:
                break
            for h_tag in el.find_all(re.compile(r"^h[1-6]$")):
                text = h_tag.get_text(strip=True).lower()
                for kw, dtype in _DOC_SECTIONS.items():
                    if kw in text:
                        return dtype
        return "Document"

    @staticmethod
    def _type_from_path(path: str) -> str:
        path_lower = path.lower()
        if "data-sheet" in path_lower or "datasheet" in path_lower:
            return "Datasheet"
        if "application-note" in path_lower or "app-note" in path_lower:
            return "App Note"
        if "user-guide" in path_lower or "user_guide" in path_lower:
            return "User Guide"
        if "reference-design" in path_lower:
            return "Reference Design"
        if "evaluation" in path_lower:
            return "Eval Board"
        return "Document"

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------

    async def scrape_products(self) -> list[dict]:
        """Crawl all configured ADI category pages and return product list."""
        all_products: list[dict] = []

        for cat_url in self.category_urls:
            logger.info("[ADI] Category: %s", cat_url)

            # Try API first (faster, structured data)
            products = await self._fetch_parametric_json(cat_url)

            if not products:
                # Fallback: Playwright + HTML parsing
                try:
                    html = await self._fetch_html(cat_url, scroll=True)
                    products = self._parse_products_from_html(html, cat_url)
                except Exception as exc:
                    logger.error("[ADI] Failed to fetch %s: %s", cat_url, exc)
                    continue

            logger.info("[ADI] Found %d products in %s", len(products), cat_url)
            all_products.extend(products)

            if self.max_products and len(all_products) >= self.max_products:
                all_products = all_products[: self.max_products]
                logger.info("[ADI] Reached max_products limit (%d)", self.max_products)
                break

        logger.info("[ADI] Total products: %d", len(all_products))
        return all_products

    async def scrape_pdfs(self, product: dict) -> list[dict]:
        """Visit a product detail page and return all PDF document records."""
        url = product.get("url", "")
        part = product.get("part_number", "")
        if not url:
            return []

        logger.info("[ADI] Product page: %s", url)
        try:
            html = await self._fetch_html(url, wait_selector="main, #product-details, body")
        except Exception as exc:
            logger.error("[ADI] Failed to fetch product %s: %s", part, exc)
            return []

        pdfs = self._extract_pdfs_from_product_html(html, part)
        logger.info("[ADI] Found %d PDFs for %s", len(pdfs), part)
        return pdfs

    async def run(self) -> dict:
        """
        Full pipeline:
          1. Scrape product listings
          2. Scrape PDF metadata per product
          3. Download PDFs
          4. Save JSON + CSV reports
        """
        logger.info("=== ADI Scraper Start ===")

        # Step 1: product list
        products = await self.scrape_products()
        save_json(products, self.output_subdir / "products.json")
        save_csv(products, self.output_subdir / "products.csv")

        # Step 2: PDF metadata
        all_pdfs: list[dict] = []
        for product in products:
            pdfs = await self.scrape_pdfs(product)
            for pdf in pdfs:
                category_slug = re.sub(
                    r"[^a-z0-9]", "_",
                    product.get("category", "misc").lower()
                )[:30]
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
            "site": "adi",
            "total_products": len(products),
            "total_pdfs": len(all_pdfs),
            "downloaded_ok": success,
            "downloaded_fail": len(results) - success,
        }
        save_json(summary, self.output_subdir / "summary.json")
        logger.info("=== ADI Scraper Done: %s ===", summary)
        return summary
