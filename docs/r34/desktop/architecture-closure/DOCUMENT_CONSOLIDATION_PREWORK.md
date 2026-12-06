# Document V2/V1 실행권 R1 통합 사전 검토 (GATE-01 / GATE-02)

- **Work Order**: `WO-R34-ANTIGRAVITY-EXECUTION-CLOSURE Rev.1.0` (Step 6 후속 — Document V2/V1 통합 및 잔여 범위 정리)
- **기준 코드 SHA**: `084bd4ff748b90df6005e94725192aada5c69c95` (문서 HEAD `bf973cfe5d72f24289586d7566d502880ee67b13`)
- **Research-Hub 기준 SHA**: `6c6bbefc7ee3f78523914d4a2ca219c83e524e0b`
- **현재 구조**: 컴파일된 LangGraph 1개, 상위 실행 소유자 **3개** (`RT-01 LangGraph`, `RT-03 Document V1`, `RT-04 Document V2`)
- **이관 목표 (제안 · PENDING)**: Document V2 (`RT-04`) 및 Document V1 (`RT-03`)의 독립 실행 루프를 기존 단일 R1 LangGraph (`RT-01`)로 흡수하여 상위 실행 소유자 **3 → 1 (Sole LangGraph)** 달성
- **출시 상태**: Desktop RC **BLOCKED** · Production **HOLD** · Planner/프롬프트 **동결**

## 1. 현재 vs 제안 소유권 UML

```mermaid
flowchart LR
  subgraph Current["현재 · 084bd4f · 실행 소유자 3개"]
    R1C["RT-01 · LangGraph (Chat + Workflow)"]
    D1C["RT-03 · DocumentAnalysisManager._run (독립 while 루프)"]
    D2C["RT-04 · TaskOrchestrator._run / _answer 재귀 재계획"]
  end
  subgraph Proposed["이관 목표 · PENDING · Sole LangGraph (1 owner)"]
    R1P["RT-01 · 단일 컴파일 LangGraph"]
    R1P -. "entry=doc_v2" .-> V2N["doc_v2_plan → doc_v2_reply / doc_v2_gather ↔ doc_v2_answer"]
    R1P -. "entry=doc_v1" .-> V1N["doc_v1_list → doc_v1_batch (루프) → doc_v1_reduce"]
    V2N -. "저장·도메인 포트" .-> V2P["RT-04 · TaskOrchestrator (Repository/Schema/API 포트)"]
    V1N -. "저장·호환 포트" .-> V1P["RT-03 · DocumentAnalysisManager (AnalysisStore V1 호환 포트)"]
  end
```

## 2. 동결된 현재 호출 경로 대조

| 대상 | 현재 독립 실행 경로 (`084bd4f`) | 이관 후 소유권 (제안) | 보존 계약 / 포트 |
| --- | --- | --- | --- |
| Document V2 (`RT-04`) | `app/runtime/tasks/orchestrator.py:_start` → `_run` (plan/reply/metadata/manifest/select/read/answer + `_answer` 재귀 재계획) | `RT-01` (`langgraph_r1.py`: `run_doc_v2_graph`, `doc_v2_plan`, `doc_v2_reply`, `doc_v2_gather`, `doc_v2_answer`) | `Task`, `TaskRepository`, `BudgetLedger`, `AccessContext`, `public()`, `create/get/resume/cancel`, `partial`/`failed` 오류 계약 |
| Document V1 (`RT-03`) | `app/runtime/document_analysis.py:_start` → `_run` (독립 `while` 배치 루프 + `_reduce`) | `RT-01` (`langgraph_r1.py`: `run_doc_v1_graph`, `doc_v1_list`, `doc_v1_batch`, `doc_v1_reduce`) | `AnalysisStore` JSON 스키마, `legacy_citations`, `create/get/resume/cancel`, `paused/worker_restarted`, `partial`/`failed`/`cancelled` 계약 |
| Preview (`RT-05`) | `app/workspace/api.py:/agent/turn` (`ENVIRONMENT=production` 403 차단) | 개발 전용 격리 (`ISOLATE`) 유지 · 운영 노출 0건 | 기존 Amendment 02 게이트 테스트 호환 |
| Verification (`RT-06`) | `app/runtime/verification` → `RT-01` correction child-run | `RT-01` 하위 검증 경계 유지 (독립 상위 실행 소유자 아님) | 기존 WP-06 검증 테스트 호환 |

## 3. 안전·호환성 불변조건

1. **V1 저장 데이터 호환**: 기존 `ana_<hex>.json` 스키마(`entries`, `snapshots`, `processed_parts`, `processed_chunk_ids`, `notes`, `model_calls`, `answer`, `error_code`)를 100% 보존하고, 중단·재개(`resume`) 및 취소(`cancel`) 동작을 유지한다.
2. **V2 내구 실행 호환**: `Task` 모델, `AccessContext` 소유자/서비스 격리, `BudgetLedger`, `verified_groups`, `replan` 상한, `answer_requirements_unsatisfied`·`document_snapshot_changed`·`task_deadline_exceeded` 오류 코드를 그대로 유지한다.
3. **단일 컴파일 그래프 유지**: `get_graph_compile_count()`는 여전히 **1개** 컴파일된 `StateGraph(R1GraphState)`를 유지한다.
4. **동결 항목**: Workflow Planner/프롬프트 변경 없음, 새로운 오케스트레이터·예산 엔진 추가 없음.
