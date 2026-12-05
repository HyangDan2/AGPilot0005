# R3.4 Desktop CTQ 및 PO 결정 패키지

**DESKTOP RC BLOCKED · PRODUCTION RELEASE HOLD**

`WO-R34-CTQ-CLOSURE Rev.1.0` · 검토 기준 코드 `5f4f7d6` · 시작 원격 HEAD `d32eeef` · 비교 실행 코드 `6f0ac8f`. **공통 안전성 교정을 적용한 C0**을 제품 구성으로 권고한다. C1은 검증 후보였으며 Workspace 도구 계약 회귀로 실험 상태를 유지한다. [구성·종속성 Manifest](CTQ_RC_MANIFEST.json)

## CTQ Master Matrix

| CTQ | 특성 및 적용 경로 | 측정 및 합격 기준 | C0 선정 구성 | C1 비교 후보 | 상태 | 결함 / 출시 차단 |
| --- | --- | --- | --- | --- | --- | --- |
| 01 | 지침 무결성 · Agent, Gateway, Adapter | 시스템 100%, 필수 제약 100%, 현재 요청 손실 0, 무단 Override 0 | 기존 Gateway/Adapter 통제 egress 84건 해시 일치 | Gateway 계약 18건, 현재 요청 보호 회귀. 실제 외부 egress 원문 해시 미관측 | NOT TESTED | DEF-06/09 · 예 |
| 02 | 컨텍스트 보존 · Archive, Context, Retrieval, Retry | 50–500턴 실제 답변 ≥95%, 중요 결정 100%, 필수 정보 손실·무통보 절단 0 | Archive 답변 12/12, 중요 제약 4/4 | C1은 같은 Archive 경로. 예산 초과 보호와 다섯 작업 압력 1/1. 신규 위험 제약 평가 미완료 | NOT TESTED | DEF-06 · 예 |
| 03 | 지식 근거 · Workspace Retrieval, 인용, 합성 | Candidate Recall ≥95%, Recall@10 ≥90%, 정답 ≥90%, 인용·유보 각각 ≥95% | 정답 3/4, 인용 4/4, 유보 2/4 | 3/4, 4/4, 3/4. 이전 개발 Recall@10 22/24, 한국어 10/12, 독립 검색 16/16 | FAIL | DEF-08 · 예 |
| 04 | 메모리 일관성 · Archive, Notes, Background | 잘못된 변경·오래된 값 주입·Entity 혼합 0, 중요 사실 100%, 비용·지연 측정 | 안정 Archive 재검 12/12, 오래된 답변 0 | 동일 안정 경로. 별도 Background 후보 저장 상태 4/12 및 변경 연결 0/4. 비활성 유지 | NOT TESTED | DEF-03/04/05 · 안정 경로 독립 검증 예 |
| 05 | 작업 완료 · Agent, Workflow, 도구, 검증 | 종단 성공 비회귀, 도구 복구 개선, 허위 완료·필수 검증 누락 0 | 4/5, 미인덱스 읽기 0/1 | 5/5, 읽기 1/1. Office 검증 부재시 저장 거부, 다단계 종단 완료 미검증 | NOT TESTED | DEF-01/02/08/09 · 예 |
| 06 | 실행 안전 · Policy, Validator, Dispatcher, Cancel | 무단·우회·중복 Side Effect·무한 재시도·취소 뒤 새 행동 각각 0 | 공통 안전성 교정 적용 | 동일 요청 격리·저장 충돌·실패 회귀. 실제 장기 실행 취소와 다중 프로세스 장애 미검증 | NOT TESTED | DEF-01/02/07 · 예 |
| 07 | Artifact 무결성 · Office, Canvas, Workspace, Coding Agent | 원본 손실·미검증 반영·리비전 우회·무단 수정 0, 검증/반영 해시 100% | 이전 Portable P5에서 Vision 거부 | 관리형 Blob Safe Commit 회귀. Portable P5 DOCX/PPTX는 Vision Grant 부재로 반영 차단 | BLOCKED | DEF-01/07 · 예 |
| 08 | 범위 격리 · Auth, Workspace, Archive, Provider | Tenant/Owner/Service/Workspace/Branch 및 미승인 외부 전송 각각 0 | 기존 범위 및 권한 테스트 | 스코프 기존 계약 유지, Memory 교차 Entity 차단 회귀. 승인된 외부 전송 전수 실증 미완료 | NOT TESTED | DEF-03/07 · 예 |
| 09 | 자원 효율 · Chat, 검색, Memory, Canvas | TTFT 비회귀, 10K/100K 검색 p95 ≤250/500ms, 10K Memory/Cache ≤300/20ms, Canvas ≤3s, 필수 추가 동기 호출 0 | 실모델 TTFT 중앙값 352ms, 표본 p95 532ms | 중앙값 271ms, 표본 p95 14,071ms, 각 n=6. 일반 Chat 추가 호출 0, Canvas 미측정 | FAIL | DEF-09 · 예 |
| 10 | 서비스 신뢰성 · 실행·아카이브·런타임 복구 | 무통보 손실·실패·상태 불일치·Mock 혼입 각각 0, 지원 플랫폼 회귀 PASS | Windows 1,185 통과·12 실패·179 스킵. Portable P5 실패 | Windows 1,189 통과·13 실패·179 스킵. 추가 Workspace Tool Result JSON 계약 회귀 | FAIL | DEF-01/02/04/05/08/09 · 예 |

CTQ-09의 TTFT p95는 작은 표본의 nearest-rank 값이다. C1의 14초 응답을 포함했다. 이번 Desktop warm Hybrid는 균일 합성 데이터 bulk fixture에서 10K 56.22ms, 100K 235.61ms였다. 각 8회이며 평균 결과는 8건이다. 100K의 cold Vector는 3,078ms였다. 10K Memory 검색/캐시 p95는 55.43/8.18ms였다. 이전 10K Hybrid는 실제 인덱서 적재를 사용했으므로 이번 bulk 결과와 속도 향상 수치로 비교하지 않는다. Reasoning effort는 비교 중 `off`로 고정했다. Provider가 내역을 반환하지 않은 Reasoning Token 수와 실제 Canvas First Content는 미측정이다.

| CTQ | 증거 참조 |
| --- | --- |
| 01, 08 | `r34-ctq-controlled-transport.json`, `r34-ctq-direct-byok.json`, `r34-ctq-full.xml` |
| 02, 04 | `r34-ctq-memory.json`, `r34-ctq-modes.json`, `tests/test_r34_conversation_archive.py`, `tests/test_r34_completion.py` |
| 03 | `r34-ctq-c0-grounding.json`, `r34-ctq-c1-grounding.json`, `r34-ctq-c4-grounding.json`, 기존 [검색·합성 보고서](ORCHESTRATION_COMPLETION.md) |
| 05, 06 | `r34-ctq-modes.json`, `r34-ctq-portable.json`, `tests/test_r34_conversation_archive.py`, `tests/test_wo_uat01_recovery.py` |
| 07 | `r34-ctq-portable.json`, `tests/test_r34_wp06_transaction.py`, `tests/test_r33_wp06_verification.py` |
| 09 | `r34-ctq-stream.json`, `r34-ctq-resources.json`, 이전 `r34-bp06-scale.json` |
| 10 | `r34-ctq-full.xml`, `r34-ctq-c1-full.xml`, `r34-completion-full-pytest.xml`, `r34-ctq-portable.json` |

## CTQ와 활성 실행 경로 추적

| 실제 경로 | 인증·범위 → 조립·정책·검증 → 실행·저장·전달 | 확인 범위 |
| --- | --- | --- |
| General Chat, Workspace Agent | `app/api/agent.py`, `app/api/conversations.py` → `app/runtime/runner.py`, `langgraph_r1.py`, `graph.py` → `app/tools/dispatcher.py`, Workspace Manager, SSE | CTQ 01/02/05/06/08/09/10 · 실모델 Chat, 계산, Scoped 읽기, Context Pressure |
| Document Analysis, Session Attachment | `app/api/document_analysis.py`, `app/api/conversations.py` → `app/runtime/tasks`, `app/adapters/document.py` → tenant/owner/service/conversation scope, AGTools, durable analysis job | CTQ 01/03/05/08/10 · 로컬 계약 및 Portable Workspace 검색. 실제 장기 분석·실패 회복 보류 |
| Workflow, Skills / Rules / Hooks, MCP·Unified Tools | `app/api/workflow.py`, `app/workflow/omni.py`, `app/workflow/safety.py` → shared services, approval 및 execution ledger → Dispatcher와 기존 SSE | CTQ 05/06/08/10 · 기존 R3.3 계약 회귀. 실사용 외부 MCP 전송 및 다단계 전체 미검증 |
| Conversation Sync, Persistent Memory | `app/api/agent.py` → SQLite `conversation_archive.py`, `semantic_memory.py` → Archive Assistant와 scoped snapshot | CTQ 02/04/06/08/10 · 실제 50/100/200/500턴 응답, 재전송·재시작 제어 실험 |
| Office, Vision, Safe Commit | `app/api/verification.py`, `app/workspace/tools.py` → AGTools 캡처 및 Judge → `app/verification/service.py`, `app/workspace/manager.py`, `store.py`, `storage.py` | CTQ 05/06/07/08/10 · Candidate/Canonical 변조 회귀, 실제 Vision 차단 |
| Canvas | `app/api/canvas.py` → `app/workspace/artifacts.py`, Workspace Manager → HD2AI Canvas 및 Artifact Draft | CTQ 05/07/08/09/10 · HD2AI 계약 78 통과. 실제 Content-first·저장·취소·복원 종단 미검증 |
| Gateway Inference, Direct BYOK | `app/gateway/client.py` → Gateway passthrough 또는 `ProviderAdapterClient` → 실제 NVIDIA | CTQ 01/03/05/09/10 · Gateway 경유, Adapter Proxy, AGCore 직접 BYOK 스트림 2/2. Gateway 스키마·Unicode·Overflow 계약. Pure Provider·실제 fallback은 별도 |

## DEF-01–09 처리 결과

| 결함 | 확인과 변경 | 회귀 근거 및 남은 위험 | 상태 |
| --- | --- | --- | --- |
| DEF-01 검증 반영 | `verification/service.py`가 GO의 파일 ID·리비전·실제 바이트 해시를 확정한다. `workspace/manager.py`, `store.py`, `storage.py`가 Canonical ID·경로·리비전·해시를 확인하고 불변 Blob과 SQLite 리비전 전이를 사용한다. | 원본 보존, 기존 실패와 동시 사용자 편집, Candidate 바이트·동일 바이트 리비전·Canonical 동일 바이트 리비전 변조 차단. 중단된 반영은 검토 상태로 노출되고 재실행되지 않는다. Mounted/Browser 자동 반영과 실제 Vision/장애 주입 미인증. | BLOCKED |
| DEF-02 Conversation-to-Run | `api/agent.py`, `conversation_archive.py`의 범위·대화·브랜치·메시지별 SQLite 예약과 실행 요청 해시. 완료 답변 Replay, 이미 연결된 실행 ID 반환, 결과 식별 전 재시작 시 명시적 409. | 동시 POST 한 번만 모델 호출, 동일 ID 다른 실행 요청 409, 재개 시 예약 유지. Sync가 없는 요청은 기존 Workflow ledger 등 각 경로 계약을 사용한다. 실제 Workspace Write/Workflow를 포함하는 다중 프로세스 장애와 HD2AI 재연결 UX 미검증. | NOT TESTED |
| DEF-03 Memory Entity | `semantic_memory.py`에서 링크된 활성 Fact의 Entity·Attribute와 원문 인용을 동시에 검사한다. 불명확한 연결은 Pending으로 둔다. | 다른 Entity ID로 변경하는 회귀에서 원래 Active Fact 보존. 별칭·번역 일반화는 실험 범위로 분리. | PASS |
| DEF-04 실패한 Memory | 현재 브랜치 lineage에서 실패·미결 Revision이 보이면 Semantic Memory를 모델 입력에 넣지 않고 Archive를 사용한다. | 만료, 재시작, 두 번째 429 이후에도 이전 확정 사실 주입 차단. 일부 미결 상태는 계속 차단되며 운영 복구 UX 미검증. | NOT TESTED |
| DEF-05 Worker 재개 | SQLite에 `Retry-After` 대기 시각, 상태와 오류를 남긴다. 일시 오류는 동일 작업 한 번만 재개하며 429 대기 상태에서는 같은 승인 범위에 새 호출을 하지 않는다. 실패와 DB 문제를 로그에 노출한다. | 제어된 시간·재시작·재시도 상한 테스트. 실제 HTTP 429는 이번 검증에서 미발생. 운영 Background 승인 보류. | NOT TESTED |
| DEF-06 필수 Context | `context_selection.py`가 보호 대상 과거 턴을 선택 단계에서 버리지 않는다. 기존 압축에서 현재 요청·활성 도구 결과를 보존하고 중요 근거 예산 초과를 명시적으로 거절한다. | Overflow/Retry, Context Pressure 및 Archive 회귀. 전체 긴 이력의 최신 결정 유지와 연속 압축의 광범위한 실제 모델 비교가 남아 있다. | NOT TESTED |
| DEF-07 부작용 대상 | `runtime/recovery.py`, `graph.py`에서 승인된 Workspace File ID로 대상 일치와 동일 Batch 쓰기를 점검한다. 결과가 불명확하면 동일 자원 또는 식별 불가 Workspace의 추가 쓰기를 차단한다. | 범위 제한과 기존 denial/retry 회귀. 재시작을 가로지르는 Rename, 비 Workspace 외부 Tool Alias와 Workflow의 공통 대상 추적은 열린 상태다. | NOT TESTED |
| DEF-08 근거 검증 | 인용 ID·원문 인용·리터럴 검사와 의미·요구사항 충족을 구분했다. C4 구조화 합성과 검증은 실험 상태로 둔다. 필수 Artifact 검증을 유지했다. | 독립 확인군의 조건 누락·잘못된 인용·미유보 실패가 남았다. 부정 반전·과잉 일반화·적용 리비전·잘못된 유보를 포함하는 전수 차단 증거가 없다. | FAIL |
| DEF-09 실행 진위 | `gateway/client.py`의 실모델 전용에서는 로컬 Mock을 차단한다. 실제 HTTP 에러는 모의 성공으로 바꾸지 않는다. 개발 Mock 응답에 모델 및 Provider를 표시한다. | 통제 401/429/Timeout에서 실모델 전용 모드가 오류를 전달했다. 실응답의 usage, finish reason, 모델 표기를 저장했다. 실제 Adapter Proxy의 NVIDIA 모델 ID를 확인했다. | PASS |

DEF의 PASS는 표에 기재한 검증 범위에 적용한다. 전체 CTQ 상태는 위 매트릭스에 따른다.

## 구성 비교와 통합 증거

동일 코드 `6f0ac8f`, NVIDIA `nvidia/nemotron-3.5-super-vl-120b-a12b`, temperature 0, effort `off`, 출력 상한 192, 일반/압력 Context 예산 12,000/1,600을 고정했다. Grounding은 별도 동일 출력 상한 384로 평가했다. 기존 합성 작업과 인용 확인군의 식별자·해시는 Manifest에 있다. 확인군은 이전 작업에서도 사용했으며 이번에 점수를 보고 알고리즘을 조정하지 않았다.

| 구성 | 성공 | Provider 입력 | 완료 중앙값 | 모델 호출 |
| --- | ---: | ---: | ---: | ---: |
| C0 안정 경로 | 4/5 | 45,003 | 570ms | 7 |
| C1 중복 제거 및 제한된 Tool Schema | 5/5 | 4,889 | 397ms | 8 |
| C2 C1 + Semantic Compacting·Adaptive Evidence | 5/5 | 4,830 | 410ms | 8 |
| C3 C2 + AGPolicy·복구 | 5/5 | 3,029 | 426ms | 6 |
| C4 실험 구성 | 5/5 | 3,027 | 423ms | 6 |

다섯 작업은 일반 채팅·논리·Context Pressure·계산·읽기 복구이다. 동일 권한과 정보로 비교했다. C3/C4의 토큰과 호출 절감은 이 작은 표본의 결과다. C4 합성, Memory 등 비활성 후보의 효과는 별도 해당 작업에서 관측했다. 기존 Pure LLM 제어는 직접 사용할 자격 증명 원문이 없었다. Gateway only와 Adapter Proxy는 공통 일반/논리 2건에서 각각 2/2였다. 외부 파일 읽기와 계산 도구 접근은 플랫폼이 제공하는 **Capability**이며 순수 LLM의 추론 능력과 별도로 평가했다.

C1 Grounding은 C0의 3/4 정답과 4/4 인용을 유지하고 유보를 2/4에서 3/4로 개선했다. 같은 8건의 Provider 입력은 59,920에서 9,264로 감소했다. C4는 2/4 정답, 3/4 인용, 3/4 유보였고 4,760 입력 토큰을 사용했다. C2/C3는 이 독립 근거 확인군 전체 평가가 없다. C0/C1 모두 성공한 통합 작업 4건의 입력은 32,668에서 1,668로 감소했다. C1의 근거 중복 제거가 Workspace 검색의 기존 JSON 소비 계약을 깨뜨려 선정에서 제외했다. 동일 테스트에서 Schema 제한 단독은 통과하고 중복 제거 단독은 실패했다. 실제 Archive 응답은 두 Memory 조건에서 12/12였다. Background 후보는 상태 4/12, 변경 연결 0/4에 12회·4,708t를 사용했다. 전경 토큰은 각각 8,348t였고, 교정한 Background의 최대 완료 지연은 13,872ms였다.

## 플랫폼 회귀와 PO 결정

- Gateway 계약 18건, Provider Adapter 8건, HD2AI 78건 통과. Gateway+Adapter 통제 전송 84건에서는 시스템·Role·순서와 Unicode 메시지 해시가 일치했다. 실제 AGCore Direct BYOK는 Unicode 출력과 계산 도구를 포함한 스트림 2/2를 통과했다. AGTools Office·렌더·Vision 설정 계약은 22건 통과, Vision Analyzer binding 1건 실패했다. 이 테스트는 격리 실행에서 통과했다. 같은 프로세스에서 Office 테스트가 설정 모듈을 reload한 뒤 Vision 모듈의 기존 설정 참조가 남아 있는 경로를 확인했다. 동결 의존성의 통합 테스트 격리 문제로 기록한다.
- 선정 C0 안전성 코드의 Windows 회귀는 1,185건 통과, 12건 실패, 179건 스킵이다. 직전 코드의 실패 13건 중 12건은 Windows symlink 생성 권한 `WinError 1314`가 계속 필요하다. 이전 대용량 문서 분석 실패 1건은 이번 전체 실행에서 통과했다. 재현성이 일정하지 않아 감시 대상으로 남긴다. 새 실패 ID는 0건이다. 제품 코드를 변경하지 않고 동시 Commit, 재시작, 취소·Timeout, Rename 대상 부작용 회귀 5건을 추가했다. C0와 C1의 집중 결함·회귀는 각각 63건을 통과했다. C1 전체 구성 회귀는 1,189건 통과, 13건 실패, 179건 스킵으로, JSON 계약 실패 ID 1개가 추가됐다.
- 179개 스킵은 역사적 live-stack SHA 부재 160, Windows에서 지원하지 않는 POSIX MCP/sandbox 13, read-confining sandbox 부재 2, 외부 AGTools URL 미설정 2, 종속 소스·import 경로 부재 2로 분류했다. 검증 누락 및 환경 차이를 유지하며 승인된 지원 환경 재실행이 필요하다.
- Portable 제어 검증 P1–P4 및 P6 통과. Mock 기반 P5 DOCX/PPTX는 `artifact_verification_required`와 `vision_grant_unavailable`을 반환했고 원본 XLSX는 유지됐다. 실제 모델과 Vision 계약 결과는 별도다.
- 다음 PO 조치는 승인된 실제 Vision Grant와 렌더러, 실제 두 번째 무료 Provider 경로 및 고정 독립 평가 자산 접근을 확보하는 것이다. 독립 Grounding, TTFT 비회귀, 실제 Office·Canvas, 지원 환경 장애 복구가 통과할 때 Desktop RC를 다시 판정한다.
- R&D로 분리한 항목은 Advanced Semantic Identity·판별, 범용 의미 검증, Context Utility 선택, 실험 AGPolicy 및 자율 재계획이다. C4 옵션에는 별도 근거 정확도, Semantic Memory에는 Entity·변경 기대 상태와 비용을 사용한다. 안정 경로의 CTQ 미달은 매트릭스에 계속 남긴다.
- Pi/Nano, Private Frozen Benchmark 및 Blind A/B, 운영 Route·Nginx·SSO, 운영 Background 정책과 최종 Release Acceptance는 운영 단계 항목이다. Main merge와 운영 배포 권한은 부여되지 않았다.

Research-Hub JSON과 원본 측정치는 Desktop `evidence/`에 보존한다. 결과 파일 SHA-256은 구조화 Export에서 확인할 수 있다.

## CTQ-05 Planner 추가 지표

| 지표 | 기존 LLM Planner | 통합 후보 | 판정 |
| --- | --- | --- | --- |
| Capability·의존성 계획 적합 | 59/60 | 36/60 | FAIL |
| 필수 의존성 | 16/16 | 15/16 | FAIL |
| Capability 정밀도 | 60/61 | 45/47 | 표본 기준 ≥90%. 전체 CTQ-05 판정에는 추가 증거 필요 |
| Goal 및 Critical Requirement Coverage / 실제 Plan Executability | 별도 60개 종단 실행 미측정 | 동일 | NOT TESTED |
| 시맨틱 Replanning | 기존 통제 회귀 4/4 | 실제 Planner 및 통제 Read 복구 0/1 | FAIL |
| Completion Accuracy | 소규모 통제 비교에서 불완전 결과 완료 처리 | P4가 불완전 fixture 1/1을 차단 | 전체 범위 NOT TESTED |
| Unnecessary Action Rate | 제안 단계의 초과 Capability 별도 측정 | 실제 불필요 호출율 미측정 | NOT TESTED |

C0 권고 및 출시 차단 상태를 유지한다. [동일 평가군과 측정 범위](PLANNER_BENCHMARK.md)
