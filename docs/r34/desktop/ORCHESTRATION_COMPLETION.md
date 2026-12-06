# R3.4 Desktop 오케스트레이션 통합 검증

`WO-R34-ORCHESTRATION-COMPLETION Rev.2.0` · 기준선 `285a3ed` · QA 코드 `5f4f7d6` · **QA opt-in / Release HOLD**

기존 Portable Desktop Gateway와 NVIDIA `nvidia/nemotron-3.5-super-vl-120b-a12b`로 합성 데이터를 검증했다. 모델 내 비교에는 동일한 모델, temperature 0, reasoning off를 적용했다. 응답 상한은 근거 합성 384, LangGraph 192, 메모리 응답 64, 메모리 추출 768 토큰이었다. 모델 측 토큰은 응답 `usage`, 지연은 Desktop 측 실측이다. 관측한 호출에서 HTTP 429는 발생하지 않았다.

## Intelligence Scorecard

| 항목 | 기준선 | 후보 | 결과 |
| --- | ---: | ---: | --- |
| Gated Recall@10 / Korean / 기존 독립 검색 | 15/24 · 3/12 · 11/16 | 22/24 · 10/12 · 16/16 | 기존 개발 성과. 최종 Candidate Recall과 신규 독립 검색 미검증 |
| 기존 8개 Grounded / Citation / No-answer | 4/4 · 4/4 · 4/4 | 4/4 · 4/4 · 4/4 | 기존 소규모 평가 유지 |
| 신규 독립 10개 Grounded / Citation / No-answer | 4/5 · 4/5 · 4/5 | 4/5 · 4/5 · 4/5 | 첫 후보 비교. 후속 두 교정은 개발 진단 2/2 |
| 추가 독립 8개 Grounded / Citation / No-answer | 3/4 · 3/4 · 2/4 | 2/4 · 3/4 · 2/4 | Grounded 회귀. 품질 기준 미달 |
| Semantic Fact Extraction 상태 일치 | 첫 구현 7/12 | 교정 12/12 | 동일 개발 대화 재검. 일반화 미검증 |
| 독립 Semantic Identity / Revision | 미측정 | 2/4 시나리오, 상태 4/8 | 다언어 별칭과 암묵적 변경 실패 |
| Revision 연결 | 첫 구현 3/4 | 교정 4/4 | 동일 개발 대화 재검 |
| Long-horizon 응답 / 중요 제약 | 12/12 · 4/4 | 12/12 · 4/4 | 50·100·200·500턴. 답변 증분 없음 |
| Context pressure, 동일 1,600 예산 | 고정 595t | 우선순위·관련도·utility 각 575t | 동일 1건 정답. 정책 우열 미확정 |
| 상태 기반 실행 / 작업 성공 | M2 4/5 | M7 5/5 | 아래 다섯 작업에 한정 |
| 도구 복구 | 0/1 | 1/1 | 실제 미인덱스 읽기 복구 |
| 필수 검증 | 기존 정책 | 기존 정책 유지 | 정책 회귀 검증. 실제 Vision 및 Safe Commit 열린 상태 |
| M2/M7 입력 / 모델 호출 | 45,029t · 7회 | 2,927t · 6회 | 입력 −93.5%. 허용 Tool Schema만 전송한 효과 포함 |
| M2/M7 요청 완료 지연 중앙값 | 818ms | 419ms | 5개 작업, p95 및 TTFT 별도 미검증 |

## A. 근거와 모델 입력

`AGCORE_CONTEXT_DEDUP_ENABLED`는 근거 압축, 구조화 합성, 답변 수정과 독립이다. 동일 스코프의 완전한 중복을 모델 메시지에서만 투영하며 최신 결과, 인용 ID, 근거 인용문, 도구 호출과 응답의 연결, UNTRUSTED_DATA 경계를 보존한다. 기존 Tool Result와 Archive는 보존한다. 같은 문서의 최신 결과와 일부만 겹치는 결과는 유지한다. `AGCORE_WORKSPACE_ADAPTIVE_DISTILLATION_ENABLED`는 질의 조건을 기준으로 제한된 근거를 선택한다. 단순 질의, 복수 문서 분산, 기존 Revision 우선 정책, 무결과일 때 한 번의 보조 검색을 적용한다. 검색 후보 형성과 최종 근거 선택은 별도 단계다.

기존 8개 AGCore 모델 경로에서 기준선 46,697t / 8회 / 804ms, 독립 중복 제거 7,940t / 8회 / 699ms, 전체 교정 5,057t / 6회 / 810ms였다. 각 구성에서 8/8이었다. 신규 첫 독립군은 기준선 83,055t / 10회 / 867ms, 중복 제거 12,663t / 10회 / 652ms, 초기 전체 후보 7,577t / 10회 / 734ms였다. 독립 중복 제거는 신규군 유보가 4/5에서 3/5로 감소했다. 추가 독립군은 기준선 60,024t / 8회 / 806ms, 교정 후보 6,013t / 8회 / 1,003ms였다. 비용 절감에도 품질·지연 비회귀 요건이 남아 있다.

첫 독립군에서 한영 표현 차이로 검색이 근거 없이 종료된 경우와, 특정 장소의 부재를 설명하는 응답을 유보 상태로 반영하지 못한 경우를 분리했다. 교정 후 해당 두 건을 개발 회귀로 실행해 통과했다. 추가 독립군의 후보 실패 4건 모두 기대 근거와 인용 ID가 Gateway 입력에 있었다. 1건은 답변의 조건 누락, 1건은 근거 중 잘못된 인용 선택, 2건은 답이 없는 질문에 대해 부재 설명이나 제한 조건만 답하고 유보 상태를 반환하지 않은 경우였다. 이 집합의 점수를 인정한 상태로 후보를 유지했다. 일반 채팅 동기 검증 호출은 추가하지 않았으며 검증이 필수인 실행은 기존 정책을 유지한다.

## B. 의미 메모리

`AGCORE_SEMANTIC_MEMORY_SCOPE=tenant|owner|service`가 명시된 Desktop QA 범위에서 사용자 Archive에 남은 발언만 기존 Gateway로 추출한다. 의미 모델이 속성 및 이전 ID를 제안하고, 결정론적으로 원문 인용과 값, 현재 스코프, Snapshot의 활성 ID, 변경 순서와 Lease를 검증한다. `pending`, `active`, `superseded`, `conflict`, `tombstoned`를 관리한다. 작업은 기존 SQLite Archive 안에서 재시작 이후 재개 가능하다. 대기 중인 변경은 최신 발언의 기존 대화 경로가 우선한다. 긴 이력에서는 관련 기존 사실과 최근 사실을 함께 모델에 전달하고, 최신 Snapshot에서 오래된 검증 사실을 삭제하지 않는다.

첫 평가에서 신규 확정 사실을 변경으로 해석하며 미결 상태로 남기는 사례가 있었다. 추출 계약에 확정·변경·불확실성 구분, 기존 ID 요건, 별개의 속성 기준을 명시하고 동일 개발 대화를 재실행했다. 올바른 값과 상태 7/12→12/12, 변경 연결 3/4→4/4였다. 최종 개발 재검의 두 후보는 답변 12/12, 오래된 값 응답 0건이었다. 기존 Archive+Compacting만 사용한 비교 모드 12회·8,345t, 후보 전경 12회·9,198t에 Background 12회·4,699t가 더 들었다. 총 850턴에서 100턴당 Background 1.41회였으며 Queue 투입부터 처리 완료까지 평균 2,344ms, 최대 3,331ms였다. 일반 Chat에 추가 필수 동기 모델 호출은 없다. 재시작·가짜 인용·중복 작업·스코프 격리는 결정론적 테스트로 검증했다.

추가 독립 실제 모델 평가에서 동일 Entity의 서로 다른 속성과 미확정 충돌은 각각 통과했다. 한국어/영어 별칭 변경은 새 값으로 연결되지 않았고, 명시적인 변경 표현 없이 계약과 열쇠 반납으로 나타낸 변경은 Background Trigger에 잡히지 않았다. 7회·2,624t로 2/4 시나리오와 4/8 기대 상태를 충족했다. 두 실패 모두 이전 값이 활성 상태로 남았다. 운영 승격에 필요한 Stale Fact Injection 0과 고밀도 사실 처리 성능은 열린 상태다.

## C–E. 예산, 정책, 복구

`AGCORE_CONTEXT_SELECTION`에서 `priority`, `relevance`, `utility`를 선택할 수 있다. 필수 시스템 메시지와 현재 사용자 작업을 예약하고, 오래된 대화·도구 교환을 묶어 관련도, 최신성, 토큰 비용으로 나머지 공간에 배치한다. 과도한 필수 입력은 기존 Gateway Reject 및 제한 Retry를 따른다. C 비교는 동일 1,600t 예산 초과의 한 작업에서 수행했다. Vision·Tool Schema·Output Reserve를 포함하는 **전체** 컴포넌트 공용 할당 및 충분한 압력 평가군은 열린 상태다.

`AGCORE_ACTION_POLICY_ENABLED`에서 단순 직접 답변, scoped Memory 조회, 읽기 계획, 도구 실행, 증거 부족 유보, 조건부 검증을 실제 LangGraph 전이와 연결한다. Validator를 거친 제안과 실제 실행을 구분해 결과·다음 상태·latency·usage를 기록한다. 추적에는 원문 Prompt를 넣지 않는다. 일반 질문과 논리 질문에서 `DIRECT_ANSWER`가 실행됐으며 Provider 호출은 각 한 번이었다. 문서 접근 여부는 기존 파이프라인과 스코프를 사용한다. 범용 별도 Clarification과 다단계 재계획 전이, 복수 질문 유형의 실모델 검증은 열린 상태다.

`index_not_ready`가 실제 발생한 미인덱스 텍스트 파일에 대해 M2는 후속 `direct_parse`로 `unsupported_media_type`을 받고 종료했다. M7은 `PREPARE_READ` 후 동일 스코프와 파일에 허용된 `auto` 읽기를 실행하고 NVIDIA가 정확한 코드를 답했다. 작업은 M2 1,662ms, M7 458ms였다. 계산은 각 모델 2회, 도구 1회로 양쪽 모두 성공했다. 권한 거부와 결과 미확정 쓰기의 반복 실행은 기존 Validator 차단을 유지하며, 실제 복구 결과는 읽기 한 건으로 한정한다.

## F. 통합 비교와 미결 항목

| 모드 | 실모델 성공 | 입력 토큰 | 범위 |
| --- | ---: | ---: | --- |
| M0 Adapter 직접 호출 대조군 | 2/2 | 68 | Desktop Adapter 경유. Pure Provider M0는 BYOK 원문 없이 미실행 |
| M1 Gateway only | 2/2 | 68 | 일반 채팅·논리 두 건 |
| M2 기존 Runtime | 4/5 | 45,029 | 일반·논리·Context Pressure·계산·읽기 복구 |
| M3 독립 중복 제거 | 4/5 | 44,826 | M2와 같은 다섯 작업. 중복 근거 효과는 A의 문서 평가 참조 |
| M4 검색·Compacting 정책 | 4/5 | 44,934 | 같은 다섯 작업. 검색 정확도는 기존 개발 평가와 A 참조 |
| M5 의미 메모리 / Context | 12/12 · 1/1 | 메모리·Context 별도 | 메모리와 Context 모듈의 개별 평가. 동일 5개 작업 공동 M5는 미실행 |
| M6 실행 정책·복구 | 5/5 | 2,988 | 같은 다섯 작업 |
| M7 통합 후보 | 5/5 | 2,927 | 같은 다섯 작업. 메모리·Vision을 요구하는 작업은 이 표본에 없음 |

Gateway+Adapter 통제 egress의 스트림·비스트림 84건에서 메시지 해시가 일치했다. NVIDIA HTTP 경계만 모의 처리했으며 실제 외부 egress body 해시는 미관측이다. 현재 Desktop BYOK 경로의 NVIDIA 응답은 실측했다. 실제 fallback은 승인된 두 번째 Provider 설정이 없고, Vision은 현재 Adapter의 `image=false` 상태라 검증할 수 없었다. Office DOCX/PPTX·렌더·Vision 계약 테스트 24건과 Gateway 계약 18건은 통과했다. 실제 Vision 기반 Safe Commit, Office 보정, Canvas 실응답 스트리밍과 First Content p95는 열린 상태다. Private Frozen Benchmark, Blind A/B, Pi/Nano 및 운영 검증은 별도 단계다. 10K/100K 최신 p95, TTFT, 준비·실행 단계별 전체 자원 비용은 이 작업에서 재측정하지 않았다.

신규 독립 10개와 이후 추가 독립 8개의 fixture SHA-256은 Manifest에 기록했다. 실제 NVIDIA 응답과 측정치, 정책 단계, 각 결과 파일의 SHA-256은 로컬 `evidence/r34-orchestration-completion-scorecard.json`에서 확인할 수 있다. `tests/bench/r34_completion_export.py`가 기존 Portable 결과에서 Research-Hub용 JSON을 생성한다. Git에는 코드와 합성 평가 정의를 포함했다. 자격 증명, 운영 사용자 데이터, 비공개 평가군과 로컬 원본 결과는 로컬에 보존한다.

최종 코드의 R3.4 범위 회귀는 79건 통과했다. 통합 적용 직전의 실행 정책·워크스페이스를 포함하는 확장 회귀는 110건 통과했으며 마지막 Fact 보존 변경은 집중 6건과 최종 R3.4 범위에 포함했다. HD2AI Canvas·대화 동기화·Artifact Draft 계약 78건이 통과했다. 두 AGCore 묶음의 중복 테스트는 합산하지 않는다.

Windows 전체 실행에서 기준선은 1,169 통과, 13 실패, 179 스킵이었고 후보는 1,174 통과, 13 실패, 179 스킵이었다. 실패한 테스트 ID는 모두 일치했다. 12건은 Windows symlink 권한 오류였고, 나머지 대용량 문서 분석은 두 버전의 격리 실행에서 통과했다. 비교 JSON은 로컬 `evidence/r34-completion-windows-regression.json`에 보존했다.
