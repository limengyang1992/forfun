"""
Detect which type of vehicle document an OCR result represents.

Document types:
  license_front  — 中华人民共和国机动车行驶证 (正页)
  license_back   — 行驶证副页 / 检验记录页
  env_sheet      — 重型柴油车环保信息随车清单
  unknown        — none of the above
"""

from __future__ import annotations

from app.ocr.engine import OCRItem

DOC_TYPES = ("license_front", "license_back", "env_sheet", "unknown")


def classify(items: list[OCRItem]) -> str:
    full_text = " ".join(it["text"] for it in items)

    if "随车清单" in full_text or "环保信息" in full_text:
        return "env_sheet"

    if "行驶证" in full_text or "Vehicle License" in full_text:
        # Both pages contain "行驶证"; the back page also has 检验有效期
        # but the front page has 号牌号码 prominently near the top
        if "号牌号码" in full_text or "Plate No" in full_text:
            # Check whether this is primarily a front or back page
            # Front: has 所有人 / Owner
            if "所有人" in full_text or "Owner" in full_text:
                return "license_front"
            # Back: has 检验有效期 / 整备质量 / 总质量
            if "检验有效期" in full_text or "整备质量" in full_text:
                return "license_back"
        return "license_front"

    # Fallback heuristics
    if "号牌号码" in full_text and "所有人" in full_text:
        return "license_front"
    if "检验有效期" in full_text and "整备质量" in full_text:
        return "license_back"
    if "排放阶段" in full_text or "发动机型号" in full_text:
        return "env_sheet"

    return "unknown"
