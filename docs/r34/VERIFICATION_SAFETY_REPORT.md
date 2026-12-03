# WO-R34 — Verification & Safe Correction (WP-06 / FIX-03)

Part 1 (this section) is the Stage A contract for freeze. Part 2 (results) is filled at Stage E.

## 1. R3.3 as found

| Area | R3.3 behaviour | Risk |
|---|---|---|
| Gate | Verification runs only when called (`/verify`, `artifact.verify` workflow step). Agent runs that create documents never verify on their own. | unverified artifacts presented as done |
| Applicability | `aggregate()` returns `NOT_APPLICABLE` when no criterion applies; when vision is required but the vision route is down, criteria become `unverified` → `UNVERIFIED` (correct), but an artifact *kind* with no renderer short-circuits to `NOT_APPLICABLE` | required-but-unavailable can look like "nothing to check" |
| Correction | The corrector agent **writes a new revision directly**; `removed_content` (< 90 % lines kept) and side-effect checks run **after** the write; a failed check leaves the bad revision as the current file (original only in history) | unreviewed mutation becomes current |
| Coverage | `verification.max_render_pages = 12`; pages 13+ are not captured; report does not state page coverage against document length | false confidence |
| Structured data | DOCX/XLSX/PPTX checked by render + vision; no cell/table/formula/slide-count integrity diff between original and correction | silent data change |
| Judge | fail confirmed by second judgement (R3.3); no budget across runs | cost runaway on loops |

## 2. Contract (R3.4)

### 2.1 Gate (agent + workflow runtime)

After a run produces or modifies an artifact (`artifact.created/updated`), the runtime evaluates
**applicability** with zero tokens (rule table on kind, size, user request, project settings):

| Rule | Result |
|---|---|
| kind ∈ {md, html, docx, xlsx, pptx, pdf} and user/project asked for verification, or project setting `verification.auto = true` | required |
| artifact is a scratch/temp path, or < 200 bytes, or a pure data export (json/csv) | not_applicable (stated reason) |
| otherwise | optional (offered, not run) |

**Availability** is separate (FIX-03): required + capture/vision unavailable → `UNVERIFIED` with
reason (`renderer_unavailable`, `vision_route_unavailable`, `budget_exhausted`), never
`NOT_APPLICABLE`, never `GO`. The approved separate vision route (`agtools-vision-capability.json`)
may be used; no new external model.

Zero-token rule: the gate itself never calls a model. Model calls happen only inside a run the gate
started, within the correction budget (§2.5).

### 2.2 Transactional correction

```
streaming ──► staged ──► committed
                 │   └─► discarded      (any integrity check fails, or user rejects)
                 └─────► human_review   (verdict improved but a required check is unverified,
                                         or budget exhausted)
```

* The corrector writes into a **staged revision** (workspace draft: a sibling `.agcore/staging/<run>/…`
  path invisible to retrieval and the user's file list), never into the live file.
* Integrity checks (§2.3) + re-verification run on the staged copy.
* `committed` = atomic write of staged bytes as the next revision with
  `expected_content_hash` = the original's hash (conflict → `human_review`, never overwrite a user's
  concurrent edit).
* `discarded` deletes the staged copy; the live file is byte-identical to before (test: hash equal).
* Every transition is an event (`verification.state`) and in the evidence record.

### 2.3 Structured integrity (original vs staged)

| Format | Must hold (unless the failing criterion is exactly about it) |
|---|---|
| Markdown | ≥ 90 % original non-empty lines kept (R3.3), headings set ⊇ original, tables: same column count, row count ≥ original, code fences balanced |
| HTML | parses; element count of `table/tr/img/a/script` not reduced; no new `<script>`/event handlers/external URLs |
| DOCX | paragraph text ≥ 90 % kept; table count and each table's row×col not reduced; images count kept |
| XLSX | sheet set equal; every original non-empty cell value/formula unchanged except cells named in the fix plan; no formula → value replacement |
| PPTX | slide count kept; per-slide text ≥ 90 % kept; images kept |

### 2.4 Coverage

Report `coverage = {mode: document|all_pages|selected_pages, pages_total, pages_checked, batches}`.
The 12-page cap becomes a **batch size**: all pages are captured in batches (default 12) up to a
per-run page budget (default 60; configurable). Beyond the budget → `selected_pages` with the list,
and the verdict cannot be `GO` for `all_pages` criteria (→ `UNVERIFIED`).

### 2.5 Budget & judge stability

Per run: `max_iterations` (3), `max_judge_calls` (8), `max_correction_calls` (2), wall-clock 300 s.
Fail → second judgement (R3.3); disagreement → `unclear` → `UNVERIFIED`. Same failures twice → stop.

## 3. Stage E evidence to produce

Office/HTML autonomous correction runs on the live route (md, html, docx, xlsx, pptx): seeded defect →
staged fix → integrity → commit; plus negative cases: corrector deletes a table (discarded, live hash
unchanged), vision route down (UNVERIFIED), concurrent user edit (human_review), 30-page document
(all_pages coverage in batches).

## Automatic candidate preflight

The runtime uses the staged artifact type to determine applicability. The absence of a renderer, an approved Vision service binding or a verified result is represented as UNVERIFIED. General chat has no new classification or verification model call. Basic text/JSON/CSV use deterministic checks. For layout-sensitive formats, configured service grants permit the existing capture-and-judge flow. Grant source is the trusted Library rule `verification.autonomous_vision_services`.

The ordinary validated Workspace creation tools and the Workflow workspace-write bridge check the candidate before promotion. Office bytes are generated once and staged in memory before the existing atomic save. An authenticated writable Workspace is required before any external verification. A failed candidate is not promoted, outstanding verified-content hashes are checked on overwrite, and read-back stays a separate integrity check. Required visual passes on incomplete page coverage cannot yield GO. Scope checks include service identity for stored evidence and run reads.

The existing explicit correction transaction remains available. Complete automatic correction and re-verification across all Workflow output transports, and real Vision output in the automatic preflight, need separate live evidence.

## Recovery Final

Agent Office edits stage output bytes before any workspace publication. The guarded tool path checks the staged revision and commits through the existing collision guard after GO. The same verification service guards text patch candidates. NO_GO and UNVERIFIED tool outcomes remain partial in REST and SSE. Tests exercised source/hash preservation and a blocked canonical write. The separate real-engine tests reopened DOCX/PPTX outputs and preserved spreadsheet formulas.

Pi AGTools/LibreOffice rendered one DOCX page and two PPTX pages. An offline reference Vision judge ran on all three and the staging gate returned GO for both candidates. This attests that the capture and gate accepted complete visual evidence under the reference setup. Deployed Gateway Vision, real agent-driven correction, and all workflow write transports still require end-to-end qualification.

An additional isolated Office transaction used a two-slide PPTX with an out-of-bounds shape. The existing preflight produced NO_GO. A deterministic correction callback changed the staged PPTX geometry, and the same real reference Vision examined both pages before and after the edit. Re-verification produced GO and committed revision 2 with revision 1 preserved byte-for-byte. Four actual Vision calls ran. The first, concurrent attempt timed out and left revision 1 untouched. This is scoped evidence for the transaction and a layout correction. Product agent correction, deployed Vision and hosted Office BYOK remain separate release gates.
