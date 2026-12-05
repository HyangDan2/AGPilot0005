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
