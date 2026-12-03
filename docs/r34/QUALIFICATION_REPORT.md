# R3.4 qualification report

Decision · **HOLD** · 2026-12-03

| Package | Status | Evidence |
| --- | --- | --- |
| WP-HO | PASS | Three complete Bundles verified; original heads, clean trees and empty stashes checked. Frozen hold-out 168 and dev 94 confirmed against the archive. Missing WO restored as a private execution record. |
| WP-INFRA | HOLD | Gemini synthetic provider calls and Nano 1024-dimensional QA embedding passed. Caller data scope prevents production cutover. |
| CC-01 | Sanitized candidate | Original branch and Bundle retained. Sanitized history omits raw evidence and embedded benchmark questions; public benchmark entry point verifies external dataset SHA-256. |
| CC-02 | HOLD | Development ablation finds both ranking and gating effects. High semantic recall and answer evidence are unqualified. |
| CC-03 | HOLD | Existing verification service checks staged bytes; denied or unverified Office/HTML candidates keep the prior revision. Actual autonomous Vision/correction proof remains open. |
| CC-04 | HOLD | Durable scoped notes, incremental archive index and provider/model EMA verified locally. Model-level recall and summary fidelity remain open. |
| CC-05 | Partial | 100K uniform search passes on Pi. Gemini-to-Canvas Nginx qualification remains open. |
| CC-06 | HOLD | Focused local results available and portable CI targets four platforms. Mandatory pinned failures and rule-by-rule skip accounting remain open. |
| CC-07 | HOLD | See [known limitations](KNOWN_LIMITATIONS.md). |

| Acceptance target | Actual evidence |
| --- | --- |
| Semantic Recall@10 ≥90%; no-answer ≥95% | Historical frozen hold-out 65.7% / 83.3%, both below target |
| Citation ≥95%; grounded ≥90% | Open |
| Long-horizon fact ≥95%; critical decision 100% | Deterministic archive/context diagnostics only. Live answer acceptance open. |
| 10K RAG p95 ≤250 ms | Historical Pi results 162 ms uniform / 135 ms Zipf |
| 100K RAG p95 ≤500 ms | Pi isolated remeasurement 424.70 ms uniform, 8 measured queries; prior uniform 573.46 ms and Zipf 207.28 ms |
| 10K memory ≤300 ms; cached load ≤20 ms | Historical 70 ms and 14.5 ms. New scoped-note tests exercised persistence and isolation. |
| Canvas first content p95 ≤3 s | Historical 944 ms on isolated direct path. Current Gemini adapter smoke is a separate measurement. |
| Zero unauthorized leakage, mutation, silent loss and open P0/P1 | Scoped checks passed in the tested cases. Cross-platform, live artifact and transfer qualification remain open. |

[Evidence scope](evidence/README.md) · [Infrastructure](INFRASTRUCTURE_REALIGNMENT.md) · [Platform matrix](PLATFORM_MATRIX.md)

## WO-R34-RECOVERY-FINAL

**HOLD.** Engineering and research proceeded without waiting for the blind vault. No Blind item content entered the development process. Blind-A and Blind-B remain separately scoped. Independent evaluation requires custody restore, a frozen integrated candidate and the same test conditions for both Baseline and Candidate.

- Retrieval · The real Qwen/Gateway experiment preserved full gold-span source coverage. The best fixed Validation pool contained 23/26 gold spans. The 95% candidate gate stayed closed, so the product ranking/embedding defaults were preserved. Retrieval-level and answer-level observations remain separate.
- Memory · Explicit scoped supersession, transaction-safe historical lookup, indexed archive lineage and persist-before-public-completion were integrated. The annotated projection met 51/51 source availability and zero old sources among the eight revision cases. Actual local reference answers missed the fact and critical-decision thresholds.
- Engineering · Office candidates are staged and verified before publication; unverified edits surface partial status and preserve existing bytes. Actual reference Vision inspected all three pages of the synthetic DOCX/PPTX samples. The fully deployed Vision chain and hosted Office qualification remain open.
- Platforms · The prior recovery hosted run failed mandatory checks. Its x86_64 pinned integration suites passed 239 cases and Office P5 remained red. The latest runtime revision passed 41 focused local and 15 focused Pi cases. The revised hosted run uses the latest code pin.
- Infrastructure · No operator route or deployment change. The Nano hosted generation test stopped on timeout, and a later read-only inspection confirmed the original Chat residency after the system reboot. Cloud egress eligibility remains an explicit per-route prerequisite.

[Current limitations](KNOWN_LIMITATIONS.md) · [Recovery candidate manifest](RELEASE_MANIFEST.json) · [Platform qualification](PLATFORM_MATRIX.md)
