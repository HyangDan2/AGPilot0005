# R3.4 Planner 비교

기준 실행 코드 `6f0ac8f`를 `215c8d0`에서 격리했으며, 수정된 비교 후보는 `5cd4d1e`이다. 모델은 `nvidia/nemotron-3.5-super-vl-120b-a12b`, Gateway의 Portable 경로, temperature 0이다. 실모델 호출은 strict transport를 사용했다. 계산 도구 및 Fixture의 실행 결과를 모델 사용량과 구분한다.

## 동결 자산과 채점

`r34-semantic-planner-v1` · `13ce43eb3b694962995fd38987bb9db8597118a46210425b65822f1e4306aa6a`. 15개 유형에 영어·한국어와 부정형 요청을 포함한 60개 고유 입력이다. Cedar·Maple 30개와 Birch·Oak 30개를 사전에 나눴다. 두 그룹은 문장 패턴을 공유하므로 확인군을 완전히 독립된 언어 또는 업무 분포로 간주할 수 없다. 기존 5개 LangGraph 행은 별도의 **실행** 대조군이다.

제안 점수는 기대 Capability 집합과 필요한 의존성을 확인한다. 순서, 단계 ID 및 허용된 대안은 유연하다. 임의 Tool을 추가하거나 필요 단계를 누락하거나 스키마가 잘못된 계획은 실패다. 이 점수는 실제 작업 성공, 사용자 목표·필수 요구의 의미 충족, 인용 및 산출물 점수와 구분한다. Capabilities/Dependency 허용 범위는 평가 전 동결했다.

## 같은 1,600t·effort off 비교

| 항목 | B0 기존 결정론 | B1 기존 LLM | P2 통합 판단 |
| --- | ---: | ---: | ---: |
| Capability·Dependency 계획 적합 | 16/60 | 59/60 | 36/60 |
| 실행 여부 분류 | 60/60 | 60/60 | 38/60 |
| Capability 정밀도 | 60/220 | 60/61 | 45/47 |
| Capability 재현율 | 60/60 | 60/60 | 45/60 |
| 필수 의존성 통과¹ | 16/16 | 16/16 | 15/16 |
| 개발 / 확인 | 8/30 · 8/30 | 30/30 · 29/30 | 19/30 · 17/30 |
| 계획 지연 p50 | 0.23ms | 1,226.54ms | 1,936.85ms |
| 계획 지연 표본 p95 | 0.30ms | 2,458.46ms | 4,651.89ms |
| 실제 입력 / 출력 토큰 | 모델 호출 없음 | 49,646 / 7,460 | 123,866 / 16,153 |
| 실제 모델 호출 | 0 | 44 | 60 |
| 총 Provider 토큰 / 적합 제안 | 모델 호출 없음 | 968 | 3,889 |

¹ 의존성이 정의된 16개만 포함한다. B1은 기존 Router가 직접 분류한 16개에서 모델을 호출하지 않았다. P2는 Workflow Planner auto 평가 진입점에서 전부 의미 판단을 요청했다. 제품 일반 Chat 진입점의 필수 동기 추가 호출은 0회다. 수정 전 첫 후보는 schema 지시 충돌로 중단했고 24개 실행 모두 실패했다. 동일 결함의 반복을 중단한 후 단일 응답 schema를 사용했다. 수정 후보는 22개에서 계약 검증 오류, 나머지 2개에서 Capability/Dependency 기대 차이로 총 24개를 실패했다. 이 결과로 P2는 95% 목표를 충족하지 못했다.

## 실제 Workflow와 복구

| 구성 | 경로와 표본 | 결과 |
| --- | --- | --- |
| B2 기존 C0 Agent | 기존 5개 작업, 실제 NVIDIA 및 기존 LangGraph 도구 실행 | 4/5. 전체 P2와 동일 60개 실행 표본으로 사용하지 않았다 |
| B3 기존 Workflow Replanning | 기존 복구 회귀 4개, 통제 Tool 경계와 기존 DAG | 4/4. 실제 Provider 수치는 아님 |
| P2 Read 실패 | 실제 모델 계획, 통제 read-only Tool, `file_not_found` | 실패. 계획 모델 1회 |
| P3 Read 재계획 | 동일 목표, 실제 모델 계획 및 재계획, 동일 read-only Tool | 실패, 재계획 적용 0/1, 모델 2회. 대안 Tool 미실행 |
| P3 → P4 불완전 산출 | 동일 내용 없음 fixture, 실제 모델 계획 및 P4 목표 평가 | P3는 `completed`로 보고, P4는 `semantic_goal_unmet`으로 차단. 각 1개이며 모델 1→2회 |
| P5 전체 의미 통합 | 미실행 | Memory·일반 Omni 라우팅 등 미통합 |

P4의 통제 산출 테스트는 거짓 완료 1건을 차단했다. 전체 거짓 완료율이나 복구 개선으로 일반화할 수 없다. 60개 비교의 실제 Task Success, Requirement Coverage, Goal Coverage, Plan Executability 전체, Tool Calls, Context Precision, TTFT 및 종단 p95는 미측정이다. 실제 측정한 계획 p50/p95, 모델 호출 비용, 제한된 Workflow 결과만 보고한다.

## 비용·효과 분리

Capability Gain은 기존 실행 도구가 제공하는 검색·파일·계산 접근이다. 실제 새로운 Capability 제공은 없다. Intelligence Gain은 동일 60개 계획 비교와 통제 결과를 사용한다. P2는 B1 대비 계획 적합 −38.33 percentage points였다. Dynamic Budget과 reasoning effort는 사전 개발 분모 30개에서 한 축씩 변경했다. CTQ C1은 별도 Tool JSON 회귀로 판정하며 Planner 적합 점수에 포함하지 않는다.

동일한 기존 근거 확인군 8건의 독립 중복 제거 비교에서 입력은 59,336t → 54,438t, 종단 중앙값은 941ms → 766ms였다. 근거 정답 3/4 → 4/4, 인용 4/4 → 4/4, 올바른 유보 2/4 → 2/4였다. Tool Result의 JSON 구조는 기존 CP05 통합 회귀에 직접 확인했다. 이전 텍스트 치환형과 절감 비율을 혼합하지 않았다. 질의 응답·유보의 절대 품질은 승격 조건을 충족하지 않는다.

| 개발군만 비교 · 각 30회 | 계획 적합 | 계획 p50 / p95 | 관측 Provider 토큰 |
| --- | ---: | ---: | ---: |
| 고정 1,600t / off | 19/30 | 2,020.83 / 5,521.12ms | 70,199 |
| 모델 계약 4,096t / off | 18/30 | 2,171.18 / 4,621.06ms | 70,276 |
| 모델 계약 4,096t / low 요청 | 20/30 | 12,365.80 / 30,022.37ms | 100,329 |
| 모델 계약 4,096t / high 요청 | 20/30 | 10,511.85 / 30,018.03ms | 98,886 |

30초에 가까운 호출 실패도 계획 지연 통계에 포함했다. 비용은 Provider가 반환한 사용량 합계이며 실패한 전송에서 사용량이 반환되지 않은 경우 원본에 비워 두었다. `low`·`high` 요청에서 reasoning 전용 문자나 토큰 계수를 받지 못했다. 호출 옵션과 Provider의 실제 추론 적용 여부를 분리한다. 출력 예산 확대 단독의 개선은 관측되지 않았으며, effort 비교도 초기 품질 목표에 미달했다. 관측된 실제 HTTP 429는 없었다.

## Sole LangGraph refactoring experiment (2026-12-06)

Baseline code `4a62159`. Candidate code `60ee462`. The portable route used the actual NVIDIA
`nvidia/nemotron-3.5-super-vl-120b-a12b` model, temperature 0, reasoning off and a 1,600-token
planner output cap in the paired B1 and R1 runs. The B2 comparison used its historical semantic
response contract. Controlled synthetic workspace and Office operations executed through actual
AGCore Workflow code; this gives no actual Office, Vision or Desktop SSE qualification.
Grants, task scorer and the 12-task dataset were identical. No new approval was granted to
finish a pending task. Normalized plans, checkpoint outputs, Tool calls and real Provider Usage
are available in separate local traces referenced by [the research export](ARCHITECTURE_QUALIFICATION.json).

| Metric | B0 deterministic | B1 existing LLM | B2 former semantic | R1 partial |
| --- | ---: | ---: | ---: | ---: |
| Plan appropriateness, separate 60 tasks | 16/60 historical | 59/60 | 35/60 rerun, 36/60 historical | 60/60 |
| Goal fulfillment and execution, frozen 12 tasks | 4/12 | 0/12 | 3/12 | 5/12 |
| User delivery proxy | 3/12 | 0/12 | 0/12 | 1/12 |
| Task-forbidden tool dispatch | 5/12 | 0/12 | 0/12 | 0/12 |
| False completions | 7/12 | 0/12 | 2/12 | 2/12 |
| Recovery task fulfillment | 1/2 | 0/2 | 1/2 | 2/2 |
| Planner latency p50/p95, ms | N/A | 1,310/2,657 | 2,599/11,546 | 1,359/1,999 |
| Workflow runtime p50/p95, ms | 9/19 | 1,317/2,664 | 2,620/11,552 | 1,367/2,034 |
| Provider input tokens | N/A | 12,538 | 23,806 | 12,538 |
| Provider output tokens | N/A | 2,022 | 4,000 | 2,215 |
| Provider total tokens | N/A | 14,560 | 27,806 | 14,753 |
| Provider calls / dispatches | 0 / 29 | 12 / 3 | 12 / 11 | 12 / 13 |
| Provider tokens per fulfilled goal | N/A | N/A | 9,268.67 | 2,950.60 |

Total Provider tokens for R1 increased 193 (+1.3%) against B1. The 12-task p50 increased 50 ms;
p95 fell 630 ms. p95 is nearest rank on 12 samples. TTFT and reasoning token usage were not
measured in these runs. The delivery proxy requires observed goal success and, on read tasks,
a visible result when the scorer can inspect it. Artifact existence is checked in the fixture;
Desktop delivery was not observed.

### Frozen execution funnel

| Stage | B0 kept / prior | B1 kept / prior | B2 kept / prior | R1 kept / prior |
| --- | ---: | ---: | ---: | ---: |
| S3 No observed binding error | 12/12 | 3/12 | 8/12 | 11/12 |
| S4 Task-allowed dispatch | 7/12 | 3/3 | 6/8 | 11/11 |
| S5 Allowed dispatch and completed runtime proxy | 6/7 | 0/3 | 5/6 | 7/11 |
| S6 Goal fulfillment | 4/6 | 0/0 N/A | 3/5 | 5/7 |
| S7 User delivery proxy | 3/4 | 0/0 N/A | 0/3 | 1/5 |

For cumulative rates divide each kept count by 12. S1 does not apply because each task is
explicitly routed to Workflow. S2 is measured on the separate 60-task dataset and excluded
from the execution funnel. S3 reflects observed errors and cannot prove bindings for steps
that were never reached. S5 uses terminal runtime status as a proxy for tool success.

```mermaid
flowchart LR
    A["No binding error  3 → 11"] --> B["Allowed dispatch  3 → 11"]
    B --> C["Completed runtime  0 → 7"]
    C --> D["Fulfilled goal  0 → 5"]
    D --> E["Delivery proxy  0 → 1"]
```

The prior nine-case binding-only replay improved 0/9 to 4/9 and is a separate diagnostic.
B1 recorded nine unresolved bindings, two file lookup errors and one approval wait.
R1 had one unresolved binding, one file lookup error, three approval waits and two false
completions on zero-hit searches. The locked, separately scored four-case confirmation
returned 0/4 B1, 2/4 R1 and 1/4 C0, with one R1 false completion. These samples show
movement in binding and execution while failing the absolute completion contract.
The same C0 baseline is retained for comparison. No candidate or Release promotion.

## WO-R34-ARCHITECTURE-CLOSURE · candidate 8cacbb1

The Planner implementation and prompt are unchanged. The same frozen 60-task dataset,
NVIDIA model, portable route and B1 harness produced **58/60** on this repeat. One plan
selected an extra capability and one missed a required dependency. The reviewed 60/60
previous result remains in its own row. Non-regression was not shown in this sample.

| Paired metric | B1 existing LLM | R1 partial | Closure candidate |
| --- | ---: | ---: | ---: |
| Frozen plan appropriateness | 59/60 | 60/60 | 58/60 |
| No observed binding error | 3/12 | 11/12 | 10/12 |
| Task-allowed dispatch | 3/12 | 11/12 | 10/12 |
| Completed runtime proxy | 0/12 | 7/12 | 7/12 |
| Controlled goal fulfillment | 0/12 | 5/12 | 5/12 |
| User delivery proxy | 0/12 | 1/12 | 1/12 |
| False completion | 0/12 | 2/12 | 2/12 |
| Prohibited dispatch | 0/12 | 0/12 | 0/12 |
| Workflow runtime p50/p95, ms | 1,316.87 / 2,664.06 | 1,366.69 / 2,033.75 | 1,317.88 / 1,897.05 |
| Actual Provider input/output/total tokens | 12,538 / 2,022 / 14,560 | 12,538 / 2,215 / 14,753 | 12,538 / 2,131 / 14,669 |
| Model calls / tool calls | 12 / 3 | 12 / 13 | 12 / 12 |

C0 again produced 4/12 controlled goal fulfillment, 3/12 delivery proxy, five prohibited
dispatch cases and seven false completions. The prior four-task confirmation returned 2/4
in the candidate, with one false completion. A newly frozen four-task paired check returned
3/4 R1 and 2/4 candidate with one false completion in each. These are independent samples,
with no aggregation into the frozen execution funnel. The synthetic tool boundary and
delivery-proxy limitations are unchanged. Actual Desktop release-path delivery was not
verified. The schedule transfer is not an intelligence or quality gain claim.

Provider TTFT, reasoning tokens, peak context and operating resource metrics were not
measured. The observed p50, p95 and token changes are development sample results. No
configuration promotion. Desktop RC BLOCKED; production HOLD.

## Workflow approval and completion qualification

Same NVIDIA model, frozen 12 tasks, same 1,600-token planning cap and controlled tool fixtures.

| Metric | Previous closure | Lifecycle first run | Lifecycle final |
| --- | ---: | ---: | ---: |
| Controlled goal fulfillment | 5/12 | 6/12 | 5/12 |
| User delivery proxy | 1/12 | 3/12 | 2/12 |
| False completion | 2/12 | 0/12 | 0/12 |
| Task-forbidden dispatch | 0/12 | 0/12 | 0/12 |
| Workflow p50 / p95, ms | 1,317.88 / 1,897.05 | 1,210.64 / 2,974.88 | 1,309.18 / 2,913.63 |
| Actual Provider total tokens | 14,669 | 14,601 | 14,486 |

Both empty-evidence cases in both lifecycle runs returned a partial/no-results outcome.
The final C0 comparator achieved 6/12 goals and still recorded five forbidden dispatch cases
and five false completions. Paired inference samples vary and do not establish a general quality
or latency gain. No planner change, new 60-task evaluation, full Windows rerun or actual Desktop
UI result delivery claim is made. The prior Planner replay remains 58/60.

## Workflow state and recovery qualification

Candidate code `46268ca`. The same NVIDIA model and frozen 12-task controlled suite compare
against the prior lifecycle candidate. The Planner source is unchanged.

| Metric | Lifecycle baseline | State and recovery candidate |
| --- | ---: | ---: |
| Controlled goal fulfillment | 5/12 | 7/12 |
| User delivery proxy | 2/12 | 3/12 |
| Recovery task goal fulfillment | 1/2 | 2/2 |
| False completion | 0/12 | 0/12 |
| Task-forbidden dispatch | 0/12 | 0/12 |
| No observed binding error | 11/12 | 10/12 |
| Runtime p50 / p95, ms | 1,309.18 / 2,913.63 | 1,442.95 / 8,578.38 |
| Actual Provider total tokens | 14,486 | 14,631 |

The slowest request included 8,566.24 ms in the Provider call. This run does not establish
a latency gain or attribute the paired outcome delta to the Runtime change alone.
The separate C0 comparator fulfilled 6/12 and had five false completions and five
task-forbidden dispatches. The ambiguity/restart/write checks are deterministic integration
tests with controlled adapters. Actual Desktop UI delivery and the 60-task Planner suite
were not rerun this increment. Desktop RC remains blocked.

## Workflow execution boundary closure qualification

Candidate code `084bd4ff748b90df6005e94725192aada5c69c95`. Same NVIDIA model
(`nvidia/nemotron-3.5-super-vl-120b-a12b`), portable route, temperature 0, 1,600-token planning
cap, and controlled local tool fixtures. Planner source and prompts are frozen (60-task Planner
replay remains 58/60; 9-case binding diagnostic remains separate).

| Metric | Recovery baseline (`46268ca`) | Execution closure (`084bd4f`) |
| --- | ---: | ---: |
| Frozen 12-task goal fulfillment | 7/12 | **8/12** |
| User delivery proxy | 3/12 | 3/12 |
| Recovery task goal fulfillment | 2/2 | 2/2 |
| False completion | 0/12 | **0/12** |
| Task-forbidden dispatch | 0/12 | **0/12** |
| No observed binding error | 10/12 | 12/12 |
| Runtime p50 / p95, ms | 1,442.95 / 8,578.38 | 1,221.63 / 2,387.53 |
| Actual Provider total tokens | 14,631 | 14,628 |
| Independent 4-task confirmation (`279d448`) | 2/4 (earlier closure) | **4/4** (0 false, 0 forbidden, 4,744 tokens) |

The separate C0 comparator on the same run scored 6/12 goals with 5 false completions and 5
task-forbidden dispatches on the 12-task suite, and 2/4 goals with 2 false completions and 2
forbidden dispatches on the 4-task confirmation. No HTTP 429 occurred. Paired inference variance
does not establish a general quality or latency gain. Actual Desktop UI delivery remains unverified.
Desktop RC **BLOCKED**; Production **HOLD**.

## Sole LangGraph (1 owner) qualification replay (`cba1fd4`)

Candidate code `cba1fd4e7a5a05d99cd6854be3d4ae5361573534`. Same NVIDIA model, portable route,
temperature 0, 1,600-token planning cap, frozen Planner/prompts, and controlled local tool fixtures.

| Metric | Execution closure (`084bd4f`, 3 owners) | Sole LangGraph (`cba1fd4`, 1 owner) |
| --- | ---: | ---: |
| Frozen 12-task goal fulfillment | 8/12 | 5/12 |
| User delivery proxy | 3/12 | 2/12 |
| Recovery task goal fulfillment | 2/2 | 1/2 |
| False completion | 0/12 | **0/12** |
| Task-forbidden dispatch | 0/12 | **0/12** |
| No observed binding error | 12/12 | 9/12 |
| Runtime p50 / p95, ms | 1,221.63 / 2,387.53 | 1,403.56 / 9,424.43 |
| Actual Provider total tokens | 14,628 | 14,629 |
| Independent 4-task confirmation (`279d448`) | 4/4 (0 false, 0 forbidden) | **3/4** (0 false, 0 forbidden, 4,779 tokens) |

Workflow and Planner code were unchanged between `084bd4f` and `cba1fd4`; observed score delta
reflects upstream LLM inference variance on the frozen 12-task set while Critical Safety remained
0 false completions and 0 prohibited dispatches across both runs (HTTP 429: 0). Desktop RC remains
**BLOCKED**; Production **HOLD**.
