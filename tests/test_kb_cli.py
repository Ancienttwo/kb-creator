"""Tests for the top-level kb CLI and repository workflow."""

import json
import subprocess
import time
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kb_creator.contracts import Result
from kb_creator.kb import compile_kb, ingest_kb, init_kb, status_kb
from kb_creator.state import KBState


def test_init_kb_creates_layout(tmp_path):
    kb_root = tmp_path / "kb"
    result = init_kb(kb_root)

    assert result.ok
    assert (kb_root / "raw" / "sources").is_dir()
    assert (kb_root / "wiki" / "summaries").is_dir()
    assert (kb_root / "wiki" / "concepts").is_dir()
    assert (kb_root / "outputs" / "qa").is_dir()
    assert (kb_root / ".kb-artifacts").is_dir()
    assert (kb_root / "KB_SCHEMA.md").exists()
    assert (kb_root / "wiki" / "log.md").exists()
    assert (kb_root / "wiki" / "index.md").exists()
    schema_text = (kb_root / "KB_SCHEMA.md").read_text(encoding="utf-8")
    assert "obsidian-markdown" in schema_text
    assert "Skill" in schema_text

    state = KBState.load(kb_root)
    assert state is not None
    assert state.kb_root == str(kb_root.resolve())


def test_ingest_compile_and_status(tmp_path):
    kb_root = tmp_path / "kb"
    src_root = tmp_path / "sources"
    (src_root / "research").mkdir(parents=True)
    (src_root / "research" / "llm-notes.md").write_text(
        "# LLM Knowledge Bases\n\n## Data ingest\n\nUseful notes.\n\n## Output\n\nArtifacts.\n",
        encoding="utf-8",
    )

    init_kb(kb_root)
    ingest = ingest_kb(kb_root, src_root)
    compile_result = compile_kb(kb_root)
    status = status_kb(kb_root)

    assert ingest.ok
    assert ingest.outputs["ingested"] == 1
    assert compile_result.ok
    assert compile_result.outputs["updated_summaries"] == 1
    assert status.outputs["raw_sources"] == 1
    assert status.outputs["wiki_notes"] >= 4

    raw_copy = kb_root / "raw" / "sources" / "research" / "llm-notes.md"
    assert raw_copy.exists()
    summary_files = list((kb_root / "wiki" / "summaries" / "research").glob("*.md"))
    assert len(summary_files) == 1
    assert list((kb_root / "wiki" / "concepts").glob("*.md"))


def test_ingest_accepts_single_source_file(tmp_path):
    kb_root = tmp_path / "kb"
    source = tmp_path / "book.md"
    source.write_text("# Book\n\n## Chapter\n\nBody text.\n", encoding="utf-8")

    init_kb(kb_root)
    result = ingest_kb(kb_root, source)
    state = KBState.load(kb_root)

    assert result.ok
    assert result.outputs["ingested"] == 1
    assert (kb_root / "raw" / "sources" / "book.md").exists()
    assert state.source_dir == str(source.resolve())


def test_ingest_blocks_failed_scanned_pdf_without_raw_write(tmp_path):
    kb_root = tmp_path / "kb"
    src_root = tmp_path / "sources"
    src_root.mkdir()
    (src_root / "scan.pdf").write_bytes(b"%PDF-1.4\n")

    init_kb(kb_root)
    blocked_result = Result(
        ok=False,
        action="convert_file",
        outputs={
            "status": "blocked_quality_gate",
            "profile": {"format": "pdf", "kind": "scanned_pdf", "requires_ocr": True},
            "quality_gate": {
                "status": "blocked_quality_gate",
                "ok": False,
                "failed_checks": ["missing_ocr_backend"],
            },
        },
        errors=["scanned source requires OCR, but no supported OCR backend is available"],
    )

    with patch("kb_creator.kb.convert_file", return_value=blocked_result):
        result = ingest_kb(kb_root, src_root)

    state = KBState.load(kb_root)
    assert result.ok is False
    assert result.outputs["blocked"] == 1
    assert not (kb_root / "raw" / "sources" / "scan.md").exists()
    assert state.files["scan.pdf"]["status"] == "blocked_quality_gate"
    assert state.files["scan.pdf"]["quality_status"] == "blocked_quality_gate"
    assert state.files["scan.pdf"]["failed_checks"] == ["missing_ocr_backend"]


def test_compile_emit_workset_only_for_dirty_sources(tmp_path):
    kb_root = tmp_path / "kb"
    src_root = tmp_path / "sources"
    src_root.mkdir()
    source_path = src_root / "notes.md"
    source_path.write_text("# Notes\n\n## Topic\n\nInitial body.\n", encoding="utf-8")

    init_kb(kb_root)
    ingest_kb(kb_root, src_root)
    first_compile = compile_kb(kb_root, emit_workset=True)

    assert first_compile.ok
    workset_path = Path(first_compile.artifacts["compile_workset"])
    workset = json.loads(workset_path.read_text(encoding="utf-8"))
    assert len(workset["sources"]) == 1
    assert workset["sources"][0]["summary_page"].startswith("wiki/summaries/")

    summary_path = kb_root / workset["sources"][0]["summary_page"]
    first_mtime = summary_path.stat().st_mtime
    time.sleep(1.1)

    second_compile = compile_kb(kb_root, emit_workset=True)
    second_workset = json.loads(Path(second_compile.artifacts["compile_workset"]).read_text(encoding="utf-8"))
    assert second_compile.outputs["updated_summaries"] == 0
    assert second_compile.outputs["skipped_sources"] == 1
    assert second_workset["sources"] == []
    assert summary_path.stat().st_mtime == first_mtime

    source_path.write_text("# Notes\n\n## Topic\n\nChanged body.\n", encoding="utf-8")
    ingest_kb(kb_root, src_root)
    time.sleep(1.1)
    third_compile = compile_kb(kb_root, emit_workset=True)
    third_workset = json.loads(Path(third_compile.artifacts["compile_workset"]).read_text(encoding="utf-8"))
    state = KBState.load(kb_root)

    assert third_compile.outputs["updated_summaries"] == 1
    assert len(third_workset["sources"]) == 1
    assert "wiki/index.md" in state.files["notes.md"]["artifacts"]
    assert state.last_compile_workset == ".kb-artifacts/compile_workset.json"
    assert "compile |" in state.last_log_entry


def test_top_level_cli_emits_json(tmp_path):
    kb_root = tmp_path / "kb"
    proc = subprocess.run(
        [sys.executable, "bin/kb.py", "init", str(kb_root)],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        check=True,
    )

    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["action"] == "kb_init"
    assert payload["outputs"]["layout"]["raw"] == "raw"
