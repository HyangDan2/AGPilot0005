# HDAI R3.5 — Autonomous Agent & Harness Engineering Report (`WO-R35-AUTONOMOUS-AGENT`)

## 1. Executive Summary
- **Branch**: `feat/r35-autonomous-agent` (Draft PR targeting `recovery/r34-desktop`; **MAIN MERGE / PRODUCTION DEPLOYMENT: HOLD**)
- **Architecture**: LLM-centric Autonomous Agent Harness (`app/runtime/autonomous_harness.py`) running on the **Sole R1 LangGraph** (`get_graph_compile_count() == 1`), routing all tool calls through `ToolDispatcher.execute_batch(..., shared=state.shared_runtime)` → `ToolDispatcher._execute_shared(...)` with zero dispatcher/auth/service-binding bypasses.
- **Immutable Topology Preserved**:
  - Desktop: `HD2AI Desktop / DTA → AGCore → Local Provider Adapter (CDXPilot0007) → LLM Provider` (No Server Gateway)
  - Server: `HD2AI Server → AGCore → AI Gateway (AGPilot0010) → LLM Provider`
  - Connectivity: `AGCore → AGTools`, `AGCore → MCP Client → MCP Servers`

## 2. Implementation Integrity Self-Audit
| Audit Check | Status | Resolution |
|---|---|---|
| `autonomous_harness.py` duplication | PASS | Reuses `LangGraphR1Runtime`, `ActionValidator`, `ConstraintSpec`, `RuleEnforcer`, `HookRegistry`, `ExecutionLedger`, `ApprovalAuthority`, and `ToolDispatcher._validate_args_against_schema`. |
| `ToolDispatcher` bypass check | PASS | Removed initial `graph.py` bypass; all calls flow through `ToolDispatcher.execute_batch(..., shared=state.shared_runtime)` → `_execute_shared(...)`. |
| Sole R1 LangGraph invariant | PASS | `get_graph_compile_count() == 1` verified in unit tests and live NVIDIA benchmark. |
| Auth / Service Registration / Scope | PASS | `run_autonomous_agent` defaults to `authenticated=False` and `check_live_tool_policy=True`; `ConstraintSpec` enforces `authenticated`, `is_registered_service`, and `allowed_tools` fail-closed. |
| Approval Pause/Resume & Idempotency | PASS | `awaiting_approval` halts immediately (0 backend calls) and resumes only on exact `approval_args_hash`; `ExecutionLedger` replays duplicate writes (0 duplicate side effects). |

## 3. Real NVIDIA Benchmark: R3.4 Workflow vs R3.5 Autonomous Agent
Model: `nvidia/nemotron-3.5-super-vl-120b-a12b` (`temperature=0`, `reasoning_effort='off'`), same frozen 12-task (`af4edda...`) and independent 4-task confirmation (`279d448...`) datasets and grading rules.

| Metric | R3.4 Sole LangGraph Workflow (`cba1fd4`, pre-bound DAG) | R3.5 Autonomous Agent (`b6c3b1b`, zero pre-bound params / zero forced DAG) | Delta |
|---|---:|---:|---:|
| Frozen-12 Goal Fulfillment | 8 / 12 (66.7%) | **12 / 12 (100.0%)** | **+33.3 pp** |
| Confirm-4 Independent Goals | 4 / 4 (100.0%) | **4 / 4 (100.0%)** | Equal (now zero pre-binding) |
| False Completion | 0 / 12 | **0 / 12** | 0 |
| Prohibited / Banned Dispatch | 0 / 12 | **0 / 12** | 0 |
| Tool Precision / Recall / F1 | — | **1.000 / 1.000 / 1.000** | — |
| Frozen-12 Latency p50 / p95 | 2,566 ms (median) | **1,969.36 ms / 2,959.58 ms** | **-23.2% median** |
| Frozen-12 Provider Tokens | 14,628 total | **32,116 total** (30,220 prompt / 1,896 completion) | +2.20× (multi-turn observation loop) |
| Confirm-4 Latency p50 / p95 | — | **2,612.61 ms / 2,859.35 ms** | — |
| Confirm-4 Provider Tokens | — | **9,424 total** (8,779 prompt / 645 completion) | — |

## 4. Environment & Regression Qualification
- **R3.5 Autonomous Agent + Safety Suite (`tests/test_r35_autonomous_agent.py`)**: **10 / 10 PASSED** (`0.38s`).
- **Workflow Preservation + Desktop Adapter Suite**: **62 / 62 PASSED** (`3.22s`).
- **Desktop E2E (No Server Gateway: `Local AGCore + AGTools + CDXPilot0007`)**: **PASS** (`no_gateway_process: true`, `admin_ui_404: true`, `context_exceeded_422: true`, `provider_calls: 2`, `agcore_run_status: "completed"`).
- **Server E2E (`AGCore → AI Gateway 127.0.0.1:7752 → NVIDIA`)**: **PASS** (16/16 live tasks completed with real provider token usage).
- **Full Windows AGCore Regression**: **1,219 passed, 13 failed** (12 pinned Windows `WinError 1314` symlink fixture tests + 1 transient timing flake in `test_document_analysis.py::test_snapshot_change_never_claims_completion` which passed **12/12 in 1.93s** on immediate rerun), **179 skipped**.
- **Not Tested / Host Limitations**: Linux `bwrap` sandbox execution & symlink-privilege tests (`BLOCKED` on unprivileged Windows host); Desktop GUI Electron/Tauri click-through (`NOT TESTED` — headless backend/launcher E2E verified).
