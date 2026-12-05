# R3.4 시맨틱 판단 계약

기존 `Planner.aplan`, `LLMPlannerAdapter`, `PlannerDecision`, `ExecutionPlan`과 Workflow Runtime을 사용한다. 안정 구성 C0의 실행은 기존 계약을 사용한다. Workflow 후보를 사용하려면 기존 `AGCORE_R3_LLM_PLANNER`와 실험 플래그 `AGCORE_R34_SEMANTIC_PLANNER`가 모두 필요하다.

## 초기 판단

Workflow Planner 경계에서 기존 `Planner.route`의 키워드 기반 auto 분기와 고정 Capability 체인에 앞서 단일 모델 호출을 수행할 수 있다. 입력은 서버에서 범위를 검증한 Capability 카탈로그, 사용자 요청, 컨텍스트와 실제 요청 모드다. 출력 JSON은 `semantic`과 기존 `steps`를 포함한다. `semantic`은 `intent`, `objective`, `constraints`, `memory_queries`, `evidence_queries`, `criteria`, `verification_requirements`를 갖는다. 역량·Skill 선택과 의존성은 기존 단계의 필드에 표현한다. 완료 기준은 기존 `step_id`를 가리킨다. 해당 목표를 뒷받침하는 결과가 실행 이후에 있어야 한다.

허용된 의도는 `answer`, `clarify`, `workflow`다. `answer`와 `clarify`에서 실행 단계를 거부하고, 명시적 Workflow에는 유효한 DAG가 필요하다. 명시적 Direct는 Planner 호출이 0회다. Graph는 계획에 없는 도구를 실행하지 않으며 계획이 생성된 뒤에도 `authorize`, Skill Grant, Scope, Approval, Input Binding, 실행 한도, 실행 Ledger, 취소 및 필수 결과 검증이 적용된다. 별도 Intent·Complexity·Memory 분류 호출은 추가하지 않았다. 모델 호출 실패 또는 계약 위반은 실험 경로에서 오류를 반환한다. 기존 안정 경로는 기존 보수적 동작을 사용한다.

| 판단 | 기준선 | 실험형 경로 |
| --- | --- | --- |
| 의도·목표 | Regex/Keyword 및 모드 분기 | 기존 Workflow Planner 내부의 단일 초기 의미 판단. 일반 Omni API 전단 Router 유지 |
| 계획·조건 | 고정 체인 또는 LLM 단계 배열 | 같은 단계 배열에 의도·제약·목표 기준을 함께 출력하고 구조 검증 |
| 근거·기억 | 기존 조회 및 Archive | Initial이 질의를 제안한다. 검색/Memory queue 자동 집행은 미연결 |
| Skill과 도구 | 키워드 discovery, 기존 정책 | 제안 단계 내 Skill/Tool 후보. 기존 Grant와 실행자 검증 유지 |
| 복구 | 오류 분류, retry, 고정 교체 | 기존 재계획 지점에서 승인된 read-only 대안에 한해 의미 계획 제안 |
| 완료 | DAG와 기존 Workflow Hooks | 기준별 완료 Step 및 결과 검사, 선택적 의미 평가, 추가 검증이 남으면 실패 상태 |

## 실행 시퀀스

```mermaid
sequenceDiagram
  participant U as 사용자
  participant A as AGCore
  participant L as 모델
  participant W as Workflow
  participant V as 기존 Validator·검증
  U->>A: 일반 Chat
  A->>L: 기존 응답 호출
  L-->>U: 기존 응답
  U->>A: 명시 Workflow 또는 Workflow Planner 경계의 Workspace 작업
  A->>L: 목표·필수 조건·선택·DAG 통합 요청
  L-->>A: SemanticDecision + ExecutionPlan
  A->>V: Capability, Scope, DAG, Binding, Approval
  V-->>W: 실행 가능한 단계
  W-->>A: 결과 및 실제 실패
  A->>V: 기준별 실행·산출·필수 검증
  alt 필요한 기준이 확인됨
    A-->>U: 완료 또는 기존 전달 계약
  else 결과 부족 또는 검증 대기
    A-->>U: 명시적 실패 상태와 이유
  end
```

```mermaid
sequenceDiagram
  participant W as Workflow Runtime
  participant L as 모델
  participant V as Scope·Approval·Ledger
  participant A as Archive
  W->>V: Tool 실패, 재실행 가능성 확인
  alt 첫 확정 Read 실패 및 Context 예산 충족
    W->>L: 원래 조건·계획·실패 코드와 신규 ID 요청
    L-->>W: 수정 계획
    W->>V: 요청 조건 동일, read-only, 신규 ID·권한 재검증
  else 결과 불명 Write·권한 거부·Context 초과
    W-->>W: 기존 복구 중지 또는 Context 오류
  end
  A-->>W: 현재 원문·유효한 대화 Context
  Note over W,A: Memory 제안은 별도 갱신과 승인 경로를 유지
  W->>V: Artifact 검증 필요 여부와 실제 결과
  Note over W,V: Planner 판단으로 Vision·Safe Commit을 통과시키지 않음
```

`AGCORE_R34_SEMANTIC_REPLAN`은 완료된 단계가 없는 읽기 전용 계획에서, 파일 누락·입력 오류 등 확정 실패에 한정한다. 동일 실패 Binding·기존 ID·요구 또는 제약 변경·쓰기 대안은 거부한다. `AGCORE_R34_SEMANTIC_GOAL`은 실제 출력에서 모든 기준을 확인하는 별도 Outcome 호출이다. 무효 응답, 부족한 결과, 추가 검증 대기는 실패로 전달한다. 이 제한은 기존 Safe Commit, 분기·실행 예약, Side-effect Ledger 및 사용자 승인 계약에 영향을 주지 않는다.

일반 Chat의 기본 최초 응답에는 동기 Planning을 추가하지 않는다. 일반/Workspace Omni 첫 응답에서 생성과 의미 라우팅을 합치는 후속 작업, 완료 단계가 있는 재계획, Workflow 검증 결과를 목표 평가에 결합하는 기능은 미완료다. 이 범위를 Workflow Planner의 auto 의미 라우팅과 구분한다.

## Architecture consolidation amendment (2026-12-06)

The previous Unified Semantic plan/goal/replan decision path is retired for new runs.
Historical types are retained for checkpoint decoding. The reference LLM Planner emits an ordinary
ExecutionPlan with bindings. AGPolicy retains State projection, action proposal and outcome roles.
R1 now dispatches Workflow stage nodes using its existing compiled graph.
Workflow still owns its DAG execution, checkpoint and terminal lifecycle, and the Document APIs
still own their versioned task lifecycles. No added decision call is required in Chat.
See [the architecture ADR](ARCHITECTURE_REDEFINITION.md) and
[the migration report](ARCHITECTURE_REFACTORING_REPORT.md).
