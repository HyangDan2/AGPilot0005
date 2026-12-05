# ADR — Sole LangGraph 실행 소유권 복원

기준 형상 `4a62159`. 목표는 기존 R1 LangGraph의 상위 실행 권한으로 수렴하는 것이다. 기존 R1.1 실행 명세는 AGPolicy를 읽기 전용 제안자, ActionValidator를 유효 실행 권한의 발급자, TerminalStateFence와 RunEventBus를 취소·종료 경계로 정의한다. 최초 `docs/ARCHITECTURE.md`의 Chat/Tool StateGraph는 이 역할과 일치한다.

## Drift 및 기준 경로

R3 `854afbc`에서는 Skill/MCP, 승인, DAG 병렬화 및 재개를 추가하면서 R1 코드를 수정하지 않는 제약을 적용했다. 결과적으로 두 번째 LangGraph가 계획뿐 아니라 실행과 완료를 소유했다. Document Task `5f7fdd1`은 장시간 분석과 저장·복구를 위해 별도 Job 실행 루프를 도입했다. schema v1과 v2 모두 복구 가능한 생산 경로다. R3.4 `c1da5ba`의 Unified Semantic 실험은 중복 Runtime을 줄이지 않고 Workflow Planner에 판단 경로를 더했다. 계획 적합 36/60으로 기존 LLM의 59/60보다 낮았다.

| 경로 | 진입·계획 | 실행·State | 예산·도구·권한 | 복구·완료·전달 |
| --- | --- | --- | --- | --- |
| Chat, Workspace, Memory/RAG | `api/agent.py` → `AgentRunner` | `langgraph_r1.py` + `AgentState` | `runtime_config`, ContextManager, Dispatcher, ActionValidator | Fence·RunEventBus·Archive. 기존 이벤트 재생 |
| Workflow, Skill/MCP, Workflow Office | `api/workflow.py` 및 Omni → `Planner` | `workflow/runtime.py` Graph + `_RunContext` | Workflow budget, registry/mcp/office, 기존 authorizer/approval | Checkpoint·ExecutionLedger·Workflow SSE. 별도 종료 |
| Legacy Document Analysis | `AnalysisServices` → `DocumentAnalysisManager` | schema v1 document Job | 자체 모델/시간 예산, Document Adapter 및 요청 Scope | JSON Job 재개와 분석 API/SSE |
| Durable Document Analysis | `AnalysisServices` → `RequestPlanner` | `TaskOrchestrator` + schema v2 Task | ModelInvoker 예산, Document Adapter 및 동일 범위 검사 | JSON Task 재개, Evidence/Composer 완료, 분석 API/SSE |

Office·Artifact의 원본/버전/해시/검증은 전문 실행 경계다. Task별 데이터 모델, 검색·메모리·도구 Worker는 상위 Runtime과 별개로 유지할 수 있다.

## 목표 책임 배치

```mermaid
flowchart LR
    API[Chat · Workflow · Document API] --> R1[기존 R1 LangGraph / AgentState]
    R1 --> L[기존 LLM 계획·다음 행동]
    L --> V[ActionValidator · Approval · Scope]
    V --> C[Workspace · Document · Tools · Verification]
    C --> R1
    R1 --> P[Checkpoint · Ledger · SSE]
    R1 --> B[Route 계약과 공통 Context 예산]
```

| Component | 목표 처분 |
| --- | --- |
| R1 LangGraph, AgentState, ActionValidator, ExecutionPolicy | RETAIN. 최종 실행·관찰·완료의 권한 |
| 기존 LLM Planner | SIMPLIFY. 검증된 Prompt·ExecutionPlan 유지, 호출과 모델 계약을 재사용 |
| Unified Semantic Planner 및 별도 Replan/Goal 실험 | REMOVE. Git 기준 형상과 결과로 보존 |
| Workflow Runtime 및 Intent Router | ABSORB. 기존 DAG를 작업 표현으로 사용하고 단계 승인·복구를 포팅한 뒤 자체 루프 제거 |
| 두 Document 실행기 | ABSORB. schema v1/v2에 대한 실행/재개 전환 후 기존 API 수용 |
| AGPolicy | SIMPLIFY. State Projection과 Action Proposal, 실행/Outcome 기록을 유지하며 RL 구현은 범위 외 |
| ContextManager, Dispatcher, Checkpoint/Ledger | CONSOLIDATE. 계약을 유지하며 호출·상태 권한을 R1에 이관 |
| Memory/RAG, AGTools, Skill/MCP, Verification, Safe Commit | RETAIN as capabilities. 기존 권한과 무결성 적용 |

순서는 판단 실험 제거 → 검증된 계획과 Binding 연결 → R1의 단일 DAG 전이로 실행 이전 → Workflow approval/lease/ledger/SSE 호환 → Document v1/v2 활성 Job 이동·재개 → 단일 예산 → 구 실행기 제거다. 승인 대기 체크포인트, 결과 불명 쓰기, SSE cursor 및 모든 Job schema가 공통 경로에서 재현될 때만 원래 실행기를 제거한다. 두 실행기를 공통 이름으로 감싸는 작업은 구조 개선으로 계상하지 않는다. 계획 검증은 기존 도구 권한을 좁힐 수 있지만 Scope/Approval을 부여하지 않는다.

성공의 구조 기준은 단일 상위 Runtime·State·Budget과 공통 완료 권한이다. 실행 소유권 수가 줄어들기 전까지 리팩토링 완료 상태는 열어 둔다.
