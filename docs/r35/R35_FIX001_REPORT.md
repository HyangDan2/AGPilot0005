# HDAI R3.5-FIX001 — Architecture Integrity & Autonomous Agent Product Integration Report (`WO-R35-FIX001`)

- **Branch**: `feat/r35-fix001` (off `feat/r35-autonomous-agent` `60e0aa0`)
- **Tested Product SHA**: `d8b79d624bed83ed629112dc0a0a40e1d5796527`
- **Main Merge / Production Deployment**: **HOLD**

## 1. FIX-001 ~ FIX-008 Closure Summary
- **FIX-001 (Unified Agent Entrypoint)**: Removed regex-based automatic workflow switching in `app/api/agent.py` (general requests stay on unified `AgentRunner`, explicit `execution_mode="workflow"` preserved). Added `AgentRunner.run_autonomous(...)` on the Sole R1 LangGraph (`get_graph_compile_count() == 1`); `run_autonomous_agent` delegates directly to `runner.run_autonomous` (identical product & benchmark path).
- **FIX-002 (Capability Ownership & Dynamic Tool Discovery)**: Deleted static `CAPABILITY_SCHEMAS` shadow catalogue from `app/runtime/autonomous_harness.py`. Added `UnifiedToolRegistry.sync_agtools_manifest(...)` & `mark_agtools_stale(...)` in `app/workflow/registry.py` and owner-declared `default_office_capability_specs()` in `app/workflow/office_adapter.py`. Fixed `UnifiedToolSpec.input_schema` vs `.parameters` alignment. Recorded full inventory in `docs/r35/CAPABILITY_OWNERSHIP_INVENTORY.json`.
- **FIX-003 (Unified Execution & Safety Authority)**: All tool calls flow through `ActionValidator` → `ToolDispatcher.execute_batch(..., shared=state.shared_runtime)` → `_execute_shared(...)`. Enforced real `ApprovalAuthority` (`verify_user_approval` with `ApprovalBinding(run_id, capability, args_hash)` — rejects bare hash strings, model tokens, cross-scope tokens). Removed hardcoded `granted_permission="admin"` hook escalation (`caller_permission` passed instead). Prohibited retryable classification on side-effecting (`write`/`external`/`destructive`) backend failures.
- **FIX-004 (Provider-driven Dynamic Context Budget)**: Added `resolve_provider_context_budget(...)` & `ProviderContractUnavailableError` in `app/core/runtime_config.py` backed by `GET /internal/{route}/limits` (Server) and `GET /internal/provider-adapter/limits` (Desktop), tracking `provider_id`, `model`, `context_tokens`, `max_output_tokens`, `reasoning_policy`, and `contract_revision` with fail-closed behavior when required. Replaced arbitrary 24,000-byte history limit in `app/api/agent.py` with documented 512 KB DoS transport ceiling (`413 history_transport_limit_exceeded`).
- **FIX-005 (Core Capability Integration)**: Unified Memory, Revision-aware RAG, Workspace, Lazy `skill.load`, Hook/Rules, Canvas, MCP, Workflow, Approval/Recovery, Verification, and Artifact Delivery on the single `AgentRunner` / Sole R1 LangGraph path.
- **FIX-006 (Preview / Canvas / Vision Preservation)**: Preserved AGCore/AGTools separation untouched; 140/140 Canvas/Render/Verification regression tests pass.
- **FIX-007 (Actual Delivery Integrity)**: Added backing-store read-back & SHA-256 verification (`_verify_backing_artifacts`) so phantom/empty artifact paths fail delivery; unrecovered tool failures are never masked by earlier unrelated tool successes.
- **FIX-008 (Benchmark Evidence Reconciliation)**: Reconciled R3.4 `084bd4ff` (`8/12`, `4/4`, `14,628t`, median `2,566 ms`) vs `cba1fd4e` (`5/12`, `3/4`, `14,629t`, p50 `1,403.56 ms`, p95 `9,424.43 ms`) as distinct historical experiments without overwriting any prior records. Preserved reproducible runner and de-identified traces in `docs/r35/benchmarks/`.

## 2. Reconciled Benchmark Table (Real NVIDIA `nvidia/nemotron-3.5-super-vl-120b-a12b`)
| Experiment / SHA | Frozen-12 Goals | Confirm-4 Goals | False Comp. | Banned | Tool F1 | Frozen-12 Tokens | Latency p50 / p95 |
|---|---:|---:|---:|---:|---:|---:|---:|
| R3.4 Execution Closure (`084bd4ff`, pre-bound DAG) | 8 / 12 (66.7%) | 4 / 4 (100%) | 0 | 0 | — | 14,628 | 2,566 ms (median) |
| R3.4 Sole LangGraph (`cba1fd4e`, pre-bound DAG) | 5 / 12 (41.7%) | 3 / 4 (75%) | 0 | 0 | — | 14,629 | 1,403.56 / 9,424.43 ms |
| R3.5 Autonomous Agent (`b6c3b1b6`, zero pre-binding) | 12 / 12 (100%) | 4 / 4 (100%) | 0 | 0 | 1.000 | 32,116 | 1,969.36 / 2,959.58 ms |
| **R3.5-FIX001 Unified AgentRunner (`d8b79d62`, live `/limits`)** | **12 / 12 (100%)** | **4 / 4 (100%)** | **0** | **0** | **1.000** | **34,904** (33,016 in / 1,888 out) | **1,942.64 / 3,906.16 ms** |

Confirm-4 (`d8b79d62`): **4 / 4 (100%)**, **0 false**, **0 banned**, **Tool F1 1.000**, **10,214 tokens** (9,605 in / 609 out), **p50 2,106.10 ms / p95 2,497.05 ms**.
