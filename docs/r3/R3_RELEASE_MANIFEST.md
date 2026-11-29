# WO-R3-PREDEV-FIX-05 Release Manifest (`integration/r3-handoff-candidate`)

- **Work Order**: `WO-R3-PREDEV-FIX-05 — Integration Closure`
- **Generated At**: `2026-11-29T09:05:00+09:00`
- **Main Merge / Production Deploy**: **Forbidden (Not Executed)**

## Compatible Repository SHAs

| Component | Repository | Branch | Pinned SHA | Contracts | Verification |
| --- | --- | --- | --- | --- | --- |
| **AGCore** | `HyangDan2/AGPilot0005` | `integration/r3-handoff-candidate` | `48eff00` (code closure) | `r3-workflow/v1`, `dk/v1` | R3 `346 passed`, CP05+R2.1 `47 passed / xfail 0`, Full `800 passed / 1 pre-existing failed` |
| **AGTools** | `HyangDan2/AGPilot0006` | `feat/r3-workflow-extensibility` / `feat/r21-document-knowledge-engine` | `98113bc` / `1dd46f2` | `r3-capability/v1`, `dk/v1` | R3 capabilities `20 passed` |
| **Gateway** | `HyangDan2/AGPilot0010` | `feat/r3-workflow-extensibility` / `feat/r21-document-knowledge-engine` | `e317130` / `0fde95d` | `r3-gateway/v1` | Existing `38 passed` |
| **HD2AI** | `HyangDan2/AGPilot0011` | `integration/r3-handoff-candidate` | `f3d9049` (code closure) | `r3-workflow/v1`, `dk/v1` | `hd2ai-admin` `tsc -b` / `vite build` / `170/170`; `hd2ai-beta` `tsc -b` (0 errors) / `vite build` / `14/14` |

## Unverified (Requires Target/Staging Environment)
1. `bwrap` live sandbox execution (container `confines_reads=false`; fail-closed path & `protected_overlap()` verified).
2. Live Chromium 390px browser E2E against live AGCore, Gateway, and real LLM models.
3. Production auth/CSRF and `AGCORE_KNOWLEDGE_ALLOWED_SERVICES` deployment configuration.
