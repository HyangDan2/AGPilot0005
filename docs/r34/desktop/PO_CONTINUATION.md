# WO-R34 PO Directive · Wave 1.1 Closure 및 Wave 2/3 Continuation

2026-12-05 · 기준 SHA `8d3f5a3de136c6426030cdc5f74ba5c29f3a4844` · Development GO · Release HOLD

## Wave 1.1 Ablation

직전 실제 평가에 사용한 진단 8건에서 동일 검색/ContextAssembler를 실행했다. 아래 수치는 AGCore 추정 입력 토큰의 평균이다. 실제 Provider 토큰과 별도로 사용한다.

| 요소 | 기준 | 변경 후 | 관측 |
| --- | ---: | ---: | --- |
| 중복 Tool JSON 제거 | 8,067 | 1,507 | 근거 구절과 신뢰 경계만 유지. 검색과 구절은 동일 |
| Evidence Passage Selection | 1,507 | 767 | 중복 제거 이후에 적용. 평균 구절 8.75 → 3.75, 모든 필수 정답 문서 4/4 유지 |
| Structured Grounded Synthesis | 767 | 1,191 | 스키마, 근거 지침, 마지막 질문에 약 424 토큰 추가 |
| Answer Verification / Correction | 1,191 | 교정 1회당 추가 약 1,213 | 로컬 정확 인용 검사 최대 0.11ms. 모의 잘못된 인용은 모든 비어 있지 않은 입력에서 거절. 추가 생성은 실제 검증 실패 시에만 허용 |

직전 동결 평가군 8건도 실제 로컬 임베딩으로 다시 조립했다. 전체 필수 정답 문서 4/4를 유지했고, 중복 제거 뒤 평균 입력 추정은 952 → 539토큰이었다. 이 결과는 조립 회귀로 분류한다. 기존 질의 8건의 교정 후 전체 실제 모델 재채점과 구성 요소별 실제 정확도·지연 A/B는 이번 승인 예산으로 실행할 수 없었다. 최초 Wave 1.1 독립 답변 평가 및 기존 Runtime 품질 기준선을 그대로 유지한다.

새로 동결한 합성 코호트 `r34-po-continuation-synthetic-v1`의 Canonical SHA-256은 `3343aab62a5e42f4eba7336e99e116e6cd3258e009c276050962839f3993f7dd`다. 기존 Desktop Gateway와 AGCore 모델 단계에서 마지막 두 번의 NVIDIA 생성 호출을 사용했다. QA 정책은 두 질의에 최소 근거를 선택했고 정답·인용 1/1, 무근거 유보 1/1이었다. 실측은 각각 531/630토큰과 678/585ms였다. 전체 승인 상한 72호출을 소진했다. 누적 Provider 보고 토큰은 193,006으로 250,000 한도 이내다. 이 두 건은 기능 확인이며 정확도 또는 지연 비회귀 판정의 근거로 사용하지 않는다. Wave 1.1은 QA opt-in으로 유지한다.

## Wave 2/3 독립 후보

| 항목 | 실제 Runtime 변경 | 변경 전후 증거 |
| --- | --- | --- |
| OPT-02 Natural-language Memory Lifecycle | Archive에서 영어·한국어의 명시적 이전값 → 새값 표현을 같은 사실과 연결한다. 유일하게 일치하는 현재값만 대체한다. 애매하거나 오래된 변경은 pending으로 유지한다. 현재 투영에는 이전값과 미확정값을 숨기고, 역사 조회와 기존 원본은 보존한다. 기존 요약 스냅샷에 버전을 부여했다. | 좁은 합성 전환 0/2 → 2/2. 단계 처리 p50 영어 0.03 → 0.06ms, 한국어 0.03 → 0.04ms, 각 40회. 재시작과 타 사용자 격리를 Archive 테스트로 확인. 생성 호출 0회. 간접·멀티턴 추론 및 비동기 추출 자격은 열린 상태 |
| OPT-04 Adaptive Context Budget | 검증기가 승인하는 범위 안에서 이미 확보된 단순 근거의 모델 입력 상한을 낮춘다. 중복 근거를 압축보다 먼저 투영하고, 단순 최종 합성은 선택 도구 스키마를 전송하지 않는다. 큰 입력이나 근거 확장·검증은 기본 상한을 따른다. | 동일 1,900토큰 추정 상태에서 모델 요청 상한 12,000 → 4,096. 실제 선택·실행과 현행 필수 검증 경로의 분리 확인. Provider 측 지연 비회귀는 열린 상태 |
| OPT-05 State-dependent AGPolicy | 명시된 자료, 근거 개수·출처 수, 복합 질문, 부분 결과, 이전 도구 오류와 검증 요건으로 일곱 전략을 제안한다. 기존 LangGraph와 ActionValidator가 승인·실행을 담당하고 전략, 실행 방식, 토큰 추정치를 구분해 남긴다. | 여덟 상태 전이 계약 검증. 권한·한도 검증을 그대로 적용한다. 검증 필요 상태에 낮은 검증 정책을 제안하면 거절하며 기본 설정 복구에도 검증 요건을 유지한다. 독립 실제 표본 두 건에서 최소 근거 전략 확인 |
| OPT-06 Result-aware Tool Recovery | 권한 거부, 일시 오류, 오류 인자, 사용 불가, 검증 실패, 정상 빈 결과를 구분한다. 지정된 읽기 전용 작업의 일시 오류만 동일 인자로 한 번 재시도할 수 있다. 결과가 불명확한 Workspace 쓰기는 같은 대상의 내용이 달라져도 재실행을 거부한다. | 통제된 일시 오류에서 허용 재시도 0 → 1, 두 번째 재시도 거절. 불명확한 쓰기 후 변경 인자를 차단하고 다른 Workspace의 독립 작업을 유지. 모델 주도 복구 성공률의 실제 반복 평가는 열린 상태 |

후보 토글은 `AGCORE_NATURAL_MEMORY_ENABLED`, `AGCORE_ADAPTIVE_EVIDENCE_POLICY_ENABLED`, `AGCORE_RESULT_AWARE_RECOVERY_ENABLED`다. 기본 설정은 모두 꺼져 있고, 기존 `AGCORE_WORKSPACE_EVIDENCE_DISTILLATION_ENABLED` 및 `AGCORE_GROUNDED_SYNTHESIS_ENABLED`는 보존했다. 정책의 Selective Verification은 일반 합성에서만 후보를 분기한다. 파일 생성·검증·안전 저장과 공개 문서 전용 경로에는 기존 검증 절차를 적용한다.

## 검증과 재현

AGCore 범위 회귀 87개 통과. Wave 1.1의 64개 회귀를 포함한다. 기존 500턴에서 현재 근거 51/51, 개정 8/8, 핵심 결정 10/10을 다시 확인했다. 이번 변경은 OPT-01 검색 랭킹과 OPT-03 기본 압축 코드를 변경하지 않았다. 진단 재현은 기존 `tests/uat_live/r34_synthesis_matrix.py`의 `--cohort diagnostic --mode ablation`을 사용한다. 과거 동결 조립 회귀는 `--cohort fresh --mode ablation`이다. 메모리 전환은 기존 `tests/bench/r34_baseline_local.py --only natural-memory`에서 비교한다. 실행마다 로컬 `--state` 또는 `--out`을 지정한다. 원시는 `evidence/po-continuation-*.json`에 저장했다.

통합 기준 ≥90% grounded answer, ≥95% citation 및 ≥95% no-answer를 유지한다. Release HOLD. Main Merge와 Production Deployment는 없다.
