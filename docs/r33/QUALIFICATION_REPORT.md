# WO-R33-FINAL qualification report

Agent Customization, Persistent Memory & Autonomous Verification. Built on WO-PRERELEASE-01
(not yet deployed). **Not deployed; no main merge.** Date: 2026-12-02.

## Result

| Area | Result |
|---|---|
| Unit/integration suites (4 platforms) | all green — see PLATFORM_MATRIX |
| Live visual verification, real vision model (V1–V10, C1 correction, W1 workflow capability) | **12/12 in three consecutive runs** on the final code (runs 4–6) |
| Live R3.3 qualification Q1–Q12 (real model) | **11/11 pass** (Q8 = the verification set above) |
| R3.2 workflow regression W1–W5 (real model) | **5/5 pass** (W1/W2 had failed on this route in R3.2; now pass) |
| HD2AI UI on the E2E stack | Customizations, registry palette, /remember, /memory, /verify, skill save + runtime read-back, navigator rail (measured), explorer dialogs |

Live runs: Raspberry Pi (Linux ARM64), account `hd2ai-beta-qa` (systemd-run, `LoadCredential`),
isolated QA stack (AGCore + AGTools from `/var/tmp/wo-int03-uat01`), Gateway route `hd2ai-beta`
through its socket; vision model chosen by the Gateway capability (`nvidia/configured`,
`image=true`). No production service, state or configuration was touched by the runs.

## Q1–Q12

| # | Scenario | Checks (all passed) |
|---|---|---|
| Q1 | Built-in Library | manifest checksums ok, 6 skills, 7 workflows, Git/overlay in sync, Library applied to the runtime at boot |
| Q2 | Memory reused | `/remember` → project memory; next turn answers with the remembered code (`ORCHID-42`) |
| Q3 | Memory isolation | another workspace's turn does not get it; its context block is empty |
| Q4 | Restart persistence | after an AGCore restart the context and MEMORY.md index still carry it |
| Q5 | Project skill | saved → runtime registered; `/skill weekly-brief` → the model follows it (`[WB-7731]` first line); not visible from another workspace |
| Q6 | Skill learning | verified run → model extraction → valid proposal → approve → registered; not offered again |
| Q7 | Workflow library | built-in *Report Generation* with inputs stops at the approval gate, completes after approval, file written |
| Q8 | Visual verification | `run_verification_live.py` (below) |
| Q9 | Command registry | 18 commands, `/help` with `/tool-guide` alias, no `/capture`, dynamic workspace skills |
| Q10 | Export integrity | 320 rows × 48 columns: layout export (LibreOffice) and structured export both contain the last cell and far columns; `X-PDF-Content: complete` |
| Q11 | Office layout preview | LibreOffice layout pages, labelled with fidelity and renderer |
| Q12 | Security | code in a hook refused (422), secret in memory refused (422), Library change without admin refused (403) |

## Visual verification (real vision model, final code, run 6 shown; runs 4–5 identical outcomes)

| Scenario | Artifact | Expected | Verdict | Fidelity / renderer | s |
|---|---|---|---|---|---|
| V1 | 2-page PDF report, requirement "Q1–Q4 values visible" | GO | GO | layout / PyMuPDF | 5.0 |
| V2 | PDF with an empty 2nd page | NO_GO | NO_GO | layout / PyMuPDF | 6.5 |
| V3 | Markdown report | GO | GO | export / AGTools PDF | 2.0 |
| V4 | Clean HTML price table | GO | GO | layout / Chromium | 2.9 |
| V5 | HTML: text spilling out of its box, banner over text | NO_GO | NO_GO | layout / Chromium | 3.8 |
| V6 | PNG bar chart, "4 bars + Q1–Q4 labels" | GO | GO | layout / Pillow | 1.2 |
| V7 | XLSX with `#DIV/0!` | NO_GO | NO_GO (file check) | layout / LibreOffice | 2.8 |
| V8 | PPTX with a shape outside the slide | NO_GO | NO_GO (file check) | layout / LibreOffice | 3.9 |
| V9 | DOCX minutes with action table | GO | GO | layout / LibreOffice | 3.3 |
| V10 | Clean PPTX | GO | GO | layout / LibreOffice | 8.0 |
| C1 | Markdown missing a required section, auto-correct | NO_GO → GO | GO in 2 iterations; original revision kept; corrected file keeps the original table | export | 12.6 |
| W1 | Built-in *Artifact Verification* workflow (`artifact.verify`) | completed with a verdict | GO | — | — |

Evidence: `evidence/verification-live-run{1..6}.json`, rendered pages `evidence/pages/`
(e.g. `pricing-broken_html-i1-p1-NO_GO.png`, `weekly-incomplete_md-i1/i2`).

## Defects found and fixed during qualification

| Found by | Defect | Fix |
|---|---|---|
| AGTools test (Mac) | Office PDF export clipped wide tables after column 10 (rows complete, columns silently cut) | wide tables printed as labelled column bands; export never uses preview limits |
| CI Linux | Markdown capture without a Korean font raised 503 out of `/verification/capture` | reported as `fidelity: none` with a limitation |
| CI Linux | Chromium sandbox not permitted on hosted runners | CI-only opt-out; stderr carried in render failures |
| Live | Vision judge on a reasoning route hit `422` output limit / near-JSON replies | judge requests reasoning off, line format, sufficient budget; lenient parser |
| Live | Document-level requirement failed on a page that doesn't contain it | content criteria are judged per document (any page shows it) |
| Live | Required content missing everywhere reported as N/A | treated as a fail |
| Live | A single noisy model sample could flip GO to NO_GO | every visual fail is re-judged once; disagreement → UNVERIFIED |
| Live | **Correction agent dropped an existing table while adding a section** | correction sees the full current text; a correction that removes >10 % of the original lines is rejected (`correction_removed_content`) |
| Live (Q1) | Library applied only after the first workflow call | workflow stack (which applies the Library) built at startup |
| Browser | Test edit published a malformed capability name | capability names validated |
| Browser | `.agcore` internals offered as verification targets; group dot jump raced the virtualizer | filtered; group dot opens the turn list without a competing jump |
| Pi | PDF text with NBSP / LibreOffice glyph spacing broke two text assertions | tests normalise whitespace (output unchanged) |

## Variance observed (before the final fixes)

Runs 1–3 (before the content-guard) showed C1 failing 3/3 (the agent's rewrite was refused or
stopped for no progress; in one case it had removed the table — now prevented) and V9 failing 1/3
(loose requirement wording). After the fixes, runs 4–6: 12/12 ×3.

## Not covered / limits

See KNOWN_LIMITATIONS.md. Device UAT of the HD2AI release candidate on iOS/Android is part of the
deployment plan (after Beta assignment).
