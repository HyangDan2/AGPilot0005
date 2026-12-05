# R3.4 Context Budget 계약

Desktop 실제 확인 결과는 아래와 같다. Provider ID는 전송 경로를, Adapter의 Model Label은 사용자 승인으로 구성한 NVIDIA 모델을 나타낸다.

| 경계 | Context | 최대 Output | 근거 |
| --- | ---: | ---: | --- |
| Portable Gateway `/internal/portable/limits` | 32,768 | 4,096 | `custom:byokchat`, `configured-in-adapter` |
| 로컬 Adapter `/internal/provider-adapter/limits` | 262,144 | 16,384 | `nvidia/nemotron-3.5-super-vl-120b-a12b`, caller-declared capability. 실제 상한과 분리 |

`app/core/runtime_config.py::get_call_token_limits`는 기존 route cache와 설정으로 `C_effective − O_reserved − ceil(C_effective × margin)`을 계산한다. 일반 기본값에서 이번 호출의 출력량을 독립적으로 예약한다. route 또는 사용자 제한이 더 좁으면 그 값을 적용한다. 알려진 계약이 없으면 기존 보수적인 입력·출력 예산을 반환한다. 5%는 비교용 설정으로 유지하며, Provider의 실제 토큰 계수와 상한을 대체하지 않는다.

Workflow semantic Planner, 제한된 Replanner 및 Goal Evaluator가 동일한 `_semantic_query`를 사용한다. `AGCORE_R34_DYNAMIC_CONTEXT_BUDGET`를 켠 검증 후보는 1,600 Planner 출력 상한을 검증된 route 계약으로 대체한다. 고정 예산 비교는 같은 1,600과 `off`로 유지했다. 최종 Payload는 기존 Gateway의 pasthrough/reject 경계를 통과한다. Workflow 모델 호출은 Capability의 JSON schema를 메시지로 전달하며 이미지·실행 Tool Schema가 포함된 일반 Agent 전송은 기존 경계를 유지한다. 로컬 문자열 추정은 권한 또는 실제 토큰 사용을 확정하는 근거가 아니다.

| Component | 현재 적용 |
| --- | --- |
| Workflow LLM Planner / Replanner / Goal | 기존 runtime 설정을 재사용하는 per-call 실험형 적용 |
| Gateway·Adapter | 기존 model/route 제한과 Passthrough·Reject 유지 |
| Workflow ContextManager, LangGraph Context Manager 및 Tool Result | 기존 CTQ 보호 및 라우트/실행 제약 유지. 실행 단계 전체를 같은 공식으로 통합하는 작업 미완료 |
| Conversation Archive / Memory Extraction / Semantic Compacting | 원문·revision·스코프 보호 유지. 새 per-call 연결 미완료 |
| RAG·Evidence, Document Analysis Planner/Composer | 기존 단계 한도·예약 유지. 중복 Reserve 제거와 Vision 계수 검증 미완료 |

과도한 의미 Planner 입력은 호출 전 `semantic_planner_context_exceeded`로 거절한다. 일반 Agent의 기존 CTQ 긴 요청과 안전한 Retry 경로가 유지된다. 서로 다른 모델과 라우트의 광고·실측 스펙을 조합하여 Context를 확장하지 않는다. Reasoning effort 요청, 응답의 reasoning 문자 관측, Provider reasoning-token 계수를 구분한다. 미보고 reasoning-token은 **NOT MEASURED**이다.

## 규모와 실제 처리

Gateway의 32K Route에서 29,889바이트 입력, Output 128 예약으로 실제 NVIDIA 스트림을 호출했다. 입력 14,944t, 출력 6t, TTFT 875.66ms, 전체 1,524.54ms였고 시작부 marker를 맞혔다. Gateway의 응답 추정치는 10,000t였다. 실제 입력보다 33.1% 작았으므로 이 관측값만으로 5%를 안전한 영구 여유로 승인할 수 없다. 별도 Oversize 통제 요청은 HTTP 422 `context_exceeded`, `provider_dispatched=false`로 끝났다. 같은 오버플로 처리를 성공한 실모델 호출로 집계하지 않았다.

32K·64K·128K·256K·512K 공식은 합성 route 응답으로 검증했다. 64K 이상 실제 호출은 Portable route의 계약 밖이다. Adapter의 256K/16K caller-declared 값을 해당 규모의 실모델 증거로 사용하지 않았다. 512K 승인 모델·라우트가 확인되지 않았다. 원본은 `r34-semantic-budget.json`, `r34-semantic-context-live.json`이다.

## Architecture consolidation amendment (2026-12-06)

The existing Workflow LLM Planner now obtains its planning output cap from
`runtime_config.get_call_token_limits`; the product default no longer forces the old 1,600-token cap.
The paired B1/R1 experiment pins 1,600 to hold the planning condition constant. The observed portable
route cap was 32,768 context and 4,096 output for this evaluation. No 256K/512K or 16K-output live
qualification is recorded for this route. This change does not unify independent document, archive
and tool history budgets. Full payload accounting and large-context qualification remain open.
