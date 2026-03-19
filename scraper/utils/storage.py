"""Utilities for saving scraped data to disk."""

import csv
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_json(data: Any, path: Path) -> None:
    _ensure_dir(path.parent)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    logger.info("Saved JSON → %s (%d items)", path, len(data) if isinstance(data, list) else 1)


def save_csv(rows: list[dict], path: Path, fieldnames: list[str] | None = None) -> None:
    if not rows:
        logger.warning("No rows to write for %s", path)
        return
    _ensure_dir(path.parent)
    if fieldnames is None:
        fieldnames = list(rows[0].keys())
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    logger.info("Saved CSV → %s (%d rows)", path, len(rows))


def report_path(output_dir: Path, site: str) -> Path:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return output_dir / site / f"report_{ts}.json"
