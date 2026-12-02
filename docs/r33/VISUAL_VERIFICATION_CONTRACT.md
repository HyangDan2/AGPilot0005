# Visual verification contract (WO-R33 WP-06)

Closed loop, no Computer Use:

```
criteria (frozen) → resolve artifact revision → deterministic checks → render & capture
  → vision judge → verdict → [NO_GO and auto-correct] correction (new revision) → re-verify
```

## Verdicts

| Verdict | Meaning |
|---|---|
| `GO` | every required criterion passed **and** at least one required deterministic check passed |
| `NO_GO` | a required criterion failed (file check or rendered page) |
| `UNVERIFIED` | a required criterion could not be decided: no renderer, no vision model, unclear answer, capture of another revision |
| `NOT_APPLICABLE` | no criterion applies |

Vision success alone never yields `GO`. A structured preview is never used as layout evidence.

## Criteria (frozen before execution, SHA-256 recorded)

Per artifact type defaults (file opens; PPTX slides present + shapes within slide + no visual
overflow; DOCX content + clean page layout; XLSX no formula errors + readable cells; PDF pages +
legible; Markdown/HTML structure/render; image decodes) + workflow definition criteria + one
criterion per requirement line from the user (visual words → `visual`, otherwise `content`).
`method` is `deterministic` (decided by AGTools file checks) or `vision`.

## Render & Capture (AGTools `POST /verification/capture`)

| Artifact | Renderer | Fidelity |
|---|---|---|
| PDF | PyMuPDF raster | layout |
| DOCX/XLSX/PPTX | LibreOffice headless → PDF → raster (isolated profile, timeout) | layout (`none` + limitation when not installed) |
| HTML | Chromium headless print, network mapped away | layout |
| Markdown / text / Canvas text | AGTools content PDF (export path) | export |
| Image | pass-through (resized) | layout |
| Web UI (loopback/allow-listed URL) | Chromium viewport screenshot | viewport |

Limits (Library rules): `verification.max_render_pages` 12, `verification.max_image_px` 1600,
`verification.max_iterations` 3, `verification.timeout_seconds` 300.

## Evidence (per iteration, `GET /api/v1/verification/runs/{id}`)

artifact `file_id`, `revision`, `content_hash`; render mode, fidelity, renderer name and version,
page count, captured pages, truncation, limitation; per page: number, size, SHA-256, stored image
(`GET …/evidence/{name}`); vision model id and capability source (Gateway), per-page verdicts and
issues; per-criterion status, evidence text and pages; timeline of steps. The capture's
`source_sha256` must equal the revision's `content_hash`, otherwise visual criteria stay unverified.

## Vision

AGTools `POST /verification/judge` calls the Gateway route bound in
`KNOWLEDGE_VISION_CAPABILITY_FILE` (Gateway capability snapshot; no model names in code). No
vision binding → `available: false`; OCR is **not** a substitute for a visual verdict. Artifacts
are sent only to that Gateway route.

## Correction

Only with `auto_correct: true` (UI checkbox; never for the `artifact.verify` workflow capability).
The Omni agent is asked to rewrite **only** the target file at the same path (new revision; the
original revision stays in history). The loop stops on: verdict ≠ NO_GO, same failed criteria
twice, unchanged content hash, a correction that changed any other file
(`correction_unexpected_side_effects`), a correction that changed nothing, max iterations, timeout.

## Surfaces

`/verify [requirements]` in HD2AI (dialog → workbench timeline with clickable page evidence),
`POST /api/v1/verification/runs` (`wait` for synchronous use), and the `artifact.verify`
capability (read-only, tool-profile and workspace gated) used by the built-in
*Artifact Verification* workflow.
