# WO-INT-01 Unified Engine Release Manifest (`integration/r3-handoff-candidate`)

- **Work Order**: `WO-INT-01 — Unified Engine Final Integration` (updated by `WO-INT-02 — WP-01`)
- **Generated At**: `2026-11-29T10:05:00+09:00` · **WP-01 update**: `2026-11-29T15:45:00+09:00`
- **Main Merge / Production Deploy**: **Forbidden (Not Executed)**

## Compatible Repository SHAs (Single Runnable Candidate)

The SHA column names the last code commit each WP-01 verdict was measured on; the WP-01 commit
of each repository sits directly on top of it (same branch) and changes only what the WP-01
section below lists. The commit carrying this manifest is the WP-01 commit of `AGPilot0005`.

| Component | Repository | Branch | Pinned Code SHA | Contracts | Verification |
| --- | --- | --- | --- | --- | --- |
| **AGCore** | `HyangDan2/AGPilot0005` | `integration/r3-handoff-candidate` | `bf53158` + WP-01 | `r3-workflow/v1`, `r3-office/v1`, `dk/v1` | Full `896 passed, 1 skipped, 0 failed, 0 xfailed` |
| **AGTools** | `HyangDan2/AGPilot0006` | `integration/r3-handoff-candidate` | `9509899` + WP-01 | `r3-capability/v1`, `r3-office/v1`, `dk/v1` | Full `141 passed, 0 failed` |
| **Gateway** | `HyangDan2/AGPilot0010` | `integration/r3-handoff-candidate` | `9932d82` + WP-01 | `r3-gateway/v1` | Full `83 passed, 2 skipped (deployment-only ops scripts), 0 failed` |
| **HD2AI** | `HyangDan2/AGPilot0011` | `integration/r3-handoff-candidate` | `b77f294` | `r3-workflow/v1`, `dk/v1` | `hd2ai-admin` `170/170`, `hd2ai-beta` `tsc -b` (0 errors) / `14/14` |

Dependency lock: `docs/r3/DEPENDENCY_LOCK.txt` in each repository records the exact
environment (`/workspace/.venv-r2canvas`, Python 3.12.16, `pip freeze`) every verdict above
was produced in.

## WP-01 — residual defects closed

### 3.1 Evidence coverage (`AGPilot0005` `app/workflow/evidence.py`)

| Defect | Before | After |
| --- | --- | --- |
| Early return on a `citation_ref` that matched a hit identity | a hit carrying only that address was `covered` — the identity/type/revision/body verdict never ran | removed; a citation reference is never an identity substitute and every verdict runs all four checks |
| Same filename credited a different document | a declaration with `id=doc_1, title=a.pdf` was covered by `document_id=doc_9, name=a.pdf` | a declaration that names an id is matched on that id only; the name/path fallback exists only for a declaration with no id |
| A pinned revision credited by an unnamed hit | `revision=2` declaration covered by a hit with no revision | `failed` / `revision_unverified` |
| Same id, different revision | already `revision_mismatch` (unchanged) | unchanged |
| Empty body / metadata only | already `evidence_body_missing` (unchanged) | unchanged, now asserted together with the cases above |

Aggregation and surfaces: `requested/covered/missing/failed` plus `missing_references` and
`reasons` are derived from the entries, and the REST snapshot, the SSE terminal frame, the
checkpoint, the agent view (`status=partial`) and the trajectory metadata all carry the same
projection — asserted end to end with one covered, one `evidence_body_missing` and one missing
source (`tests/test_r3_wp01_residual_closure.py::TestWp01CoverageSurfaces`).

### 3.2 Office adapter authentication (`AGPilot0005` `app/workflow/office_adapter.py`)

Before: every root received one shared credential path and only `X-HD2Lab-*` headers. AGTools
authenticates with `X-Service-Token`/`Authorization` and reads `X-Owner-Id`/`X-Tenant-Id`, so
an AGTools call ran as `default_user` in `default_tenant` (its fallback) with no credential at
all. After:

* **Per-service authentication** — `service_tokens={"agcore": …, "agtools": …}`: each capability
  is called with the credential of the service that owns it (`X-Service-Token`), never the
  other service's. A token may be a provider callable, so a rotation is re-read per call.
* **Per-service identity vocabulary** — `SERVICE_IDENTITY_HEADERS`: AGCore gets
  `X-HD2Lab-Tenant/User/Service/Workspace/Conversation`, AGTools gets
  `X-Owner-Id`/`X-Tenant-Id`/`X-Access-Scope` plus the R3 aliases its office router already
  honours. Discovery and health requests use the same profile.
* **Fail-closed credentials** — once per-service credentials are configured, a missing,
  expired or unreadable credential raises `credential_missing`/`credential_unavailable`
  **before** any request is built; `401`/`403` from either service raises
  `credential_rejected` with no retry and no re-route to the other service root.
* **Scope cannot be restated** — `SCOPE_OVERRIDE_KEYS`: a plan step body or model-produced
  argument naming a tenant/owner/service/role/token/header is refused with
  `scope_override_rejected`; `AdapterCallScope.extra_headers` can no longer override a verified
  identity header (reserved names are dropped). Only the server-side `ExecutionScope` decides
  attribution.
* **Discovery ↔ execution** — only a capability the owning service confirmed in its
  `r3-office/v1` manifest runs after `refresh_capabilities`; a failed discovery (`401`) leaves
  the capability set empty, so nothing executes, and the refused call sends no request.

### 3.3 Pre-existing regressions

| Suite | Failure | Root cause | Resolution |
| --- | --- | --- | --- |
| AGCore `test_add_02` | `AttributeError: '_DummyNoop' object has no attribute 'create'` | **Test fixture**: durable analysis is gated by `AGCORE_DURABLE_ANALYSIS_SERVICES`; the test never enabled it for `hd2ai-beta`, so `AnalysisServices.create` took the legacy path the test forbids | fixture: service allowlist enabled for the test, and the legacy dummy now raises `legacy_analysis_fallback_used` so the durable path is proven, not assumed |
| AGTools `test_root_page` | `'문서 색인 관리' not in …` | **Stale assertion**: `4a28962` renamed the console to the AGTools admin shell (`AGTools · HD2Lab`, queue view) and the test kept the old title | assertion updated to the console's current contract (queue view + JS asset), not weakened |
| AGTools `test_search_engine` | `502` from the admin test search | **Test fixture**: the provider double's signature predates the `category`/`time_range`/`max_snippet_chars` keyword arguments, so both providers raised `TypeError` | double accepts `**kwargs` |
| AGTools web search rate limit | (exposed by the fixed fixture) public tenant got `200` on a cached answer after its RPM was spent | **Product defect**: the shared TTL cache was read before the per-tenant rate limit, so a public caller could search without limit off one cached answer | rate limit charged before the cache read; regression test `test_a_cached_answer_is_still_charged_against_the_rate_limit` |
| Gateway 3 SKIPs | `test_release`, `test_socket_mode`, `test_startup_repair` | **Deployment artifacts outside this checkout**: `ai_gateway_release.py`/`ai_gateway_startup_repair.py` are `Server-HQ/scripts` ops scripts (`/var/www/scripts` on the host); `socket_mode.py` is product code that also ships in this repository | `socket_mode.py` tests now run against the in-repo module (4 tests, PASS); the two ops-script modules stay skipped here but are runnable via `AIGW_DEPLOYMENT_SCRIPTS=/path/to/Server-HQ/scripts` and pass (6/6) against the real scripts |

## Unverified (Requires Staging / Target Environment)
1. Live multi-process AGCore ↔ AGTools ↔ Gateway HTTP smoke with `python-docx`/`openpyxl`/`python-pptx` installed.
2. `bwrap` live sandbox execution in a namespace-capable host.
3. Live Chromium 390px E2E + production auth/CSRF + real LLM/Embedding/Vision model calls.
