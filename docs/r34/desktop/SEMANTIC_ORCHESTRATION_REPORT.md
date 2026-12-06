# R3.4 시맨틱 오케스트레이션 결과

**권고 C0 + 공통 안전성 교정 · Desktop RC BLOCKED · Production HOLD**

기존 Workflow Runtime에 단일 구조화 모델 판단을 연결했다. 기존 Goal·Capability·Dependency 계약에 완료 기준과 조회 요구를 추가했고, Runtime이 기존 Scope·Tool Grant·Input Binding·DAG·Approval·Ledger를 계속 적용한다. 사용자가 명시한 Direct 및 일반 Chat에 새 필수 동기 Planning 호출을 추가하지 않았다. 실험 기능은 기본값에서 비활성이다.

| 사용자 작업 | 실제 경로 | 결과 |
| --- | --- | --- |
| 일반 Chat | 기존 최초 모델 호출 | 추가 Planning 호출 0회, 일반 Omni의 의미 라우팅은 미완료 |
| Workflow 초기 판단 | 기존 `Planner.aplan` 및 `LLMPlannerAdapter` | 동일 60개 과제에서 기존 LLM 59/60, 통합 후보 36/60. 채택 보류 |
| Tool 실패 | 기존 Workflow 실패 Handler → 보수적인 시맨틱 Replanner | 실제 모델이 재계획을 요청받았으나 대안이 적용되지 않아 통제 복구 0/1 |
| 불완전 산출 | 실행 완료와 목표 만족을 분리 | 실제 Goal Evaluator가 통제 사례에서 `semantic_goal_unmet`으로 허위 완료 1건 차단 |
| Context Overflow | 기존 Gateway reject 및 모델 단위 예산 | Gateway 초과 HTTP 422는 Provider dispatch 전 거절. 실제 약 15K 입력에서 marker 회수 성공 |
| Memory 및 Artifact | 기존 Archive·Memory scope와 Verification/Safe Commit | 실험 Planner는 조회 제안만 한다. 기존 Stage, 권한, 실제 Vision 허가가 필요 |

## 안전성과 기본값

- Workflow의 Semantic Planner, Replanner, Goal Evaluator 및 Dynamic Budget은 독립 실험 플래그다. 후보의 근거·기억·Skill 제안은 실행 권한을 부여하지 않는다.
- 쓰기·삭제, 불확실한 결과나 권한 거부를 Semantic Replan으로 우회하지 않는다. 초기 실험의 자동 재계획은 완료 단계가 없는 read-only 계획과 확정 실패에 제한했다.
- 기존 CTQ에서 발견한 C1 Tool Result 회귀를 중복 제거의 JSON envelope 유지로 교정했다. 검색 결과의 구조, 최신 Citation·원문 근거 및 입력의 원본을 유지하고 완전히 동일한 이전 근거의 중복 텍스트만 비운다. 독립 플래그 상태에서 Workspace JSON 계약을 재검증했다.
- `AGCORE_R34_SEMANTIC_PLANNER`, `AGCORE_R34_SEMANTIC_REPLAN`, `AGCORE_R34_SEMANTIC_GOAL`, `AGCORE_R34_DYNAMIC_CONTEXT_BUDGET`는 계속 실험 상태다. C1의 중복 제거는 계약 교정과 품질 승격을 따로 판정한다.

## 회귀

AGCore 집중 회귀 120개, Gateway 18개, Adapter 8개가 통과했다. 스키마 제한 단독과 중복 제거 단독에서 각각 기존 Workspace Tool Result JSON 통합 테스트가 통과했다. 통제된 유효 Replan 모델 응답으로 새 read-only 단계가 검증 후 실제 Runtime에 dispatch되는 경우를 별도 입증했다. 이 회귀는 실제 모델 복구 성공으로 집계하지 않았다.

최종 제품 코드의 기본 Windows 전체 실행은 1,193 통과, 12 실패, 179 스킵이었다. 기존 12 Windows symlink 권한 에러와 실패 ID가 일치했다. 최초 실행에서는 기존 Document Analysis 대용량 작업의 간헐적 실패와 텍스트 Projection을 기대하던 회귀 1건이 보였다. JSON envelope 계약을 검증하도록 해당 회귀를 갱신한 후 두 건 모두 최종 전체 실행에 남지 않았다. 마지막 보강 테스트는 별도 집중 회귀에 포함했다. CTQ의 미검증 운영 환경은 전체 테스트의 통과 수치로 대체하지 않았다.

## 열린 항목

일반 Omni 첫 응답의 의미 라우팅 통합, Document Analysis 및 Memory·RAG·Context 전반의 공통 예산 전환, 의미 요약·Memory 갱신 실행, 재계획의 완료 단계 및 복합 산출 처리, Tool/Artifact 검증의 실모델 종단 시험, 전 과제 E2E 평가가 남아 있다. 비교 작업의 Provider 실측과 통제된 도구 결과는 분리했다. Phase 1 검색으로 식별한 모든 소스 후보의 실행 경로를 전수 검증하지 않았다.

CTQ-03 Grounded Answer와 올바른 유보, CTQ-09 TTFT 꼬리 지연 및 Canvas, 실제 Vision/Office Safe Commit, 승인된 대체 Provider, Private Frozen/Blind 평가, Pi/Nano 및 운영 통합은 계속 차단 항목이다. Main merge와 운영 배포는 수행하지 않았다.

[판단 감사](DECISION_LOGIC_AUDIT.md) · [시맨틱 판단 명세](SEMANTIC_DECISION_SPEC.md) · [Context 계약](CONTEXT_BUDGET_CONTRACT.md) · [Planner 비교](PLANNER_BENCHMARK.md) · [CTQ 기록](CTQ_CLOSURE.md)
