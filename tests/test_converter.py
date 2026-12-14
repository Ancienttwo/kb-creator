"""Test converter dependency checks and markitdown detection."""

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kb_creator.contracts import Result
from kb_creator.converter import check_deps, convert_file
from kb_creator.source_profile import available_ocr_backends, is_probable_spread_page


def test_check_deps_returns_ok_when_all_ready():
    """When markitdown is importable, ok should be True."""
    result = check_deps()
    # In our venv markitdown IS installed
    assert result.ok is True
    assert result.outputs["markitdown"] is True
    assert len(result.outputs["missing"]) == 0


def test_check_deps_returns_false_when_markitdown_missing():
    """When markitdown is NOT importable, ok must be False."""
    with patch("kb_creator.converter._has_markitdown", return_value=False):
        result = check_deps()
    assert result.ok is False
    assert "markitdown" in result.outputs["missing"]


def test_check_deps_contract_fields():
    """Result must contain ready, missing, available fields."""
    result = check_deps()
    assert "ready" in result.outputs
    assert "missing" in result.outputs
    assert "available" in result.outputs


def test_scanned_pdf_without_ocr_backend_fails_closed(tmp_path):
    """A scanned PDF must not be treated as a successful conversion."""
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    profile = {
        "format": "pdf",
        "kind": "scanned_pdf",
        "requires_ocr": True,
        "page_count": 3,
        "warnings": ["PDF has little or no text layer; OCR is required before ingest"],
    }

    with patch("kb_creator.converter.profile_source", return_value=profile), \
         patch("kb_creator.converter.available_ocr_backends", return_value=[]):
        result = convert_file(source, tmp_path / "out")

    assert result.ok is False
    assert result.outputs["status"] == "blocked_quality_gate"
    assert result.outputs["quality_gate"]["failed_checks"] == ["missing_ocr_backend"]
    assert "requires OCR" in result.errors[0]
    assert not (tmp_path / "out" / "scan.md").exists()


def test_text_pdf_still_uses_markitdown(tmp_path):
    """Text-layer PDFs should keep the existing markitdown path."""
    source = tmp_path / "text.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    out_dir = tmp_path / "out"
    profile = {
        "format": "pdf",
        "kind": "text_pdf",
        "requires_ocr": False,
        "page_count": 1,
    }

    def fake_markitdown(_input, output):
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("# Text PDF\n\nThis file has enough body text for ingest.\n", encoding="utf-8")
        return True, ""

    with patch("kb_creator.converter.profile_source", return_value=profile), \
         patch("kb_creator.converter._has_markitdown", return_value=True), \
         patch("kb_creator.converter._run_markitdown", side_effect=fake_markitdown):
        result = convert_file(source, out_dir)

    assert result.ok is True
    assert result.outputs["profile"]["kind"] == "text_pdf"
    assert Path(result.outputs["md_path"]).exists()


def test_landscape_scans_are_spread_candidates_without_splitting_covers():
    """Two-page spreads should split, while rotated portrait covers should not."""
    assert is_probable_spread_page(width=736, height=566, rotation=90)
    assert not is_probable_spread_page(width=396, height=566, rotation=90)
    assert not is_probable_spread_page(width=396, height=566, rotation=0)


def test_cli_paddleocr_backend_is_detected_from_path():
    """A CLI PaddleOCR install should count as an OCR backend."""
    with patch("kb_creator.source_profile.importlib.util.find_spec", return_value=None), \
         patch("kb_creator.source_profile.shutil.which", side_effect=lambda name: "/opt/homebrew/bin/paddleocr" if name == "paddleocr" else None):
        backends = available_ocr_backends()

    assert [backend.name for backend in backends] == ["paddleocr_cli"]


def test_ocr_success_contract_is_normalized(tmp_path):
    """The converter should pass through OCR output when a backend succeeds."""
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    out_dir = tmp_path / "out"
    profile = {"format": "pdf", "kind": "scanned_spread_pdf", "requires_ocr": True}

    ocr_result = Result(
        ok=True,
        action="ocr_pdf",
        outputs={
            "status": "converted",
            "md_path": str(out_dir / "scan.md"),
            "profile": profile,
            "quality_gate": {"status": "passed", "ok": True, "failed_checks": []},
            "ocr_engine": "paddleocr",
            "page_manifest": str(tmp_path / "manifest.jsonl"),
        },
    )

    with patch("kb_creator.converter.profile_source", return_value=profile), \
         patch("kb_creator.converter.available_ocr_backends", return_value=[object()]), \
         patch("kb_creator.converter.ocr_pdf_to_markdown", return_value=ocr_result):
        result = convert_file(source, out_dir, artifacts_dir=tmp_path / "artifacts")

    assert result.ok is True
    assert result.outputs["ocr_engine"] == "paddleocr"
    assert result.outputs["quality_gate"]["status"] == "passed"
