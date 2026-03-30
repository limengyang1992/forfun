"""
OCR engine wrapper using rapidocr-onnxruntime.

rapidocr-onnxruntime ships the same PP-OCRv4 models as PaddleOCR but
runs on ONNX Runtime — no PaddlePaddle dependency, ~3× lighter install.
"""

from __future__ import annotations

import io
import logging
from typing import Any

import cv2
import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

OCRItem = dict[str, Any]


class OCREngine:
    """Singleton OCR engine wrapper."""

    _instance: "OCREngine | None" = None

    def __new__(cls) -> "OCREngine":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return
        from rapidocr_onnxruntime import RapidOCR
        # use_angle_cls=True handles rotated text (important for real-world photos)
        self._ocr = RapidOCR()
        self._initialized = True
        logger.info("OCR engine initialised (rapidocr-onnxruntime)")

    # ── public API ────────────────────────────────────────────────────────────

    def process_bytes(self, image_bytes: bytes) -> list[OCRItem]:
        """Process raw image bytes → list of OCR items sorted top-to-bottom."""
        img = self._decode_bytes(image_bytes)
        img = self._preprocess(img)
        return self._run(img)

    def process_pil(self, pil_img: Image.Image) -> list[OCRItem]:
        img = np.array(pil_img.convert("RGB"))
        img = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
        img = self._preprocess(img)
        return self._run(img)

    # ── internal helpers ──────────────────────────────────────────────────────

    def _decode_bytes(self, data: bytes) -> np.ndarray:
        arr = np.frombuffer(data, np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            # Fallback: try via PIL
            pil_img = Image.open(io.BytesIO(data)).convert("RGB")
            img = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)
        return img

    def _preprocess(self, img: np.ndarray) -> np.ndarray:
        """Light preprocessing to improve OCR accuracy on real photos."""
        h, w = img.shape[:2]

        # 1) Upscale if too small — OCR models work better at ≥800 px on shorter side
        short = min(h, w)
        if short < 800:
            scale = 800 / short
            img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            h, w = img.shape[:2]

        # 2) Adaptive contrast enhancement (handles dark / washed-out photos)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        mean_br = float(np.mean(gray))
        if mean_br < 100 or mean_br > 210:
            clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
            gray = clahe.apply(gray)
            img = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)

        # 3) Light denoising for scanned/photographed documents
        img = cv2.fastNlMeansDenoisingColored(img, None, 5, 5, 7, 21)

        return img

    def _run(self, img: np.ndarray) -> list[OCRItem]:
        result, _elapse = self._ocr(img)
        items: list[OCRItem] = []
        if not result:
            return items

        for line in result:
            bbox, text, conf = line
            # bbox: [[x1,y1],[x2,y2],[x3,y3],[x4,y4]]
            xs = [p[0] for p in bbox]
            ys = [p[1] for p in bbox]
            items.append(
                {
                    "bbox": bbox,
                    "text": text.strip(),
                    "confidence": float(conf),
                    "center_x": sum(xs) / 4,
                    "center_y": sum(ys) / 4,
                    "x_min": min(xs),
                    "x_max": max(xs),
                    "y_min": min(ys),
                    "y_max": max(ys),
                }
            )

        # Sort top-to-bottom, left-to-right
        items.sort(key=lambda it: (it["center_y"], it["center_x"]))
        return items
