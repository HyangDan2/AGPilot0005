# R3.4 판단 로직 감사

감사 기준은 AGCore 원격 `215c8d0`, 실행 코드 `6f0ac8f`이다. [CTQ 의존성 Manifest](CTQ_RC_MANIFEST.json)의 lock과 Desktop 실행 환경을 재사용했다. QA 체크아웃은 AGTools `a47761c`, Gateway `c244249`, HD2AI `e5f8c92` (원격 `6613ac9`), Adapter `4f8d55e`였다. AGTools 원격의 일치하는 참조는 `feature/wo-r33`이다. 각 저장소의 Git 추적 소스에서 의도·계획·임계값·근거·완료·실패·출력 예산을 탐색하고 아래 실행 진입점과 대조했다. 참조 행 번호는 기준 코드에 해당한다.

S는 의미 판단, H는 모델 제안과 결정론적 검사의 결합, D는 실행 제어다. `initial`은 단일 초기 Planner 호출, `outcome`은 실패 또는 완료 시의 판단 경계를 뜻한다. 기존 안정 구성은 C0이다.

| ID / 유형 | 저장소·경로·함수와 실행 상태 | 기존 입력 → 출력 및 실패 형태 | 처리·호출 그룹·Validator·Fallback | CTQ / 검증 |
| --- | --- | --- | --- | --- |
| SD-01 S | Core `app/workflow/omni.py:252 detect_workflow_intent`, `planner.py:711 route`; 활성 | 문구와 Workspace/첨부 유무 → workflow 라우팅. 간접 요청과 부정형 오분류 | Workflow 내부 auto는 initial에 통합. Omni API 진입 전 분기는 기존 유지. 무권한 모드 확장은 금지 | 05/08 · planner contract, planner paired |
| SD-02 H | Core `planner.py:797 build_plan`; 활성, 기존 LLM은 `AGCORE_R3_LLM_PLANNER` | 가용 역량 순서 → 실행 단계. 요청하지 않은 단계가 포함됨 | initial에서 필요한 단계 제안, 기존 DAG 및 예산 검증. 실험형 실패는 명시 실패 | 05/06 · `test_r32_planner_contract.py` |
| SD-03 S | Core `tasks/services.py:317 plan`, `planner.py:1133 build_messages` | 질의 → 분석 목적/기존 plan goal. 부정 조건과 산출 요건 누락 가능 | Workflow initial 요구·제약·완료 기준으로 통합. Document Analysis 전용 경로 유지 | 01/05 · planner paired, task tests |
| SD-04 H | Core `workflow/capability_scope.py`, `planner.py:1105 capability_catalogue` | 신원·Registry → 가용 역량. 가용 목록과 요구 역량의 혼동 | 가용 역량 산정 D 유지, initial에서 필요 역량 제안 및 기존 Grant 검사 | 06/08 · capability scope tests |
| SD-05 H | Core `planner.py:741 aplan`, `runtime.py:711 plan_node` | 단계 JSON/고정 체인 → plan | initial 통합, Workflow Runtime의 authorize 및 skills 바인딩 유지 | 05/06 · planner contract |
| SD-06 H | Core `planner.py:845 replan`, `runtime.py:1470 _finalize_failure`; 활성 | 실패 코드 → 위치 교체/기존 단계 제거. 의도를 잃을 수 있음 | 실패 시 outcome 계획 제안, 검증된 실행만 적용. 불명 상태 및 권한 거부의 실행 권한 유지 | 05/06 · workflow safety |
| SD-07 H | Core `runtime.py:829 _run_dag`, `:1535 validate_hooks`; 활성 | 처리할 단계 없음 → 완료. 사실상 산출 부족 가능 | goal 평가에서 실제 완료 단계 확인, 기존 검증 정책과 명시 실패 유지 | 05/07 · workflow acceptance |
| SD-08 H | Core `runtime/policy/ag_policy.py:164 propose`; 일부 `AGCORE_ACTION_POLICY_ENABLED` | 상태표 → 행동 우선순위 | LangGraph ActionValidator 실행 권한 유지. 일반 모델 루프의 기존 정책 유지 | 05/06 · R1 policy tests |
| SD-09 H | Core `runtime/grounded_synthesis.py:140 policy_evidence_features`, `workspace/retrieval.py`; 실험·활성 혼재 | 검색 점수/일치 범위 → 근거 처리. 검색 무결과와 답 없음이 혼동됨 | initial은 근거 요청을 제안. 기존 후보 검색과 인용 검증 유지. 의미 기반 sufficiency 전체 전환 보류 | 03 · RAG regressions |
| SD-10 S | Core `runtime/graph.py` enrichment, `workspace/retrieval.py` | 구절/키워드 변형 → 검색 질의 | initial에 query 제안 필드. 독립 Workspace 자동 적용 보류 | 03 · `test_r34_evidence_terms.py` |
| SD-11 S | Core `runtime/runner.py`, `policy/ag_policy.py` | 스코프·표현 → 기억 검색 여부 | initial 제안 통합. 일반 Chat과 stable archive 기존 유지 | 02/04 · conversation archive |
| SD-12 H | Core `runtime/semantic_memory.py enqueue/process_one`; opt-in | Trigger → 백그라운드 사실 추출. 암묵 요청 누락 | 기존 비동기 경로·scope 및 원문 검증 유지. initial 제안의 queue 연결 보류 | 04/08 · `test_r34_completion.py` |
| SD-13 H | Core `runtime/natural_memory.py:33 parse_revision`, `semantic_memory.py validated_records`; opt-in | 표현/LLM 참조 → supersession. 다른 Entity 또는 오래된 상태 가능 | 검증된 CTQ identity·source·revision·pending fence 유지 | 04/08/10 · CTQ memory tests |
| SD-14 H | Core `runtime/context.py:288 _build_rolling_summary`, `conversation_archive.py:788 extract_state_summary` | 문장 단위 추출 → 요약. 의미 손실 가능 | 기존 Archive 및 중요 제약 보호 유지. LLM 요약의 운영 적용 보류 | 01/02 · archive tests |
| SD-15 H | Core `runtime/context_selection.py:20 select_context`, `workspace/evidence.py:53 select_passages` | 관련도/토큰 → 스코프 내 증거 | 점수는 후보 선정에 유지. 모델은 workflow 계획에 필요한 정보만 제안 | 02/03/09 · context retry |
| SD-16 H | Core `workflow/omni.py:195 _match_skills`, `runtime.py:783 _bind_skills` | 질의·카탈로그 → Skill 후보 | initial에 capability/step과 함께 제안. 기존 승인과 load 계약으로 검증 | 05/08 · workflow engines |
| SD-17 S | Core `api/agent.py`, `conversation_archive.py`; HD2AI `App.tsx` | 요청·동기화 cursor → 실행/대화 연속성 | 의미 follow-up 추가 통합 보류. idempotency, cursor, 승인 검증 D 유지 | 02/06/10 · conversation sync |
| SD-18 H | Core `workspace/agent.py:223 analyse_intent`, HD2AI `src/App.tsx:152 LEARN_INTENT` | 문구 → Canvas/Workspace 작업. 설명 요청에 쓰기 선택 위험 | workflow 산출 방식은 initial. UI 공개 명령 및 기존 Artifact gate 유지 | 05/07 · Canvas and safe commit |
| SD-19 H | Core `grounded_synthesis.py verify_draft`, AGTools `app/verification/capture.py:303` | 인용/리터럴 및 렌더 기반 판정 | 구조·해시 검사 유지. 실패/부족 판단을 범용 의미 검증 완료로 간주하지 않음 | 03/07 · verification suites |
| SD-20 H | Core `runtime/recovery.py recovery_read/screen`, `workflow/runtime.py:1470` | 실패 코드 → 재시도/읽기/차단 | Semantic replan은 기존 실패 분류·예산·scope 하위. 권한·쓰기 결과 불명 단계는 기존 hard guard | 05/06/08 · recovery, transaction |
| SD-21 H | Core `runtime/tasks/orchestrator.py:185 _select`, `tasks/services.py:479 verify` | 문서 계획 → 읽기·통합·응답. 별도 planner와 제한 | Document Analysis 경로 유지. 일반 Workflow 통합 결과와 별도 평가 | 03/05/09 · durable analyzer |
| SD-22 D | Gateway `engine.py prepare`, `gateway.py limits`, `policy.py`; Adapter `provider_adapter/service.py` | 요청·policy → 인증, route cap, model, reasoning mapping | 유지. 실제 모델과 더 좁은 route를 구분하고 설정 증거로만 cap 적용 | 01/08/09 · Gateway/Adapter contracts |
| SD-23 D | Core `workflow/safety.py`, `workspace/store.py`, `runtime/fence.py`; AGTools `app/auth.py` 및 parser/renderer | 권한, 유효한 DAG·입력, 실행 일관성, 변이, 출력 구조 | 실행 통제와 실제 산출 검증 유지. 모델은 승인이나 검증 결과를 생성하지 못함 | 06/07/08/10 · CTQ suites |
| SD-24 H | Core `core/runtime_config.py:50`, `workflow/budget.py:203`, `runtime/context.py:378`, `tasks/composition.py:341` | 모델 한도와 임의 값 → 입력 예산과 작업 effort | 검증된 route 계약을 우선 사용하는 opt-in을 추가. 안정 fallback은 유지. 모든 컴포넌트 전환은 미완료 | 01/02/09 · safe overflow, budget contract |

기존 플래그의 비활성 후보는 운영 동작으로 간주하지 않는다. 비동기 Memory, 일반 Chat의 첫 호출 재사용을 통한 전체 자동 라우팅, Document Analysis, HD2AI intent의 통합 범위는 최종 구현 보고서에 남긴다.
