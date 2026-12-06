# HDAI Architecture Control — 변경 전 검토

**HOLD · Desktop RC BLOCKED · 구현 전 변경 영향도**

| 기준선 | 값 | 근거 |
| --- | --- | --- |
| Runtime 실행 소유권 · 현재 / 목표 | **4 / 1** | 그래프 컴파일은 1개. 실행 소유자는 Agent, Workflow, Document V1, Document V2 |
| Planning | **100% · 60/60** | 이전 동결 계획 평가 |
| Goal Success | **41.7% · 5/12** | 실제 NVIDIA 계획, 통제된 Workflow 실행 |
| 사용자 전달 | **1/12** | 사용자 전달 대리지표. Desktop UI 미검증 |
| 허위 완료 | **2/12** | 통제 실행에서 zero-hit 검색을 완료 처리 |

## 현재 · 변경 대상 · 목표

```mermaid
flowchart LR
    FE[HD2AI] --> CORE[AGCore]
    CORE --> A[RT-01 · 기존 R1 LangGraph]
    CORE --> W[RT-02 · Workflow 상태와 완료]
    CORE --> V1[RT-03 · Document V1 Job]
    CORE --> V2[RT-04 · Document V2 Task]
    CORE --> G[AGTools · Gateway / Adapter]
    CORE -. 비식별 오프라인 증거 .-> H[Research-Hub]
    W -. 승인·DAG·Resume 이관 .-> T[목표 · Sole LangGraph]
    V1 -. 기존 Job 호환 .-> T
    V2 -. 진행·근거·완료 이관 .-> T
    A -. 기존 그래프 확장 .-> T
    T -. 공통 State · 모델 Budget · 완료 .-> C[Workflow Plan · Document · Verification]
    T -. 제안 및 Outcome .-> P[AGPolicy · Future RL Interface]
```

실선은 기준 코드에서 확인한 실행 또는 데이터 연결이다. 점선에는 오프라인 흐름, 별도 환경 또는 제안 상태를 라벨로 표시한다. 이 문서의 목표 연결은 모두 PENDING이다.

## 실행 소유권 매트릭스

| ID | 현재 소유권과 코드 경계 | 목표 처분 | 이관 증거 |
| --- | --- | --- | --- |
| RT-01 | `app/runtime/langgraph_r1.py`, Agent 상태, 제안·검증·실행 그래프, Chat/Workspace 전달 | RETAIN. 목표의 유일한 상위 실행 권한 | 일반 Chat의 추가 호출 0회, 승인·취소·종료·SSE 비회귀 |
| RT-02 | `app/workflow/runtime.py`, `_RunContext._run_dag`, 단일 그래프의 stage에서 별도 큐·승인·Ledger·완료 소유 | ABSORB. DAG/Binding/Checkpoint 저장 계약을 전문 데이터로 유지 | 병렬·조건 실행, 승인 재개, 쓰기 중복 0, API/SSE 호환 |
| RT-03 | `app/runtime/document_analysis.py`, schema v1 Job, 조회·중단·재개·최종 응답 | MIGRATE / REMOVE. 데이터 조회 및 이관 어댑터 | 기존 완료·중단 Job, 재개 가능 상태, 기존 API 조건 검증 |
| RT-04 | `app/runtime/tasks/orchestrator.py`, schema v2 Task, planner/composer, 모델·근거 수집·재개·완료 | ABSORB. 근거·문서 데이터·체크포인트 유지 | 장시간 작업, 부분 결과, 근거와 인용, 중단·재개·전달 |
| RT-05 | `app/workspace/agent.py`, Workspace Preview 자체 의도·실행·Mock Writer. `app/workspace/api.py`의 production 차단 확인 | REMOVE / ISOLATE. Desktop/QA/UI 의존성 확인 후 정리 | 실제 제품 경로 비회귀 및 테스트 전용 경계 검증 |
| RT-06 | `app/verification/service.py`, 검증 상태와 Safe Commit. NO_GO에서 child Agent Run 시작과 polling | CONTROL ABSORPTION. 검사·해시·커밋은 서비스 담당 | 실패→보정→재검증, 취소, 원본·Revision·Hash 보존 |

Canvas Edit는 Artifact 전용 모델 및 Revision 경계다. Memory Worker와 Skill Learning은 비동기 추출 및 학습 경로다. Grounded Synthesis는 근거 기반 응답 교정 단계다. Demo Chat은 데모 경로다. 이 목록은 제품 상위 소유자 수와 별개로 모델 계약, 권한, 상태 및 종료 전이를 확인할 감사 범위다.

## Track B 설계 결정

- 현재 Research-Hub는 React/Vite, Zod와 공통 `schemas/integrity.js`, 번들형 ECharts를 사용한다. 기본 UML은 **Mermaid 텍스트와 빌드된 SVG**를 제안한다. SPA에는 Mermaid 런타임을 추가하지 않고, 기존 Shell·Drawer와 ECharts를 재사용한다.
- 기존 `R-001-HDAI` 연구 항목에 선택적 Architecture 경로를 연결한다. 스냅샷, 변경 기록, 안정적 Component ID, 관계 및 Diagram 파일을 한 논리 데이터셋으로 묶는다. 파일 분할은 실제 유지보수와 검증 경계에 맞춘다.
- 공개 데이터는 검토된 집계만 사용한다. 실제 NVIDIA 추론, 통제 도구, Desktop 전달 대리지표를 구분한다. 기존 Benchmark 데이터셋을 교체하지 않는다.
- GATE-01~07의 리뷰 순서는 **변경 전 그림 → 영향 표시 → 구현 → 실제 Diff → CTQ·Benchmark → Research-Hub → PO 리뷰**다. Pre-work와 Target에는 개발·실험·운영 식별자를 분리하고 미검증 실측은 N/A로 남긴다.

## 기준 형상

| 구성 | 확인한 개발 기준 | 비고 |
| --- | --- | --- |
| AGCore | `60ee462` 코드, `d2c3265` 문서/브랜치 | `recovery/r34-desktop`, Draft PR #13 |
| AGTools | `a47761c` | 로컬 복구 기준 |
| AI Gateway | `c244249` | 원격 Recovery HEAD 일치 |
| HD2AI | 로컬 `e5f8c92`, 원격 Recovery `6613ac9` | 로컬 토스트 커밋은 원격 복구 기준에 포함되지 않음 |
| Provider Adapter | `4f8d55e` | 복구 기준 |
| Research-Hub | `4da261a` | 원격 main 기준, 로컬 작업용 recovery 브랜치 생성 |

운영 배치 상태는 UNVERIFIED다. 실험 기준은 이전 `ARCHITECTURE_QUALIFICATION.json`과 동일하게 유지한다.
