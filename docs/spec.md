# kb-creator Product Spec

## Positioning

`kb-creator` is a Skill-first knowledge-base builder for Obsidian-first
markdown repositories. The CLI is a deterministic runtime used by the Skill,
tests, and debugging workflows; it is not the primary user interface.

## Responsibilities

- Own KB lifecycle, source ingestion, provenance, state, registry, lint,
  health, query artifacts, and deterministic file placement.
- Use `obsidian-markdown` for wiki-writing syntax rules.
- Surface `obsidian_contract_violations` through lint instead of silently
  rewriting pages outside the companion Skill contract.

## Source Ingest Contract

- Every source is profiled before conversion.
- Text-layer PDFs may flow through markitdown.
- Scanned PDFs and image sources require OCR before `raw/sources`.
- Two-page scanned spreads must be rendered and split before OCR text assembly.
- OCR outputs must preserve page-level JSONL provenance under
  `.kb-artifacts/ocr/`.
- Missing OCR backend or failed OCR quality gates set source status to
  `blocked_quality_gate` and must not write formal raw markdown.

## State Contract

`.kb-state.json` records source profile and quality state per source:

- `profile`
- `quality_status`
- `failed_checks`
- `ocr_engine` when a backend is selected

Blocked sources remain discoverable, but compile must only consume raw markdown
that passed the ingest quality gate.
