"""OCR pipeline for scanned sources.

The implementation is deliberately provider-shaped: each page result carries
the same contract regardless of whether PaddleOCR, Tesseract, or a future
remote provider produced it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from kb_creator.contracts import Result, log
from kb_creator.source_profile import OCRBackend, available_ocr_backends, cjk_count, quality_gate_for_markdown


def render_pdf_pages(pdf_path: Path, pages_dir: Path, dpi: int = 300) -> list[Path]:
    """Render a PDF to PNG pages with poppler's ``pdftoppm``."""
    if not shutil.which("pdftoppm"):
        raise RuntimeError("pdftoppm not found; install poppler before OCR")
    pages_dir.mkdir(parents=True, exist_ok=True)
    prefix = pages_dir / "page"
    proc = subprocess.run(
        ["pdftoppm", "-png", "-r", str(dpi), str(pdf_path), str(prefix)],
        capture_output=True,
        text=True,
        timeout=1800,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"pdftoppm failed: {(proc.stderr or '').strip()[-500:]}")
    return sorted(pages_dir.glob("page-*.png"))


def split_spread_image(image_path: Path, out_dir: Path) -> list[tuple[str, Path]]:
    """Split a rendered spread into left/right images."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("Pillow is required for split-page OCR") from exc

    out_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(image_path) as image:
        width, height = image.size
        mid = width // 2
        left = image.crop((0, 0, mid, height))
        right = image.crop((mid, 0, width, height))
        left_path = out_dir / f"{image_path.stem}-left.png"
        right_path = out_dir / f"{image_path.stem}-right.png"
        left.save(left_path)
        right.save(right_path)
    return [("left", left_path), ("right", right_path)]


def _is_rendered_spread(image_path: Path) -> bool:
    """Decide split behavior from the rendered page image itself."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("Pillow is required for split-page OCR") from exc

    with Image.open(image_path) as image:
        if not image.height:
            return False
        return (image.width / image.height) >= 1.2


def _parse_paddleocr_result(result_path: Path) -> tuple[str, float]:
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    texts = [str(text).strip() for text in payload.get("rec_texts") or [] if str(text).strip()]
    scores: list[float] = []
    for score in payload.get("rec_scores") or []:
        try:
            scores.append(float(score))
        except (TypeError, ValueError):
            continue
    confidence = sum(scores) / len(scores) if scores else 0.0
    return "\n".join(texts).strip(), round(confidence, 4)


def _ocr_images_with_paddleocr_cli(image_paths: list[Path], run_dir: Path) -> dict[Path, tuple[str, float, list[str]]]:
    """Run PaddleOCR 3.x CLI once for a batch of images and parse JSON output."""
    if not image_paths:
        return {}

    paddleocr = shutil.which("paddleocr")
    if not paddleocr:
        raise RuntimeError("paddleocr CLI not found on PATH")

    input_dir = run_dir / "paddleocr-cli-input"
    output_dir = run_dir / "paddleocr-cli-output"
    stdout_path = run_dir / "paddleocr-cli.stdout.log"
    stderr_path = run_dir / "paddleocr-cli.stderr.log"
    shutil.rmtree(input_dir, ignore_errors=True)
    shutil.rmtree(output_dir, ignore_errors=True)
    input_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    flat_to_original: dict[str, Path] = {}
    for index, image_path in enumerate(image_paths, start=1):
        flat_name = f"{index:05d}-{image_path.stem}{image_path.suffix.lower()}"
        flat_path = input_dir / flat_name
        try:
            flat_path.symlink_to(image_path)
        except OSError:
            shutil.copy2(image_path, flat_path)
        flat_to_original[flat_path.stem] = image_path

    command = [
        paddleocr,
        "ocr",
        "-i",
        str(input_dir),
        "--save_path",
        str(output_dir),
        "--lang",
        os.environ.get("KB_PADDLEOCR_LANG", "ch"),
        "--ocr_version",
        os.environ.get("KB_PADDLEOCR_VERSION", "PP-OCRv5"),
        "--device",
        os.environ.get("KB_PADDLEOCR_DEVICE", "cpu"),
    ]
    timeout = max(1800, len(image_paths) * 90)
    with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
        proc = subprocess.run(command, stdout=stdout, stderr=stderr, text=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        stderr_tail = stderr_path.read_text(encoding="utf-8", errors="ignore")[-800:]
        raise RuntimeError(f"paddleocr CLI failed with exit {proc.returncode}: {stderr_tail}")

    results: dict[Path, tuple[str, float, list[str]]] = {}
    for result_path in output_dir.rglob("*_res.json"):
        stem = result_path.name.removesuffix("_res.json")
        original = flat_to_original.get(stem)
        if not original:
            continue
        text, confidence = _parse_paddleocr_result(result_path)
        results[original] = (text, confidence, [])

    for generated in output_dir.iterdir():
        if generated.is_file() and not generated.name.endswith("_res.json"):
            generated.unlink()

    for image_path in image_paths:
        if image_path not in results:
            results[image_path] = ("", 0.0, [f"missing PaddleOCR result for {image_path.name}"])
    return results


def _prune_unreferenced_images(root: Path, keep_paths: set[Path]) -> None:
    """Remove intermediate PNGs that are not referenced by page_manifest."""
    keep = {path.resolve() for path in keep_paths if path.exists()}
    for image_path in root.rglob("*.png"):
        if image_path.resolve() not in keep:
            image_path.unlink()


def _ocr_image_with_tesseract(image_path: Path) -> tuple[str, float]:
    proc = subprocess.run(
        ["tesseract", str(image_path), "stdout", "-l", "chi_sim+chi_tra", "--psm", "6"],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"tesseract failed: {(proc.stderr or '').strip()[-300:]}")
    text = proc.stdout.strip()
    confidence = 0.5 if text else 0.0
    return text, confidence


def _ocr_image_with_paddleocr(image_path: Path, engine: Any | None = None) -> tuple[str, float]:
    if engine is None:
        from paddleocr import PaddleOCR

        engine = PaddleOCR(use_angle_cls=True, lang="ch", show_log=False)
    raw = engine.ocr(str(image_path), cls=True)
    lines: list[str] = []
    scores: list[float] = []
    for page in raw or []:
        for item in page or []:
            if len(item) < 2:
                continue
            text_score = item[1]
            if not text_score or len(text_score) < 2:
                continue
            text = str(text_score[0]).strip()
            if text:
                lines.append(text)
            try:
                scores.append(float(text_score[1]))
            except (TypeError, ValueError):
                pass
    confidence = sum(scores) / len(scores) if scores else 0.0
    return "\n".join(lines).strip(), round(confidence, 4)


def _ocr_image(image_path: Path, backend: OCRBackend, paddle_engine: Any | None = None) -> tuple[str, float]:
    if backend.name == "paddleocr":
        return _ocr_image_with_paddleocr(image_path, paddle_engine)
    if backend.name == "paddleocr_cli":
        result = _ocr_images_with_paddleocr_cli([image_path], image_path.parent / ".paddleocr-cli")
        text, confidence, warnings = result[image_path]
        if warnings:
            raise RuntimeError("; ".join(warnings))
        return text, confidence
    if backend.name == "tesseract":
        return _ocr_image_with_tesseract(image_path)
    raise RuntimeError(f"OCR backend {backend.name!r} is not implemented in local runtime")


def ocr_pdf_to_markdown(
    pdf_path: Path,
    output_path: Path,
    profile: dict[str, Any],
    artifacts_dir: Path,
    backend_name: str | None = None,
) -> Result:
    """OCR a scanned PDF and write normalized markdown plus JSONL artifacts."""
    backends = [b for b in available_ocr_backends() if b.available]
    if backend_name:
        backends = [b for b in backends if b.name == backend_name]
    if not backends:
        return Result(
            ok=False,
            action="ocr_pdf",
            inputs={"input": str(pdf_path)},
            outputs={
                "status": "blocked_quality_gate",
                "profile": profile,
                "available_ocr_backends": [],
            },
            errors=["scanned PDF requires OCR, but no local OCR backend is available"],
        )

    backend = backends[0]
    run_dir = artifacts_dir / "ocr" / pdf_path.stem
    pages_dir = run_dir / "rendered-pages"
    split_dir = run_dir / "split-pages"
    manifest_path = run_dir / "page_manifest.jsonl"
    run_dir.mkdir(parents=True, exist_ok=True)

    try:
        rendered_pages = render_pdf_pages(pdf_path, pages_dir)
    except Exception as exc:
        return Result(
            ok=False,
            action="ocr_pdf",
            inputs={"input": str(pdf_path)},
            outputs={"status": "blocked_quality_gate", "profile": profile, "ocr_engine": backend.name},
            errors=[str(exc)],
        )

    paddle_engine = None
    if backend.name == "paddleocr":
        try:
            from paddleocr import PaddleOCR

            paddle_engine = PaddleOCR(use_angle_cls=True, lang="ch", show_log=False)
        except Exception as exc:
            return Result(
                ok=False,
                action="ocr_pdf",
                inputs={"input": str(pdf_path)},
                outputs={"status": "blocked_quality_gate", "profile": profile, "ocr_engine": backend.name},
                errors=[f"failed to initialize PaddleOCR: {exc}"],
            )

    page_jobs: list[tuple[int, str, Path]] = []
    for pdf_index, rendered in enumerate(rendered_pages, start=1):
        if profile.get("kind") == "scanned_spread_pdf" and _is_rendered_spread(rendered):
            try:
                work_images = split_spread_image(rendered, split_dir / f"pdf-{pdf_index:04d}")
            except Exception as exc:
                return Result(
                    ok=False,
                    action="ocr_pdf",
                    inputs={"input": str(pdf_path)},
                    outputs={"status": "blocked_quality_gate", "profile": profile, "ocr_engine": backend.name},
                    errors=[str(exc)],
                )
        else:
            work_images = [("page", rendered)]
        for side, image_path in work_images:
            page_jobs.append((pdf_index, side, image_path))

    cli_results: dict[Path, tuple[str, float, list[str]]] = {}
    if backend.name == "paddleocr_cli":
        try:
            cli_results = _ocr_images_with_paddleocr_cli([image for _, _, image in page_jobs], run_dir)
        except Exception as exc:
            return Result(
                ok=False,
                action="ocr_pdf",
                inputs={"input": str(pdf_path)},
                outputs={"status": "blocked_quality_gate", "profile": profile, "ocr_engine": backend.name},
                errors=[str(exc)],
            )

    page_records: list[dict[str, Any]] = []
    markdown_parts = [
        f"# {pdf_path.stem}",
        "",
        "<!-- ocr_page_manifest: page_manifest.jsonl -->",
        "",
    ]
    for pdf_index, side, image_path in page_jobs:
        warnings: list[str] = []
        if backend.name == "paddleocr_cli":
            text, confidence, warnings = cli_results.get(
                image_path,
                ("", 0.0, [f"missing PaddleOCR result for {image_path.name}"]),
            )
        else:
            try:
                text, confidence = _ocr_image(image_path, backend, paddle_engine)
            except Exception as exc:
                text, confidence = "", 0.0
                warnings.append(str(exc))
                log(f"OCR failed for {image_path.name}: {exc}")
        record = {
            "pdf_page": pdf_index,
            "side": side,
            "image_path": str(image_path),
            "text": text,
            "confidence": confidence,
            "cjk_chars": cjk_count(text),
            "warnings": warnings,
        }
        page_records.append(record)
        markdown_parts.extend([
            f"## PDF {pdf_index} {side}",
            "",
            text,
            "",
        ])

    manifest_path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in page_records) + "\n",
        encoding="utf-8",
    )
    _prune_unreferenced_images(run_dir, {image for _, _, image in page_jobs})
    markdown = "\n".join(markdown_parts).strip() + "\n"
    quality = quality_gate_for_markdown(markdown, profile)
    if not quality["ok"]:
        return Result(
            ok=False,
            action="ocr_pdf",
            inputs={"input": str(pdf_path)},
            outputs={
                "status": "blocked_quality_gate",
                "profile": profile,
                "quality_gate": quality,
                "ocr_engine": backend.name,
                "page_manifest": str(manifest_path),
            },
            errors=[f"OCR quality gate failed: {', '.join(quality['failed_checks'])}"],
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(markdown, encoding="utf-8")
    return Result(
        ok=True,
        action="ocr_pdf",
        inputs={"input": str(pdf_path), "output": str(output_path)},
        outputs={
            "status": "converted",
            "md_path": str(output_path),
            "profile": profile,
            "quality_gate": quality,
            "ocr_engine": backend.name,
            "page_manifest": str(manifest_path),
            "page_count": len(page_records),
        },
    )


def ocr_image_to_markdown(
    image_path: Path,
    output_path: Path,
    profile: dict[str, Any],
    artifacts_dir: Path,
    backend_name: str | None = None,
) -> Result:
    """OCR a single image source and write normalized markdown."""
    backends = [b for b in available_ocr_backends() if b.available]
    if backend_name:
        backends = [b for b in backends if b.name == backend_name]
    if not backends:
        return Result(
            ok=False,
            action="ocr_image",
            inputs={"input": str(image_path)},
            outputs={"status": "blocked_quality_gate", "profile": profile},
            errors=["image source requires OCR, but no local OCR backend is available"],
        )

    backend = backends[0]
    run_dir = artifacts_dir / "ocr" / image_path.stem
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = run_dir / "page_manifest.jsonl"
    paddle_engine = None
    if backend.name == "paddleocr":
        try:
            from paddleocr import PaddleOCR

            paddle_engine = PaddleOCR(use_angle_cls=True, lang="ch", show_log=False)
        except Exception as exc:
            return Result(
                ok=False,
                action="ocr_image",
                inputs={"input": str(image_path)},
                outputs={"status": "blocked_quality_gate", "profile": profile, "ocr_engine": backend.name},
                errors=[f"failed to initialize PaddleOCR: {exc}"],
            )

    try:
        if backend.name == "paddleocr_cli":
            cli_result = _ocr_images_with_paddleocr_cli([image_path], run_dir)
            text, confidence, warnings = cli_result.get(
                image_path,
                ("", 0.0, [f"missing PaddleOCR result for {image_path.name}"]),
            )
            if warnings:
                raise RuntimeError("; ".join(warnings))
        else:
            text, confidence = _ocr_image(image_path, backend, paddle_engine)
    except Exception as exc:
        return Result(
            ok=False,
            action="ocr_image",
            inputs={"input": str(image_path)},
            outputs={"status": "blocked_quality_gate", "profile": profile, "ocr_engine": backend.name},
            errors=[str(exc)],
        )

    record = {
        "pdf_page": None,
        "side": "image",
        "image_path": str(image_path),
        "text": text,
        "confidence": confidence,
        "cjk_chars": cjk_count(text),
        "warnings": [],
    }
    manifest_path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    markdown = f"# {image_path.stem}\n\n<!-- ocr_page_manifest: page_manifest.jsonl -->\n\n{text.strip()}\n"
    quality = quality_gate_for_markdown(markdown, profile)
    if not quality["ok"]:
        return Result(
            ok=False,
            action="ocr_image",
            inputs={"input": str(image_path)},
            outputs={
                "status": "blocked_quality_gate",
                "profile": profile,
                "quality_gate": quality,
                "ocr_engine": backend.name,
                "page_manifest": str(manifest_path),
            },
            errors=[f"OCR quality gate failed: {', '.join(quality['failed_checks'])}"],
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(markdown, encoding="utf-8")
    return Result(
        ok=True,
        action="ocr_image",
        inputs={"input": str(image_path), "output": str(output_path)},
        outputs={
            "status": "converted",
            "md_path": str(output_path),
            "profile": profile,
            "quality_gate": quality,
            "ocr_engine": backend.name,
            "page_manifest": str(manifest_path),
            "page_count": 1,
        },
    )
