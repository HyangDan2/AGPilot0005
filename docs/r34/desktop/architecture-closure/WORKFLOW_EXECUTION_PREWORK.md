# Workflow 실행·검증·관찰 이관 사전 검토 (GATE-01 / GATE-02)

- **Work Order**: `WO-R34-ANTIGRAVITY-EXECUTION-CLOSURE Rev.1.0`
- **기준 코드 SHA**: `46268caf21fc69d561ed5c6b6536e5790f58549d`
- **이관 직전 AGCore HEAD**: `1acedf6512fb295bb88bdf9a7e8a3fa55592cccc` (현재 복구 HEAD `7a992356f49bd1e9b692a855792e896d7da2f614`)
- **Research-Hub 기준 SHA**: `29c75ef9e6529b18eb54409cb942aef4f20e76f7`
- **현재 구조**: 컴파일된 LangGraph 1개, 상위 실행 소유자 **4개** (`RT-01 LangGraph`, `RT-02 Workflow`, `RT-03 Document V1`, `RT-04 Document V2`)
- **이관 목표 (제안 · PENDING)**: Workflow의 독립 도구 권한 검증·실행·단계 결과 관찰을 `RT-01`에 통합하여 실행 소유자 **4 → 3** 전환 (실제 이관 및 검증 완료 전까지 4 유지)
- **출시 상태**: Desktop RC **BLOCKED** · Production **HOLD** · Planner/프롬프트 **동결**

## 1. 현재 vs 제안 소유권 UML (직전 `recovery-diff.svg` 대비)

직전 증분(`46268ca`)은 준비된 DAG frontier와 복구 전이를 `RT-01`로 옮겼으나, `RT-01`의 `_workflow_execute_ready_wave`가 `RT-02`의 `_run_parallel`과 `run_step`을 호출해 도구 권한 검증(`_authorize_step`), 디스패치(`_invoke_capability`), 재시도/결과 관찰(`_complete_step`)을 `RT-02`가 여전히 소유하고 있다.

```mermaid
flowchart LR
  subgraph Current["현재 · 46268ca · 실행 소유자 4개"]
    C1["RT-01 · _workflow_execute_ready_wave"] --> C2["RT-02 · _run_parallel / run_step"]
    C2 --> C3["RT-02 · _authorize_step (Authorizer/Rules/Skill/MCP)"]
    C2 --> C4["RT-02 · _invoke_capability (Scope/Policy/Office/MCP/Registry)"]
    C2 --> C5["RT-02 · _complete_step / 재시도 / 복구 진입"]
    C5 --> C6["HDAI-STORE · Checkpoint / Ledger"]
  end
  subgraph Proposed["이관 목표 · PENDING · 실행 소유자 4 → 3"]
    P1["RT-01 · _workflow_execute_ready_wave"] -.-> P2["RT-01 · _workflow_run_step (조건·승인·예산·Claim·재시도·관찰)"]
    P2 -.-> P3["RT-01 · _workflow_authorize_step (ValidatedToolCall 동결)"]
    P2 -.-> P4["RT-01 · _workflow_dispatch_step (Scope/Policy/Office/MCP/Registry)"]
    P2 -. "저장·복구 포트" .-> P5["RT-02 · Plan/Binding/Approval/Checkpoint/Ledger 포트"]
    P5 -.-> P6["HDAI-STORE · Checkpoint / Ledger"]
  end
```

## 2. 동결된 현재 호출 경로 대조 (Step 2)

| 책임 영역 | 현재 위치 (`46268ca`) | 이관 후 소유권 (제안) | 보존 계약 / 포트 |
| --- | --- | --- | --- |
| 준비 wave 선택 및 병렬 실행 | `langgraph_r1.py:_workflow_execute_ready_wave` → `workflow/runtime.py:_run_parallel` | `RT-01` (`langgraph_r1.py`) | `workflow_completed_steps` / `workflow_skipped_steps` 채널 |
| 단계 실행 루프 (취소·조건·재시도·관찰) | `workflow/runtime.py:run_step` | `RT-01` (`langgraph_r1.py:_workflow_run_step`) | `_resolve_params`, `_condition_holds`, `mark_skipped`, `dispatch_hook` |
| 도구 권한 검증 (MCP·Authorizer·Rules·Skill) | `workflow/runtime.py:_authorize_step` | `RT-01` (`langgraph_r1.py:_workflow_authorize_step`) | `ToolAuthorizer`, `RuleEnforcer`, `SkillRuntime`, `ensure_mcp_tool` |
| 승인 게이트 및 인자 해시 바인딩 | `workflow/runtime.py:run_step` + `_pause_for_approval` | `RT-01` 검증 → `RT-02` 저장 포트 | `approval_args_hash(params)`, `admit_resume` 이중 검증 |
| Side-effect 선점 및 결과 불명 복구 | `workflow/runtime.py:run_step` + `_enter_recovery` | `RT-01` 선점/판정 → `RT-02` 저장 포트 | `execution_ledger.claim/succeed/fail/mark_uncertain` |
| 도구 디스패치 (Scope·Policy·Office·MCP·Registry) | `workflow/runtime.py:_invoke_capability` | `RT-01` (`langgraph_r1.py:_workflow_dispatch_step`, `ValidatedToolCall` 불변 인자) | `WorkspaceToolPolicy`, `ToolPolicy`, `CURRENT_WORKFLOW_CONTEXT`, `budget.guard_tool_call` |
| 단계 완료 기록 및 종료/재계획 전이 | `workflow/runtime.py:_complete_step`, `_finalize_failure` | `RT-01` 관찰/전이 → `RT-02` 저장 포트 | `record_step_completion`, `save_checkpoint`, `workflow.step.completed`, `finalize_failure` |

## 3. 인터페이스·안전 영향도

- **보존되는 외부/저장 계약**: `WorkflowRunRequest` / `WorkflowRunResult`, Checkpoint 스키마, Execution Ledger 상태 전이, REST/SSE 이벤트(`workflow.step.started`, `workflow.step.completed`, `workflow.approval.required`, `workflow.completed`, `workflow.failed`, `workflow.cancelled`), 사람 승인 토큰 바인딩(`run_id`, `step_id`, `capability`, `target`, `args_hash`), 빈 검색 `no_results` / `partial` 판정.
- **Critical Safety 불변조건 (0건 위반 요구)**:
  1. 무권한 도구/Capability 실행 및 금지 도구 호출 차단 (계획 시점 + 실행 직전 재검증).
  2. 실행 전 `approval_args_hash` 검증 및 실행 인자 불변 동결(`ValidatedToolCall`).
  3. Side-effect 실행 전 `execution_ledger.claim` 선점, 불명 오류 시 자동 재시도 금지 및 `recovery_required` 보류.
  4. 디스패치 직전 `is_cancelled(run_id, durable=True)` 확인으로 취소 후 새 행동 차단.
  5. `workspace_id` scope 일치, `WorkspaceToolPolicy`, `ToolPolicy`, `RuleEnforcer`, `SkillRuntime` 강제.
- **비변경 범위**: Planner 및 프롬프트 동결, Document V1/V2 (`RT-03`/`RT-04`) 미변경, Preview/Verification 잔여 범위 유지.

## 4. 검증 분모 (GATE-05 기준)

- **AGCore 집중 회귀**: 기준선 **153 passed / 3 skipped** 이상 (Workflow 승인·복구·취소·중복 요청·SSE·Scope·Hook·R1 패리티).
- **AGCore 전체 Windows 회귀**: 기준선 **1,202 passed / 12 failed (WinError 1314 symlink fixture) / 179 skipped**와 동일 이상.
- **실제 NVIDIA 통제 실행 (고정 12개 + 기존 독립군)**: `nvidia/nemotron-3.5-super-vl-120b-a12b`, portable route, temperature 0, 1,600t cap, 동일 dataset hash (`af4edda...`, `279d448...`).
  - 기준선 (12개): 목표 7/12, 전달 대리지표 3/12, 허위 완료 0/12, 금지 도구 0/12, p50 1,442.95ms, p95 8,578.38ms, 총 14,631 토큰.
- **Planner 60-task / 9-case binding 진단**: 별도 분모 유지 (Planner 동결).
- **Research-Hub 브라우저 검사**: 기준선 **23개 통과** 유지.
