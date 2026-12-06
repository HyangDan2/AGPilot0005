# WO-R34-ORCHESTRATION-OPTIMIZATION Rev.2.0 · Wave 1

2026-12-04 · AGCore `recovery/r34-desktop` · **Release HOLD**

## 범위와 실험 예산

시작 체크아웃은 AGCore `c99c359d14e2ce015a50ab8bb35704d2432e2faf`였다. 나머지 저장소와 Desktop 모델 설정은 `RECOVERY_MANIFEST.json`을 따른다. 승인된 로컬 Qwen3 0.6B Vulkan 임베딩과 기존 NVIDIA Nemotron 3.5 Super VL 경로만 사용했다. 생성 실험은 직렬로 진행했다. 구조화 골드 스모크 5건, 독립 검색 기반 답변 8건, 동일 조건 압축 A/B 4건, 한국어 수치 판정기를 교정한 압축 A/B 4건으로 실제 생성 요청은 21건이었다. 이 Wave의 한도는 24건, 입력·출력 합계 160K 토큰, 단일 GPU 8 GiB, 동시 인덱싱 프로세스 최대 2개, 프로세스당 RAM 목표 2 GiB, 실험 시간 약 1시간이었다. HTTP/스키마 계약이 깨지면 해당 배치를 종료한다. 추가 비동기 생성 호출과 보통 채팅의 필수 동기 생성 호출은 각각 0회다.

개발 평가군은 기존 `desktop-synthetic-rag-smoke-v2`, SHA-256 `f3267429998f01184c51f2e94381cc884721c220dfd7365ee66670c0ba60e077`, 및 기존 `r34-longhorizon-witness-v1`, seed 3404를 그대로 사용했다. 독립 평가군은 별도 작성자가 알고리즘 변경 전에 동결한 `tests/bench/fixtures/r34_wave1_independent_v1.json`이다. 정규화 SHA-256은 `adc1ed02bf99e4f203bafe525755121e3fdca7c08f4438769159710677d9965e`이다. 합성 문서 16개, 답 있는 검색 질의 16개, 답 없는 질의 8개, 추가 대화 검증 명세 8개, 도구 복구 명세 4개를 담는다. 이 자료의 정답은 저장소에서 읽을 수 있다. 기존 Private/봉인 및 Blind 평가군은 사용하지 않았다.

## 공유 상태 계약

`conversation_archive.py`의 상태 레코드는 `fact_id`, `fact_key`, `value`, `source_ref`, `source_revision`, `kind`, `importance`, `confidence`, `status`, `supersedes_id`를 유지한다. 지속 범위는 기존 Archive의 tenant/owner/service/conversation과 branch lineage에서 상속한다. 갱신 순서는 Archive의 증가하는 `server_seq`와 원본 저장 시각에 근거한다. 레코드는 발췌 근거이고, 날짜·시간과 원문은 기존 Archive에서 확인한다. 레거시 요청의 소스 표시는 해당 요청에 포함된 사용자 메시지의 해시로 제한된다.

상태는 active, pending, superseded, conflict를 구분한다. Tombstone은 미래 메모리 수명주기 항목이다. 동일 계보의 명시적 정정만 이전 active를 대체한다. 모호한 후보와 미승인 문구는 현재 확정값보다 앞세우지 않는다. Assistant 메시지를 사용자 확정 사실로 접수하지 않는다. Archive의 기존 `summary` 저장소에 파생 데이터만 저장하고, 방법 버전으로 기존 요약과 구분한다. 새 테이블이나 별도 모델을 추가하지 않았다. 새 delta에 적용한 상태는 원문 Archive로부터 재구성할 수 있다.

## OPT-01 Adaptive Evidence Selection

기존 Hybrid는 Lexical과 Dense 결과를 RRF로 합친 뒤 최대 단어 커버리지나 절대 코사인으로 검색 전체의 통과 여부를 선택한다. 개발 Trace에서 한국어의 정답 청크는 차단된 9건 중 8건에서 컷 이전 1위였고, 서로 다른 언어의 질의·근거 사이에는 단어 커버리지가 0이었다. 나머지 한 건은 게이트 전에 이미 후보 10개 밖이었다.

후보는 기존 게이트를 그대로 적용한 뒤, 탈락한 semantic 결과에 대해 서로 다른 문서 5개 이상의 코사인 분포, 선두와 차점 간 차이, 선두와 배경 순위 간 차이, lexical/dense 동시 지지를 확인한다. 강한 상대 신호가 있는 경우만 기존 결과를 `tentative`로 되살린다. 검색의 후보 통과와 답변 가능성은 별개로 기록하며, 제품 ContextAssembler는 잠정 근거에서 직접 인용을 찾지 못하면 유보하도록 안내한다. 명시적인 문서 범위와 현행 revision 필터, 기존 인접 청크 억제를 유지한다. 기존 임베딩 교체와 재색인은 필요 없다. 개발 후보 설정은 `AGCORE_WORKSPACE_ADAPTIVE_EVIDENCE_ENABLED=true`다.

| 지표 | 기준 | 후보 | 결과 |
| --- | ---: | ---: | --- |
| 개발 ungated Recall@10 | 23/24 | 23/24 | 개발 기준 충족 |
| 개발 gated Recall@10 | 15/24 | 22/24 | +7 |
| 개발 gated 한국어 / 영어 | 3/12 / 12/12 | 10/12 / 12/12 | 개발 기준 충족 |
| 개발 무응답 검색 오탐 | 4/8 | 4/8 | 동률 |
| 독립 gated Recall@10 | 11/16 | 16/16 | +5 |
| 독립 무응답 검색 오탐 | 5/8 | 5/8 | 동률 |
| 개발 검색 p95 / 조립 토큰 p50 | 126.68ms / 525 | 128.29ms / 560 | +1.61ms / +35 |
| 독립 검색 p95 / 조립 토큰 p50 | 139.00ms / 539 | 150.12ms / 547 | +11.12ms / +8 |

실제 NVIDIA 구조화 골드 Oracle은 5/5 통과했다. 후보에서 실제로 검색한 근거를 사용한 별도 스모크는 스키마 8/8, 응답 가능한 질의의 인용 계약 1/4, 정확한 근거 기반 답변 0/4, 답 없는 질의 유보 2/4였다. 후보 10개 안에 정답이 있더라도 질문과 직접 연결되지 않는 문서의 장소·시각을 선택하거나 질문의 세부 슬롯을 생략했다. 이번 결과는 검색 recall만으로 승격할 수 없음을 보여준다. 함께 읽을 문서의 개수 및 순서를 재선정하고, 질문의 모든 조건을 근거가 지지하는지 확인하는 합성 전 검증이 다음 후보의 우선 변경점이다. 기준점과 다른 모델·쿼리로 바꾸어 실패를 제거하지 않았다. 동일 독립 평가군에 임계값을 맞추지 않았다.

## OPT-03 Semantic Incremental Compacting

기존 요약은 오래된 대화의 앞부분에서 텍스트를 순서대로 복사했다. 후보는 현재 사용자 진술과 이전 구조화 상태를 접고, 핵심 결정·제약과 현재 사실을 예산 안에서 우선한다. 명시적 정정이 선행 레코드와 유일하게 연결될 때만 대체하고, 현재 질문에는 과거 값을 숨긴다. 과거 질문에는 `superseded` 표시와 출처를 유지한다. 최신 요청과 진행 중인 도구 호출 쌍을 보존하고, Gateway 안전 재시도에서 필수 시스템 지침과 요청 보존을 검사한다. QA 설정은 `AGCORE_SEMANTIC_COMPACTION_ENABLED=true`다.

| 500턴 · 예산 12,000토큰 | 기준 | 후보 |
| --- | ---: | ---: |
| 현재 근거 보존 | 0/51 | 51/51 |
| 개정된 최신 근거 | 0/8 | 8/8 |
| 과거 값만 남은 개정 사례 | 7/8 | 0/8 |
| 핵심 결정 | 0/10 | 10/10 |
| 추정 압축 입력 | 76,100 → 11,378 | 76,100 → 약 11,350 |

500턴 지연은 후보 약 16–25ms였다. CPU 부하에 따라 변하는 소표본이며 이 값을 p95로 사용하지 않는다. Gateway 경유 실제 NVIDIA A/B의 2개 질문에서 기준은 0/2, 후보는 2/2였다. 임의 선행 메모리를 넣지 않았으며, 같은 현재 조사와 개정 사례에서 기준 모델만 이전 값을 답했다. 포괄적인 자연어·간접 정정과 다국어 사실 식별자 연결은 다음 수명주기 작업의 별도 문제다. 이번 수치로 500턴의 실제 응답 정확도 전체를 주장할 수 없다.

## 통합·회귀·전환 판정

- 후보는 기존 `WorkspaceRetriever`, `ContextAssembler`, `ConversationArchive`, `ContextManager`, LangGraph 모델 단계에서 호출된다. AGCore의 동기 외부 호출과 제품용 신규 Runtime을 추가하지 않았다.
- AGCore 범위 회귀는 53개, Gateway Prompt/Fallback 계약은 18개 통과했다. Gateway 및 Adapter의 기존 송신 경계 합성 Sentinel/Hash와 실제 Provider 응답 계약을 함께 확인했다. 실제 NVIDIA 내부 수신은 관측 범위 밖이다. Desktop에는 실제 fallback 경로가 없다.
- 두 후보는 개발용 opt-in이다. OPT-03의 수치 목표와 제한된 실제 모델 스모크는 통과했다. OPT-01의 실제 검색 근거를 바탕으로 답변하는 단계가 실패했으므로 통합 Wave 1의 승격 게이트는 열려 있다. 해당 결과를 전제로 하는 RAG·도구 기반 정책 합격 판정은 보류한다.
- Office Vision에는 활성 grant가 없다. Blind qualification, Pi/Nano, 운영 환경 평가와 Release Acceptance는 별도다.

원시 결과는 상위 `evidence` 폴더의 `opt-wave1-*.json`에 있다. 실제 Oracle 답변 원문을 저장하는 경로는 검증군의 합성 질문·문구로 검증한 입력에만 허용한다. 기타 실측에는 원문과 인증 정보가 포함되지 않는다.

```powershell
$fixture = 'tests/bench/fixtures/r34_wave1_independent_v1.json'
..\.venv\Scripts\python.exe tests/bench/r34_desktop_semantic_smoke.py --desktop-state ../.state/desktop --state ../.state/opt-wave1-recheck --out ../evidence/opt-wave1-recheck.json --gated --trace --adaptive --validation $fixture --oracle-sample-out ../evidence/opt-wave1-oracle-suite.json
..\.venv\Scripts\python.exe tests/uat_live/run_r34_desktop_oracle.py --desktop-state ../.state/desktop --mode gateway --out ../evidence/opt-wave1-answer-recheck.json --synthetic-suite ../evidence/opt-wave1-oracle-suite.json
..\.venv\Scripts\python.exe tests/uat_live/run_r34_desktop_benchmark.py --desktop-state ../.state/desktop --sections compaction --out ../evidence/opt-wave1-live-compaction-recheck.json
```
