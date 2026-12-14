"""Source profiling and OCR quality gates.

The ingest pipeline uses this module before conversion so scanned sources
cannot silently flow into ``raw/sources`` as empty markdown.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Any


CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")


@dataclass(frozen=True)
class OCRBackend:
    """OCR backend descriptor used by source conversion."""

    name: str
    available: bool
    reason: str = ""


def cjk_count(text: str) -> int:
    """Return the number of CJK ideographs in *text*."""
    return len(CJK_RE.findall(text))


def _page_ratio(width: float, height: float, rotation: int | None) -> float:
    """Return the landscape ratio reported by the PDF page box.

    Poppler rendering already applies page rotation for scanned books.  For
    spread detection the page box ratio is therefore a better proxy than
    swapping width/height from the rotation flag: cover pages in some rotated
    scans are portrait page boxes with rotation=90, while real spreads are
    landscape page boxes.
    """
    if not width or not height:
        return 0.0
    return width / height if height else 0.0


def is_probable_spread_page(
    width: float,
    height: float,
    rotation: int | None = 0,
    image_ratio: float | None = None,
) -> bool:
    """Detect a scanned two-page spread.

    This intentionally stays conservative: portrait pages should not become
    spreads merely because their height/width ratio is large.
    """
    visible_ratio = _page_ratio(width, height, rotation)
    if visible_ratio >= 1.2:
        return True
    if image_ratio is not None and visible_ratio >= 1.0 and image_ratio >= 1.2:
        return True
    return False


def available_ocr_backends() -> list[OCRBackend]:
    """Return OCR backends supported by the current runtime."""
    backends: list[OCRBackend] = []

    if importlib.util.find_spec("paddleocr") is not None:
        backends.append(OCRBackend("paddleocr", True, "python import"))

    paddleocr_cli = shutil.which("paddleocr")
    if paddleocr_cli:
        backends.append(OCRBackend("paddleocr_cli", True, paddleocr_cli))

    if shutil.which("tesseract"):
        backends.append(OCRBackend("tesseract", True, "cli"))

    if os.environ.get("KB_OCR_ENDPOINT") and os.environ.get("KB_OCR_API_KEY"):
        backends.append(OCRBackend("ocr_provider", True))

    return backends


def _pdfimages_stats(pdf_path: Path) -> dict[str, Any]:
    """Collect image density information with poppler when available."""
    if not shutil.which("pdfimages"):
        return {"available": False, "reason": "pdfimages not found"}
    try:
        proc = subprocess.run(
            ["pdfimages", "-list", str(pdf_path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception as exc:  # pragma: no cover - defensive environment guard
        return {"available": False, "reason": str(exc)}
    if proc.returncode != 0:
        return {"available": False, "reason": (proc.stderr or "").strip()[-300:]}

    x_ppi: list[int] = []
    y_ppi: list[int] = []
    image_count = 0
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 14 or not parts[0].isdigit():
            continue
        image_count += 1
        try:
            x_ppi.append(int(parts[12]))
            y_ppi.append(int(parts[13]))
        except (ValueError, IndexError):
            continue
    return {
        "available": True,
        "image_count": image_count,
        "avg_x_ppi": round(mean(x_ppi), 1) if x_ppi else 0,
        "avg_y_ppi": round(mean(y_ppi), 1) if y_ppi else 0,
    }


def profile_source(source_path: Path) -> dict[str, Any]:
    """Profile a source before conversion.

    ``kind`` is one of: text_pdf, scanned_pdf, scanned_spread_pdf,
    image_source, office_doc, text_source, unsupported.
    """
    source_path = Path(source_path).resolve()
    ext = source_path.suffix.lower()
    if ext == ".pdf":
        return _profile_pdf(source_path)
    if ext in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"}:
        return {
            "format": ext.lstrip("."),
            "kind": "image_source",
            "requires_ocr": True,
            "warnings": ["image source requires OCR before KB ingest"],
        }
    if ext in {".docx", ".pptx", ".xlsx", ".html", ".htm", ".csv"}:
        return {"format": ext.lstrip("."), "kind": "office_doc", "requires_ocr": False, "warnings": []}
    if ext in {".md", ".txt"}:
        return {"format": ext.lstrip("."), "kind": "text_source", "requires_ocr": False, "warnings": []}
    return {"format": ext.lstrip(".") or "unknown", "kind": "unsupported", "requires_ocr": False, "warnings": []}


def _profile_pdf(pdf_path: Path) -> dict[str, Any]:
    try:
        import pdfplumber
    except ImportError:
        return {
            "format": "pdf",
            "kind": "pdf_unknown",
            "requires_ocr": False,
            "warnings": ["pdfplumber not installed; cannot preflight PDF text layer"],
        }

    warnings: list[str] = []
    page_count = 0
    text_chars = 0
    page_text_chars: list[int] = []
    rotation_counts: dict[str, int] = {}
    image_ratios: list[float] = []
    spread_votes = 0
    page_sizes: list[dict[str, float | int | None]] = []

    try:
        with pdfplumber.open(pdf_path) as pdf:
            page_count = len(pdf.pages)
            for page in pdf.pages:
                text = (page.extract_text() or "").strip()
                chars = len(text)
                text_chars += chars
                page_text_chars.append(chars)
                rotation = page.rotation or 0
                rotation_counts[str(rotation)] = rotation_counts.get(str(rotation), 0) + 1

                first_image_ratio: float | None = None
                if page.images:
                    srcsize = page.images[0].get("srcsize")
                    if srcsize and srcsize[1]:
                        first_image_ratio = srcsize[0] / srcsize[1]
                        image_ratios.append(first_image_ratio)

                if is_probable_spread_page(page.width, page.height, rotation, first_image_ratio):
                    spread_votes += 1
                if len(page_sizes) < 5:
                    page_sizes.append({
                        "width": round(float(page.width), 2),
                        "height": round(float(page.height), 2),
                        "rotation": rotation,
                    })
    except Exception as exc:
        return {
            "format": "pdf",
            "kind": "pdf_unreadable",
            "requires_ocr": False,
            "warnings": [f"pdf profile failed: {exc}"],
        }

    avg_text_chars = text_chars / page_count if page_count else 0
    has_text_layer = avg_text_chars >= 30
    spread_ratio = spread_votes / page_count if page_count else 0
    spread_detected = spread_ratio >= 0.5
    if not has_text_layer and spread_detected:
        kind = "scanned_spread_pdf"
    elif not has_text_layer:
        kind = "scanned_pdf"
    else:
        kind = "text_pdf"
    if kind.startswith("scanned"):
        warnings.append("PDF has little or no text layer; OCR is required before ingest")
    if kind == "scanned_spread_pdf":
        warnings.append("PDF appears to contain two-page spreads; split pages before OCR text assembly")

    image_stats = _pdfimages_stats(pdf_path)
    return {
        "format": "pdf",
        "kind": kind,
        "requires_ocr": kind.startswith("scanned"),
        "page_count": page_count,
        "text_chars": text_chars,
        "avg_text_chars_per_page": round(avg_text_chars, 2),
        "sample_page_text_chars": page_text_chars[:10],
        "has_text_layer": has_text_layer,
        "rotation_counts": rotation_counts,
        "page_sizes": page_sizes,
        "spread_detected": spread_detected,
        "spread_vote_ratio": round(spread_ratio, 3),
        "avg_image_aspect_ratio": round(mean(image_ratios), 3) if image_ratios else 0,
        "image_stats": image_stats,
        "warnings": warnings,
    }


def quality_gate_for_markdown(
    markdown: str,
    profile: dict[str, Any] | None = None,
    min_lines: int = 1,
) -> dict[str, Any]:
    """Quality gate for normalized markdown entering ``raw/sources``."""
    lines = [line for line in markdown.splitlines() if line.strip()]
    failed: list[str] = []
    warnings: list[str] = []
    profile = profile or {}

    if len(lines) < min_lines:
        failed.append("too_few_nonblank_lines")

    if profile.get("kind") in {"scanned_pdf", "scanned_spread_pdf", "image_source"}:
        cjk = cjk_count(markdown)
        if cjk < 80:
            failed.append("too_few_cjk_chars_for_ocr_source")
        if profile.get("kind") == "scanned_spread_pdf" and "ocr_page_manifest" not in markdown:
            warnings.append("spread OCR source should retain page-level manifest provenance")

    status = "passed" if not failed else "blocked_quality_gate"
    return {
        "status": status,
        "ok": not failed,
        "failed_checks": failed,
        "warnings": warnings,
        "line_count": len(lines),
        "cjk_chars": cjk_count(markdown),
    }
