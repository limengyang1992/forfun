"""
Field extraction from OCR items for vehicle documents.

Extraction strategy
───────────────────
1. Keyword search — find the text box containing a field label.
2. Spatial search  — look for the value box to the right (same row)
   or directly below the label box.
3. Inline extraction — sometimes label + value are in the same OCR box
   (e.g. "发动机号码  K3024041").
4. Regex validation  — for structured values (VIN, dates, weights).
"""

from __future__ import annotations

import re
from typing import Any

OCRItem = dict[str, Any]

# ── helpers ───────────────────────────────────────────────────────────────────

# VIN: 17 chars, uppercase A-Z (no I/O/Q) and 0-9
_VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}")

# Weight: digits + optional decimal + kg/t
_WEIGHT_RE = re.compile(r"\d[\d,.]*\s*(?:kg|t|千克|吨)?", re.I)

# Date patterns
_DATE_RE = re.compile(
    r"\d{4}[-/年]\d{1,2}[-/月]\d{0,2}日?"  # 2019-07-15 or 2019年07月15日
    r"|\d{4}年\d{1,2}月"
)


def _items_text(items: list[OCRItem]) -> str:
    return " ".join(it["text"] for it in items)


def _find_keyword_item(items: list[OCRItem], keywords: list[str]) -> OCRItem | None:
    """Return the first OCR item whose text contains any of the keywords."""
    for kw in keywords:
        for it in items:
            if kw in it["text"]:
                return it
    return None


def _inline_value(item: OCRItem, keywords: list[str]) -> str | None:
    """
    If the label and value are in the same OCR box, strip the keyword(s)
    and any Chinese colon / whitespace and return the remainder.
    """
    text = item["text"]
    for kw in keywords:
        if kw in text:
            remainder = text.replace(kw, "", 1).lstrip("：: \u3000\t").strip()
            # Remove trailing English translation if present (e.g. "Plate No")
            remainder = re.sub(r"[A-Za-z].*$", "", remainder).strip()
            if remainder:
                return remainder
    return None


def _right_neighbor(
    items: list[OCRItem],
    anchor: OCRItem,
    row_tol: float = 25,
    exclude_keywords: list[str] | None = None,
) -> str | None:
    """
    Find the nearest text box to the right of *anchor* on roughly the same row.
    """
    ky, kx_max = anchor["center_y"], anchor["x_max"]
    candidates: list[tuple[float, OCRItem]] = []
    for it in items:
        if it is anchor:
            continue
        if exclude_keywords and any(kw in it["text"] for kw in exclude_keywords):
            continue
        if abs(it["center_y"] - ky) <= row_tol and it["center_x"] > kx_max:
            candidates.append((it["center_x"] - kx_max, it))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]["text"]


def _below_neighbor(
    items: list[OCRItem],
    anchor: OCRItem,
    col_tol: float = 80,
    max_rows: int = 2,
    row_height: float = 30,
) -> str | None:
    """
    Find text box directly below *anchor* (within col_tol of same X).
    Looks at most *max_rows* lines down.
    """
    kx, ky_max = anchor["center_x"], anchor["y_max"]
    candidates: list[tuple[float, OCRItem]] = []
    for it in items:
        if it is anchor:
            continue
        if it["center_y"] > ky_max and (it["center_y"] - ky_max) <= max_rows * row_height:
            if abs(it["center_x"] - kx) <= col_tol:
                candidates.append((it["center_y"] - ky_max, it))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]["text"]


def _extract_field(
    items: list[OCRItem],
    keywords: list[str],
    *,
    row_tol: float = 25,
    try_below: bool = False,
    exclude_keywords: list[str] | None = None,
) -> str | None:
    """Generic field extractor combining all strategies."""
    anchor = _find_keyword_item(items, keywords)
    if anchor is None:
        return None

    # 1) Value in same box
    val = _inline_value(anchor, keywords)
    if val:
        return val

    # 2) Value to the right
    val = _right_neighbor(items, anchor, row_tol=row_tol, exclude_keywords=exclude_keywords)
    if val:
        return val

    # 3) Value below
    if try_below:
        val = _below_neighbor(items, anchor)
        if val:
            return val

    return None


def _extract_vin(items: list[OCRItem]) -> str | None:
    """Extract 17-char VIN from any text box."""
    # Priority: boxes near VIN-related keywords
    vin_keywords = ["车辆识别代码", "VIN码", "VIN", "(VIN码)"]
    anchor = _find_keyword_item(items, vin_keywords)
    if anchor:
        # Inline
        m = _VIN_RE.search(anchor["text"])
        if m:
            return m.group()
        # Right
        val = _right_neighbor(items, anchor)
        if val:
            m = _VIN_RE.search(val)
            if m:
                return m.group()
        # Below
        val = _below_neighbor(items, anchor, col_tol=200)
        if val:
            m = _VIN_RE.search(val)
            if m:
                return m.group()

    # Fallback: scan all items for 17-char pattern
    for it in items:
        m = _VIN_RE.search(it["text"])
        if m:
            return m.group()
    return None


def _extract_date(items: list[OCRItem], keywords: list[str]) -> str | None:
    anchor = _find_keyword_item(items, keywords)
    if anchor is None:
        return None

    # Try inline
    for kw in keywords:
        if kw in anchor["text"]:
            m = _DATE_RE.search(anchor["text"])
            if m:
                return m.group()

    # Try right neighbor
    val = _right_neighbor(items, anchor)
    if val:
        m = _DATE_RE.search(val)
        if m:
            return m.group()
        return val  # return raw if no date pattern

    return None


def _concat_row_values(
    items: list[OCRItem],
    anchor: OCRItem,
    row_tol: float = 25,
    max_right: int = 5,
) -> str | None:
    """Concatenate all text boxes to the right of anchor on the same row."""
    ky, kx_max = anchor["center_y"], anchor["x_max"]
    row_items = [
        it
        for it in items
        if it is not anchor
        and abs(it["center_y"] - ky) <= row_tol
        and it["center_x"] > kx_max
    ]
    row_items.sort(key=lambda x: x["center_x"])
    if not row_items:
        return None
    return " ".join(it["text"] for it in row_items[:max_right])


# ── 行驶证 正页 extractor ─────────────────────────────────────────────────────

def extract_license_front(items: list[OCRItem]) -> dict[str, Any]:
    r: dict[str, Any] = {}

    r["plate_no"] = _extract_field(items, ["号牌号码", "Plate No"])
    r["vehicle_type"] = _extract_field(items, ["车辆类型", "Vehicle Type"])
    r["owner"] = _extract_field(items, ["所有人", "Owner"])
    r["address"] = _extract_field(items, ["住址", "Address"], try_below=True)
    r["use_character"] = _extract_field(items, ["使用性质", "Use Character"])
    r["model"] = _extract_field(items, ["品牌型号", "Model"])
    r["vin"] = _extract_vin(items)
    r["engine_no"] = _extract_field(items, ["发动机号码", "Engine No"])
    r["register_date"] = _extract_date(items, ["注册日期", "Register Date", "注册登记日期"])
    r["issue_date"] = _extract_date(items, ["发证日期", "Issue Date"])

    # Post-process: validate plate number format
    if r["plate_no"]:
        # Clean up common OCR artefacts
        r["plate_no"] = r["plate_no"].replace(" ", "").upper()

    return r


# ── 行驶证 副页 extractor ─────────────────────────────────────────────────────

def extract_license_back(items: list[OCRItem]) -> dict[str, Any]:
    r: dict[str, Any] = {}

    # Plate number (top of card)
    plate_items = [it for it in items if _VIN_RE.match(it["text"]) is None and
                   re.match(r"^[\u4e00-\u9fff][A-Z][A-Z0-9]{5}$", it["text"])]
    if plate_items:
        r["plate_no"] = plate_items[0]["text"]

    r["seats"] = _extract_field(items, ["乘坐人数", "核定载客"])
    r["gross_weight"] = _extract_field(items, ["总质量"])
    r["curb_weight"] = _extract_field(items, ["整备质量"])
    r["rated_load"] = _extract_field(items, ["核定载质量", "核定载货质量"])
    r["dimensions"] = _extract_field(items, ["外廓尺寸"])
    r["towing_weight"] = _extract_field(items, ["准拖挂车总质量", "拖挂"])

    # Inspection expiry: look for "检验有效期至"
    anchor = _find_keyword_item(items, ["检验有效期至", "检验有效期"])
    if anchor:
        val = _inline_value(anchor, ["检验有效期至", "检验有效期"])
        if not val:
            val = _right_neighbor(items, anchor)
        if not val:
            val = _below_neighbor(items, anchor)
        if val:
            r["inspection_expiry"] = val

    return r


# ── 随车清单 extractor ────────────────────────────────────────────────────────

# Map numbered items to field names
_ENV_NUMBERED: dict[str, tuple[str, list[str]]] = {
    "vehicle_model":               ("01", ["车辆型号"]),
    "brand":                       ("02", ["商标"]),
    "vehicle_class":               ("03", ["汽车分类"]),
    "emission_stage":              ("04", ["排放阶段"]),
    "manufacturer":                ("05", ["车辆制造商名称", "车型制造商名称"]),
    "manufacturer_address":        ("06", ["生产厂地址"]),
    "vin_location":                ("07", ["车型铭牌位置", "车辆识别方法"]),
    "engine_model":                ("11", ["发动机型号"]),
    "engine_manufacturer":         ("12", ["制造商名称"]),
    "engine_manufacturer_address": ("13", ["生产厂地址"]),
    "engine_brand":                ("14", ["厂牌"]),
    "engine_no_env":               ("15", ["发动机编号"]),
    "max_power":                   ("17", ["最大净功率"]),
    "max_torque":                  ("18", ["最大净扭矩"]),
    "fuel_supply_type":            ("19", ["燃料供给系统类型"]),
}


def extract_env_sheet(items: list[OCRItem]) -> dict[str, Any]:
    r: dict[str, Any] = {}

    for field_name, (num, kws) in _ENV_NUMBERED.items():
        val = _extract_numbered_field(items, num, kws)
        if val:
            r[field_name] = val

    # Engine family (不在固定编号中，单独处理)
    r["engine_family"] = _extract_field(items, ["系族名称"])

    # VIN
    r["vin"] = _extract_vin(items)

    return r


def _extract_numbered_field(
    items: list[OCRItem],
    number: str,
    keywords: list[str],
) -> str | None:
    """
    Extract a numbered field from environmental info sheet.

    Two layouts observed:
      A) "01 车辆型号：BJ4250D6CP-02"          — label and value in one box
      B) "01" | "车辆型号：" | "BJ4250D6CP-02" — split across boxes
      C) Label keyword alone → look right or below for value
    """
    # ── Strategy A/B: find a box that has both the number and a keyword ──────
    for kw in keywords:
        pattern = re.compile(
            rf"(?:^|\s){re.escape(number)}\s*{re.escape(kw)}[：:\s]*(.*)", re.S
        )
        for it in items:
            m = pattern.search(it["text"])
            if m:
                val = m.group(1).strip()
                if val:
                    return val
                # Value is in right neighbor
                val = _right_neighbor(items, it)
                return val

    # ── Strategy C: just keyword match, ignore the number ───────────────────
    return _extract_field(items, keywords)


# ── Inference helpers ─────────────────────────────────────────────────────────

def infer_fuel_type(r: dict[str, Any]) -> str | None:
    """Infer fuel type from available text clues."""
    clues = " ".join(filter(None, [
        r.get("fuel_supply_type", ""),
        r.get("vehicle_model", ""),
        r.get("brand", ""),
        r.get("vehicle_class", ""),
    ]))
    if "柴油" in clues or "diesel" in clues.lower():
        return "柴油"
    if "汽油" in clues:
        return "汽油"
    if "新能源" in clues or "电" in clues or "EV" in clues.upper():
        return "新能源"
    if "天然气" in clues or "LNG" in clues or "CNG" in clues:
        return "天然气"
    # Heavy diesel sheet title
    return None


# ── Unified merge ─────────────────────────────────────────────────────────────

def merge_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Merge extraction results from multiple pages (front, back, env sheet).
    Later non-None values overwrite earlier ones only for overlapping keys.
    VIN is unified: if both pages extracted one, prefer the env-sheet value
    (usually more legible on the printed form).
    """
    merged: dict[str, Any] = {}
    for res in results:
        for k, v in res.items():
            if v is not None:
                merged[k] = v

    # Infer fuel type if not already set
    if not merged.get("fuel_type"):
        merged["fuel_type"] = infer_fuel_type(merged)

    return merged
