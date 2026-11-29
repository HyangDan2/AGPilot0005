# WO-INT-01 Unified Engine Release Manifest (`integration/r3-handoff-candidate`)

- **Work Order**: `WO-INT-01 — Unified Engine Final Integration`
- **Generated At**: `2026-11-29T10:05:00+09:00`
- **Main Merge / Production Deploy**: **Forbidden (Not Executed)**

## Compatible Repository SHAs (Single Runnable Candidate)

| Component | Repository | Branch | Pinned Code SHA | Contracts | Verification |
| --- | --- | --- | --- | --- | --- |
| **AGCore** | `HyangDan2/AGPilot0005` | `integration/r3-handoff-candidate` | `bf53158` | `r3-workflow/v1`, `r3-office/v1`, `dk/v1` | Full `869 passed, 1 skipped, 1 pre-existing failed (test_add_02), 0 xfailed` |
| **AGTools** | `HyangDan2/AGPilot0006` | `integration/r3-handoff-candidate` | `9509899` | `r3-capability/v1`, `r3-office/v1`, `dk/v1` | R3 capabilities `21 passed (38 specs)`, Full `138 passed, 2 pre-existing failed` |
| **Gateway** | `HyangDan2/AGPilot0010` | `integration/r3-handoff-candidate` | `9932d82` | `r3-gateway/v1` | Auth/Embedding/Vision/Capabilities `67 passed`, Full `79 passed, 3 skipped` |
| **HD2AI** | `HyangDan2/AGPilot0011` | `integration/r3-handoff-candidate` | `b77f294` | `r3-workflow/v1`, `dk/v1` | `hd2ai-admin` `170/170`, `hd2ai-beta` `tsc -b` (0 errors) / `14/14` |

## Unverified (Requires Staging / Target Environment)
1. Live multi-process AGCore ↔ AGTools ↔ Gateway HTTP smoke with `python-docx`/`openpyxl`/`python-pptx` installed.
2. `bwrap` live sandbox execution in a namespace-capable host.
3. Live Chromium 390px E2E + production auth/CSRF + real LLM/Embedding/Vision model calls.
