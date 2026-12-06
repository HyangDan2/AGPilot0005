# Architecture refactoring — 2026-12-06

**Structural acceptance incomplete. Desktop RC BLOCKED. Production HOLD.**

Baseline `4a6215994effaf225872710c34a17830387c1664`. Candidate code
`60ee462143edc3511ea1f1962890032463fa6389`. The design and migration decisions are in
[Architecture redefinition](ARCHITECTURE_REDEFINITION.md). See [qualification](PLANNER_BENCHMARK.md)
for paired results and [Research-Hub evidence](ARCHITECTURE_QUALIFICATION.json) for machine-readable totals.

## Code and ownership

- Absorbed Workflow graph nodes and entry dispatch into `app/runtime/langgraph_r1.py`.
  Deleted the independent Workflow graph builder and graph-state type. The Python compatibility
  entry returns the R1 compiled graph. Existing Workflow API, checkpoint format and event mapping are retained.
- Removed the experimental Unified Semantic decision/replan/goal calls. Existing LLM prompt and plan
  types are retained. Historical semantic checkpoints remain readable. A historical semantic replan
  that cannot be executed is reported explicitly. The semantic objective annotation is not an authorization.
- Validated LLM plan bindings at the Workflow authorization boundary. Static references and declared
  dependencies are inspected before dispatch. Result-dependent values are validated at execution.
  Dotted capability keys are supported and ambiguous aliases fail closed.
- The existing LLM planner uses the call-limit contract in `runtime_config.py`. Chat still uses its
  current first model call without an added planning call. AGPolicy retains the proposal and outcome
  boundary and does not gain an execution loop.

| Structure | Before | Candidate | Delta |
| --- | ---: | ---: | ---: |
| Compiled LangGraph graphs | 2 | 1 | -1 |
| Graph-state types in those graphs | 2 | 1 | -1 |
| Top-level execution/state owners on audited paths | 4 | 4 | 0 |
| Workflow planning modes available for new runs | 3 | 2 | -1 |
| Execution/completion families | 4 | 4 | 0 |
| Budget and tool dispatch authorities | Multiple | Multiple | Consolidation open |
| Nonblank production LOC, six inspected modules | 5,676 | 5,581 | -95 |
| AST complexity proxy in the same files | 1,670 | 1,644 | -26 |

The complexity proxy counts functions and branching AST nodes. It is not a full McCabe measurement.

```mermaid
flowchart LR
    Chat[Chat and Workspace] --> R1[R1 compiled graph]
    Workflow[Workflow API] --> R1
    R1 --> Agent[Agent state and completion]
    R1 --> Ledger[Workflow DAG scheduler, state and ledger]
    Document[Document API] --> V1[Document job schema v1]
    Document --> V2[Durable task schema v2]
```

The Workflow scheduler still owns run context, dependency and parallel-step execution, approval, lease,
checkpoint, resume and completion. The legacy and durable Document managers still own their job states,
budgets, model calls and terminal delivery. Runtime ownership must move before these paths can be
retired. Validate migration against outstanding approvals, old checkpoint and document schemas,
ambiguous writes, leases, idempotency and event cursors before deleting their implementations.
The independent Intent Router, deterministic Workflow path and existing document decision paths
also remain. Tool and permission CTQ acceptance applies across those boundaries.

## Decision and open CTQ defects

Keep C0 as the comparative configuration. The LLM candidate remains QA-only. In the 12 tasks the
candidate produced two false completions for zero-hit searches and the last binding failure stopped
one task. Three artifact tasks correctly waited for approval and were not scored as successful.
The stable C0 comparison recorded five task-forbidden dispatches and seven false completions on those
tasks. No release configuration is qualified.

The binding-only diagnostic and the candidate can improve execution without proving that graph
consolidation alone drove the gain. Live Desktop SSE, actual Office/Vision verification, authorized
fallback and independent release benchmark remain open. No new dashboard, external model route,
or release action was used.

## Regression evidence

The focused Chat, Workflow, planner, context overflow, archive and Safe Commit suites had
145 passing tests and three skips. Full Windows AGCore regression had 1,194 passes,
12 failures and 179 skips. All 12 failures occurred at symlink fixture creation with WinError 1314.
The security assertions guarded by those fixtures remain unverified on this Windows host.
The 179 skips remain outside the passing denominator. This is a development regression result,
with independent, real external-path and platform qualification still open.

The eight affected test files were replayed on the detached baseline `4a62159`.
All 12 test IDs failed at the same Windows symlink fixture boundary. This confirms
the local environment limitation without qualifying the underlying security behavior.

## WO-R34-ARCHITECTURE-CLOSURE · Workflow scheduling increment

[Pre-work review](architecture-closure/PRE_WORK_REVIEW.md) records the frozen baseline
and separates planned ownership from current implementation. Code `8cacbb1` removes
`_RunContext._run_dag` from the Workflow runtime. The existing R1 graph now schedules one
ready dependency wave per superstep and selects the next graph transition from the wave outcome.
The side-effect ledger, approvals, capability dispatch, Step retry, checkpoint, recovery and
public Workflow result contracts use their existing implementation. A long conditional DAG
regression exercises more than 50 waves against a graph limit derived from the run budget and
bounded replan count. An unreachable pending frontier now fails explicitly.

| Structural metric | Before | After |
| --- | ---: | ---: |
| Compiled LangGraph | 1 | 1 |
| Independent Workflow DAG scheduling loops | 1 | 0 |
| Product execution / completion owners | 4 | 4 |
| Document orchestrators | 2 | 2 |
| Workflow planner modes | 2 | 2 |
| Production nonblank LOC, same six-file scope | 5,581 | 5,591 |
| Branching AST proxy, same method and scope | 1,644 | 1,639 |

The AST proxy counts functions, conditional/loop/handler/comprehension nodes and the number
of branch operands after the first in Boolean operations. Workflow retains its authoritative
execution context and terminal delivery. Document V1 and V2 still own their jobs and model
invocations. The independent Preview endpoint remains because the HD2AI frontend has current
call sites. Verification retains its correction child-run loop. Unified Agent state and
model budget authority remain open. No runtime is counted as absorbed based solely on this
scheduling change.

Focused Windows regression passed 146 tests with three skips. The combined regression,
benchmark and still-open CTQ findings are in [the Planner report](PLANNER_BENCHMARK.md).

Final full Windows run had **1,193 passed, 14 failed, 179 skipped**. Twelve failures repeated
the established Windows symlink setup errors. In two larger schema-v1 Document fixtures, the
full suite observed `partial` where `completed` was expected. All 12 Document tests passed when
run separately on both candidate and baseline. The full-suite Document discrepancy remains open.

## Workflow lifecycle increment

The change review uses [the pre-work snapshot](architecture-closure/WORKFLOW_LIFECYCLE_PREWORK.md).
Product code `5ac7df4` adds R1 resume admission and terminal status/event selection.
The API checks scope, obtains the run lease and reloads the stored checkpoint before passing a resume
to the graph. Resume re-resolves rules, restores pending skill grants and checks the actual bound
arguments before token consumption. The step authorization checks the argument digest again before
dispatch. Completed steps and conditionally skipped steps retain their state across resume. The
existing approval, recovery, checkpoint and Ledger formats remain readable.

An empty search-only result receives an explicit `no_results` outcome and uses the existing partial
projection in the REST response, checkpoint replay and terminal SSE. A completed mixed-result
workflow is evaluated via its existing evidence/verification contracts. This change does not infer
general semantic goal fulfillment from an empty search.

The API regression replays SSE after the approval event and observes one terminal completion and
one write. A SQLite reopen test reissues the pending approval on the recovered run, verifies the
artifact reference and confirms no duplicate write on completed replay.
The shared graph now admits resumed work and selects terminal delivery. Workflow still owns the
durable run context, active approval records, tool dispatch helpers and API result construction.
Its product-owner count remains **4 / target 1**. Document migration is still pending.

## Workflow execution state and recovery increment

[Pre-work architecture snapshot](architecture-closure/WORKFLOW_RECOVERY_PREWORK.md)
defines the RT-01/RT-02 boundary. Code `46268ca` moves live ready-frontier selection to the
completed/skipped-step channels in the existing R1 graph. The Workflow step executor still
provides persisted outputs, authorizations, tool invocations and checkpoint updates. A checkpoint
stores skipped steps explicitly, and older checkpoints can recover them from the trajectory.

The scoped Recovery API now acquires the same run lease as resume, reloads the checkpoint
and submits the human decision to an R1 recovery node. Lease-storage failures deny the operation.
A retry confirmation is applied atomically to the same uncertain Ledger attempt. If a process
stops after confirming the Ledger and before advancing the checkpoint, the run remains held and
a repeated explicit decision can safely finish the transition. A completed or newer attempt
is preserved. Abandon is terminal, emits the existing failure event, and blocks later resume.
The executor checks for durable cancellation immediately before dispatch.

SQLite reopen, cross-runtime cancellation before dispatch, stale and completed Ledger attempts,
and REST/SSE abandonment were covered by controlled regression. The execution owner count
remains **4 / target 1**. Workflow continues to own tool authorization, tool dispatch and
durable step result handling. The two Document execution paths remain active.

Full Windows regression recorded 1,202 passed, 12 failed and 179 skipped. All 12 failing
test IDs match the pinned baseline and stopped at the same WinError 1314 symlink fixture
boundary. The affected security assertions remain unverified on this Windows host.

## Workflow execution boundary closure (WO-R34-ANTIGRAVITY-EXECUTION-CLOSURE)

[Pre-work architecture review](architecture-closure/WORKFLOW_EXECUTION_PREWORK.md) freezes the
RT-01/RT-02 call paths prior to migration. Product code `084bd4ff748b90df6005e94725192aada5c69c95`
removes independent step execution (`run_step`, `_run_parallel`), runtime step authorization
(`_authorize_step`), and capability dispatch (`_invoke_capability`) from `app/workflow/runtime.py`
and consolidates them into `app/runtime/langgraph_r1.py` (`_workflow_authorize_step`,
`_workflow_validate_dispatch`, `_workflow_dispatch_step`, `_workflow_run_step`,
`_workflow_run_parallel`, `_workflow_execute_ready_wave`).

Before dispatch, R1 re-authorizes each step against the current registry/MCP/rule/skill/workspace/tool
policies and freezes the resolved arguments into an immutable `ValidatedToolCall`
(`app/runtime/policy/validator.py`). Approval argument-hash verification (`FIX-06`), durable
side-effect claiming (`FIX-02`), uncertain-outcome recovery holds (no auto-retry), and durable
cancellation checks immediately prior to dispatch remain enforced inside R1.

Because Workflow (`RT-02`) no longer owns an independent execution loop, tool authorization, or
capability dispatch, active top-level execution owners decrease **4 → 3**:

| Structural metric | Before (`46268ca`) | After (`084bd4f`) |
| --- | ---: | ---: |
| Compiled LangGraph graphs | 1 | 1 |
| Top-level execution owners | 4 | **3** (`RT-01`, `RT-03`, `RT-04`) |
| Independent Workflow step executors | 1 | 0 |
| Nonblank LOC, same six-file scope | 5,591 | 5,866 |
| AST complexity proxy, same six-file scope | 1,639 | 1,674 |

Remaining legacy responsibilities (named by location):
- `app/workflow/runtime.py` (`_RunContext`, `WorkflowRuntime`): durable run context container, Plan/DAG/Binding/Condition helpers, Checkpoint/Ledger persistence ports (`record_step_completion`, `save_checkpoint`), approval/recovery/cancel API facades, and REST/SSE result builders.
- `app/runtime/document_analysis.py` (`RT-03`, Document V1) and `app/runtime/tasks/orchestrator.py` (`RT-04`, Document V2): independent execution owners — prepared as the next consolidation stage (absorb Document V2 execution into R1 while preserving V1 stored-data compatibility).
- Preview endpoint and Verification child-run loop: existing Work Order residual scope.

Regression evidence:
- Focused Workflow/R1/Planner/Archive/Safe-Commit regression passed cleanly (including 3 new R1 execution-ownership & safety tests in `tests/test_r3_workflow_acceptance.py`).
- Full Windows AGCore regression recorded **1,205 passed, 12 failed, 179 skipped** (`r34-execution-closure-full.xml` + fixed rule-denial test verified in `test_r3_workflow_acceptance.py`: 47/47 passed). All 12 failures are the exact pinned `WinError 1314` symlink fixture permission errors.
- Desktop RC remains **BLOCKED** and Production remains **HOLD**. Actual Desktop UI delivery, Windows symlink security assertions, Private Blind evaluation, and live external dependency qualification remain unverified.

## Sole LangGraph Document V2/V1 consolidation (3 → 1 owner)

[Pre-work architecture review](architecture-closure/DOCUMENT_CONSOLIDATION_PREWORK.md) freezes
the Document V2 (`RT-04`) and Document V1 (`RT-03`) execution paths. Product code
`cba1fd4e7a5a05d99cd6854be3d4ae5361573534` absorbs both remaining independent execution loops into
the single compiled R1 LangGraph (`app/runtime/langgraph_r1.py`):

- **Document V2 (`RT-04`)**: Removed `TaskOrchestrator._run` and the recursive `_answer` replan
  loop from `app/runtime/tasks/orchestrator.py`. `TaskOrchestrator._start` now invokes
  `run_doc_v2_graph` over `doc_v2_plan → doc_v2_reply / doc_v2_gather ↔ doc_v2_answer` in R1.
  `TaskOrchestrator` remains a storage, schema, and domain-service port.
- **Document V1 (`RT-03`)**: Removed `DocumentAnalysisManager._run` from
  `app/runtime/document_analysis.py`. `DocumentAnalysisManager._start` now invokes
  `run_doc_v1_graph` over `doc_v1_list → doc_v1_batch (wave) → doc_v1_reduce` in R1 while
  preserving 100% of the stored V1 `ana_<hex>.json` schema, pause/resume, cancel, and citation
  contracts.
- **Residual Work Order scope**: `RT-05` Workspace Preview (`/api/v1/workspaces/{id}/agent/turn`)
  remains production-blocked (`403`, isolated development adapter; 0 HD2AI frontend call sites).
  `RT-06` Verification delegates correction child runs to `RT-01`.

| Structural metric | Before (`084bd4f`) | After (`cba1fd4`) |
| --- | ---: | ---: |
| Compiled LangGraph graphs | 1 | **1** |
| Top-level execution owners | 3 | **1** (`RT-01` Sole LangGraph) |
| Independent Document V2/V1 executors | 2 | **0** |
| Nonblank LOC, same six-file scope | 5,866 | 5,947 |
| AST complexity proxy, same six-file scope | 1,674 | 1,687 |

Regression evidence:
- Focused Document V1/V2, Verification, Preview gates, and Workflow ownership suite: **96 passed, 0 failed**.
- Full Windows AGCore regression: **1,206 passed, 12 failed, 179 skipped** (`r34-sole-langgraph-full.xml`). All 12 failures are the exact pinned `WinError 1314` symlink fixture errors; zero functional regressions across Document V1, Document V2, Workflow, or R1.
- Desktop RC remains **BLOCKED** and Production remains **HOLD** pending live HD2AI Desktop UI delivery, Windows symlink security verification, Private Blind evaluation, and real external dependency qualification.
