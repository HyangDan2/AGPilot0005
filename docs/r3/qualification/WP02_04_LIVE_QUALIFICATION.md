# WO-INT-02 · WP-02~04 실프로세스 통합 및 시나리오 A~E 자격 검증

> **작업 범위**: `WO-INT-02 — Unified Engine Qualification & Release Readiness`의
> **WP-02(실제 통합 검증 환경)**, **WP-03(Knowledge & Document Engine)**, **WP-04(Workflow Runtime + 시나리오 A~E)**
> **기준 형상**: `AGPilot0005` `integration/r3-handoff-candidate` @ `3bc6070` · `AGPilot0006` @ `11cd1e6` · `AGPilot0010` @ `97e248b`
> **작성**: 2026-11-29 · 자격 검증 실행 로그: `docs/r3/qualification/pytest_wp02_04.txt`
> **결론 요약**: 3-프로세스 실기동·실 HTTP 통합 검증 **완료**, 시나리오 **A~E 전부 실제 산출물 생성·재열람 성공**,
> 발견 결함 5건 교정 완료(AGCore), **AGTools 소유 잔존 P1 1건**(한국어 파일명 다운로드 500)으로 **WP-03 판정 CONDITIONAL**.
> WP-02·WP-04는 **PASS**.

---

## 1. WP-02 — 실제 통합 검증 환경

### 1.1 구성 (Mock/Wire Double 없음)

| 프로세스 | 저장소 | 기동 | 역할 |
|---|---|---|---|
| **AI Gateway** | `AGPilot0010` (`97e248b`) | `uvicorn gateway:create_app --factory` (loopback TCP) | 라우트/정책/인증, `/internal/{route}/chat/completions`·`/embeddings` → provider |
| **AGTools** | `AGPilot0006` (`11cd1e6`) | `uvicorn app.main:app` | `dk/v1` 문서 엔진(PDF/DOCX/XLSX/PPTX/Vision), `r3-office/v1` 3종 |
| **AGCore** | `AGPilot0005` (`3bc6070`) | `uvicorn app.main:app` | LangGraph 워크플로 런타임, Workspace/Knowledge/Canvas, `RuntimeOfficeAdapter` |

각 프로세스는 **독립 상태**를 소유한다(모두 이 실행 전용 임시 디렉터리).

| 자원 | 값 |
|---|---|
| Workspace DB/Storage | `<run>/agcore/workspace.db`, `<run>/agcore/workspace-storage` |
| Checkpoint / Execution Ledger | `<run>/agcore/workflow_checkpoints.db`, `<run>/agcore/workflow_ledger.db` |
| Trajectory / 분석 | `<run>/agcore/trajectory.db`, `<run>/agcore/analysis` |
| Knowledge Storage (AGTools) | `<run>/agtools/knowledge` |
| Gateway 정책/토큰/키 | `<run>/gateway/policy.json`(schema 7), `callers.json`, `credential.json` |

### 1.2 자격증명 (서비스별 분리, 상호 대체 불가)

| Credential | 사용 주체 | 검증 |
|---|---|---|
| Gateway 라우트 토큰 (`GATEWAY_CALLERS`) | AGCore·AGTools → Gateway | 토큰 없음/타사 토큰 → **403** |
| `AGCORE_R3_OFFICE_AGCORE_TOKEN` (`credential_scope: r3-office`, machine) | AGCore→AGCore (`workspace.rag.search`/`file.write`) | AGTools 토큰으로 AGCore 호출 → **401** |
| `AGCORE_R3_OFFICE_AGTOOLS_TOKEN` (`DOCUMENT_SERVICE_TOKEN`) | AGCore→AGTools (office 3종) | AGCore 토큰으로 AGTools 호출 → **401** |
| Trusted proxy secret (`X-Trusted-Proxy-Secret`) | 시험 클라이언트(사용자) | 미제시 시 401 |

- Gateway는 provider 호출 시 **라우트 토큰이 아니라 provider 키**(`Bearer provider-key-*`)를 전달한다(시험으로 고정).
- 모델 capability(임베딩·Vision 모델)는 **Gateway 정책이 정하고** 서비스는 capability 파일로만 읽는다(모델명 하드코딩 없음).

### 1.3 유일한 대체: 모델 provider

외부 LLM/OpenAI 자격증명이 없는 환경이므로, 브리프가 허용한 범위에서 **Gateway의 provider 상류만** 로컬 OpenAI 호환 HTTP 서버(`FakeProvider`, `tests/qualification/live_stack.py`)로 연결했다.
Gateway 라우팅/정책/인증, Gateway→provider HTTP, AGCore→Gateway HTTP, AGCore↔AGTools HTTP, SQLite, 파일시스템, Office 엔진은 **100% 실제 실행**이다. 실모델 품질(추론·Vision 정확도)은 **미검증**으로 남는다(§7).

### 1.4 기동·헬스 증빙

- 3개 프로세스 PID 상이, 포트 상이, `/health`(Gateway)·`/api/v1/r3/office/capabilities`(AGTools)·`/api/v1/health`(AGCore) 200.
- AGCore `/api/v1/agent/workflows/tools` → `office_availability` 5종 모두 `available`, `service`가 `agcore`(2종)/`agtools`(3종)로 정확히 분기.
- 재현: `tests/qualification/live_stack.py` + `tests/qualification/plugin.py` (session fixture).

---

## 2. WP-03 — Knowledge & Document Engine

### 2.1 RAG (AGCORE `dk/v1` + Workspace 엔진 + Gateway 임베딩)

| 항목 | 결과 | 증빙 테스트 |
|---|---|---|
| Workspace 파일 등록·색인 | PASS (index_status READY, chunk·vector 생성) | `TestWp03Rag::test_workspace_files_are_indexed_with_chunks_and_vectors` |
| Keyword 검색 | PASS | `...test_keyword_search_matches_the_exact_term` |
| Vector 검색(실 임베딩) | PASS (`matched_by`에 vector) | `...test_vector_search_uses_the_embedding_provider` |
| Hybrid + RRF 랭킹 | PASS | `...test_hybrid_search_ranks_with_rrf` |
| Incremental 색인 | PASS | `...test_incremental_indexing_picks_up_a_new_document` |
| 수정 후 정합성(구 본문 소거) | PASS (revision 증가, 신규 텀만 검색) | `...test_editing_a_file_re_indexes_only_that_file` |
| 이름 변경(이동) 후 검색 | PASS | `...test_renaming_a_document_keeps_it_searchable` |
| 삭제 후 검색 제외 | PASS | `...test_deleting_a_document_removes_it_from_search` |
| 동일 파일명·다른 Revision 구분 | PASS (hit.revision 노출) | `...test_same_name_different_revision_is_distinguished` |
| Embedding 차원 변경 처리 | PASS (index_key `custom/fakeembed:64` → `:32`, 재색인 후 검색 정상) | `...test_embedding_dimension_change_is_absorbed_by_a_reindex` |
| Provider 장애 Fallback | PASS (`mode_effective=keyword`, `degraded=true`, `embedding=unavailable`) | `...test_embedding_provider_failure_degrades_to_keyword` |
| 대용량/다중 문서 + top_k | PASS (400절 문서 + 10문서, top_k 상한, locator 존재) | `...test_multi_document_large_corpus_respects_top_k` |
| Workspace PDF 색인·페이지 인용 | PASS (AGTools 파서 경유, locator.page) | `TestWp03PdfThroughWorkspace` |
| Workspace + Session Attachment 혼합 검색 | PASS (namespace 2종 동시) | `TestWp03Pdf::test_workspace_pdf_and_session_pdf_are_analysed_together` |
| Session Attachment 격리(다른 대화) | PASS (타 conversation 검색 0건) | `...test_session_attachment_is_not_visible_from_another_conversation` |

> **P3 관찰**: federated 응답은 vector 단독 요청에서도 `mode_effective="keyword"`로 보고한다(`service.search`가 `HYBRID`/`KEYWORD`만 산출). 실제 vector 실행은 hit `matched_by`/`vector_score`로 확인된다. §6 QP-08.

### 2.2 PDF

| 항목 | 결과 | 비고 |
|---|---|---|
| 다중 페이지 읽기 | PASS | 페이지별 노드 |
| 페이지 단위 인용 | PASS | `locator.page` = 요청 페이지 |
| 표(괘선)·이미지 포함 PDF | PASS | `stats.tables/images`, table/image 노드 |
| 스캔 PDF(텍스트 없음) | PASS | 텍스트 레이어 없음 확인, Vision 노드(`ocr-p*`)로 내용 제공 |
| 암호화 PDF | PASS(거부) | `422 encrypted_document` |
| 손상 PDF | PASS(거부) | `422 corrupt_content` |
| 대용량 부분 읽기(윈도) | PASS(부분) | `truncated=true`, `next_cursor="page:21"` |
| 커서 연속 읽기 | **FAIL (P2, AGTools)** | `read_pdf`가 `request.cursor`를 소비하지 않음 → strict xfail |

### 2.3 DOCX

| 항목 | 결과 |
|---|---|
| 신규 생성(`from-blocks`)·재열람 | PASS (python-docx로 독립 재열람) |
| 문단 수정(replace/insert/delete) | PASS |
| 이미지 삽입·재읽기 | PASS (`stats.images`, `inline_shapes`) |
| Header/Footer/Section·Style 보존 | PASS (편집·템플릿 생성 모두) |
| 템플릿 기반 생성 | PASS (템플릿 본문·header/footer 유지 + 신규 블록 추가) |
| 문서 비교(`office.docx.compare`) | PASS (added/removed/similarity, 타 테넌트 404) |
| **표 셀 수정** | **미지원**(`set_cell:unsupported_for_docx`로 정직하게 skipped 보고) |

### 2.4 XLSX

| 항목 | 결과 |
|---|---|
| 다중 Sheet·구조 보고 | PASS (merged_cells, tables, charts, named_ranges) |
| Cell/Range 읽기 | PASS (`source_range`, 행/열 윈도) |
| Formula vs Cached Value | PASS (formula 노드 `cached_available=false`) |
| Cell/Range 쓰기·Sheet 추가·Chart 추가 | PASS (openpyxl 독립 재열람) |
| 기존 서식 보존 | PASS (미수정 셀 number_format 유지) |
| 대용량 Workbook 부분 처리 | PASS (`truncated` + `next_cursor` 실제 연속 동작) |
| 수식 재계산 | **미지원**(명시) — Excel/LibreOffice에서 열어야 계산됨 |
| 쓰기 시 number_format 지정 | **미지원**(계약에 필드 없음) |

### 2.5 PPTX

| 항목 | 결과 |
|---|---|
| 신규 생성·재열람 | PASS |
| Slide 추가/삭제/순서 변경 | PASS (`add_slide`/`move_slide`/`delete_slide` 적용 후 순서 확인) |
| TextBox·Table·Image | PASS (table/image 포함 생성) |
| Speaker Notes | PASS (읽기 노출) |
| Layout·Theme·Master 보존 | PASS(템플릿 16:9 크기·마스터 유지) |
| 미지원 요소 | 차트 쓰기 등은 `skipped`로 보고(정상 수정으로 위장하지 않음) |

### 2.6 Vision

| 항목 | 결과 |
|---|---|
| 직접 이미지 분석 | PASS (`engine=gateway`, `model=custom/fakechat`, Gateway→provider `image_url` 전달 확인) |
| Workspace 이미지 | PASS |
| PDF 내 이미지(스캔 페이지) | PASS (페이지 렌더 → 분석) |
| Office 내 이미지 | PASS (DOCX 이미지 노드) |
| Capability 기반 모델 결정 | PASS (capability 파일의 모델만 사용, 하드코딩 없음) |
| Vision 미지원 시 처리 | PASS (capability 제거 + 재기동 → `available=false`, 텍스트 미생성) |
| OCR fallback | **미검증** (tesseract 미설치, `KNOWLEDGE_OCR_ENABLED=false`) |
| 실모델 정확도 | **미검증** (provider stand-in) |

---

## 3. WP-04 — Workflow Runtime

### 3.1 Planner

| 항목 | 결과 | 증빙 |
|---|---|---|
| 자연어 → Workflow 진입·다단계 DAG | PASS (5 capability → 5단계, `parallel_groups.analysis`) | `TestWp04Planner::test_natural_language_request_becomes_a_dag` |
| Direct Chat Fast-path | PASS (route `direct_chat`, provider 호출 0건) | `...test_direct_chat_takes_the_fast_path_without_model_or_tools` |
| LLM Planner 실호출 + 폴백 | PASS (Gateway 호출 발생, JSON 아님 → `deterministic_fallback` + `planner_error` 기록) | `...test_llm_planner_reaches_the_gateway_and_falls_back_honestly` |
| 불가능 Capability 거부 | PASS (403/422) | `...test_capability_outside_the_scope_is_refused` |
| 실행 Budget | PASS (`max_steps_exceeded`, 단계 실행 0) | `...test_budget_is_enforced_before_execution` |
| 조건 분기 | PASS (true→실행, false→skipped, 파일 미생성) | `...test_conditions_branch_on_earlier_outputs` |
| 병렬 실행 | PASS (동일 group 2단계 모두 완료, `parallel_groups` 기록) | `...test_parallel_group_steps_all_execute` |
| Output Binding | PASS (`$outputs.*`, `$template`, `$context.params`, `$scope.*`) | 시나리오 A~E 전반 |
| Replanning | PASS (없는 workbook → `upstream_rejected` 후 plan v2, 실패 단계·의존 단계 제거, 실패 기록 유지) | `TestScenarioE::test_a_failed_step_is_replanned_and_the_kept_result_is_reported` |

### 3.2 대표 시나리오 A~E (모두 실제 산출물 생성·재열람)

| 시나리오 | 실제 수행 | 산출물·재열람 증빙 |
|---|---|---|
| **A. 기술 문서 분석** | Workspace PDF 색인 → `workspace.rag.search`(R3) → 보고서 md `workspace.file.write`(R3) → **AGTools `from-blocks DOCX` 실제 생성** → Workspace 업로드 → 다운로드 | DOCX 바이트 SHA-256 동일, python-docx 재열람 제목·본문 확인, run artifact `reports/transformer-report.md` |
| **B. 데이터 분석 보고서** | XLSX 실 업로드 → `office.xlsx.analyze`(실 통계 q1 sum 40) → `office.pptx.generate`(슬라이드 bullets가 분석값 바인딩) → Workspace md 기록 | PPTX artifact `checksum` = 다운로드 바이트 SHA-256, python-pptx 재열람에 `40.0` 표시, Workspace 재다운로드 해시 동일, md `Q1 sum 40.0 / rows 2` |
| **C. 문서 비교** | 서로 다른 DOCX 2본 업로드 → `office.docx.compare`(added 2/removed 2) → 비교 보고서 | `reports/policy-diff.md` = `added=2 removed=2 similarity=…` (재열람) |
| **D. 다중 자료 분석** | Workspace PDF + Session Attachment PDF(대화 테넌트) + 이미지 Vision 근거 → 혼합 검색(2 namespace) → 통합 보고서 | `evidence_coverage.complete=true`, `partial=false`, 보고서에 Vision 텍스트 포함, tool_calls 결과에 두 namespace hit |
| **E. 부분 실패** | (1) 미확보 선언 자료 포함 → `partial=true`·`partial_reasons`·`missing_references`, 확보된 보고서 유지 / (2) 없는 workbook → 재계획 후 보존 결과 보고 / (3) `replan_on_failure=false` → 실제 원인 코드로 실패, 완료 단계 체크포인트 보존 | 각 테스트 참조 |

### 3.3 Human Approval

| 항목 | 결과 |
|---|---|
| 승인 전 실행 차단 | PASS (AGTools 문서 수 불변) |
| 대상·인자 표시 | PASS (`pending_approval.target="title:Approval Deck"`, `args_hash`) — **교정 후**(QP-04/05) |
| 승인 후 실행 | PASS (완료, 문서 1건 생성) |
| 머신 Credential 승인 차단 | PASS (`403 approval_requires_user_principal`) |
| 모델 발급 토큰 | PASS (403 `malformed_approval`/`model_generated_approval`) |
| 토큰 재사용 | PASS (재개 시 `already_completed`, 부작용 재실행 없음) |
| 인자/런 바인딩 | PASS (타 런 토큰 → 403 binding mismatch) |
| 만료 | PASS (ttl 1s → `expired_approval`) |
| 거절 | PASS (`202 approval_rejected`, run `failed`, 부작용 0) |
| 취소 | PASS (cancel → `cancelled`, resume 409 `workflow_run_cancelled`) |

### 3.4 Execution Recovery

| 항목 | 결과 |
|---|---|
| Cancel | PASS |
| Resume(완료 런) | PASS (`already_completed`, 파일 revision 불변) |
| Checkpoint 복원 / Worker 재시작 | PASS (AGCore 재기동 후 `awaiting_approval`·승인 ID·plan 복원 → 승인·resume 완료) |
| 중복 실행 방지 | PASS (run_id 재사용 409, 재개 replay 없음) |
| 결과 불확실 → `recovery_required` | PASS (write 단계 timeout → 202 `recovery_required`, resume 409) |
| Retry / Abandon | PASS (retry → running, 중복 retry 거부 409, 재시도 후 abandon) |
| 실행권 만료(lease) | **미검증**(다중 워커 환경 없음, 단일 프로세스) |
| 이벤트 재생(재기동 후) | PASS (410 `event_replay_expired` + snapshot 힌트) |

---

## 4. 이번 작업에서 교정한 결함 (AGCore, 커밋 포함)

| ID | 심각도 | 내용 | 교정 |
|---|---|---|---|
| QP-01 | **P1** | `AgtoolsProvider.search`가 `FederatedSearchRequest` 전체를 그대로 전송 → AGTools `_Strict` 계약이 `workspace_id/conversation_id/sources/file_ids`를 422로 거부 → **Session Attachment 검색이 항상 `invalid_request`** | 공통 필드만 전송(`SearchRequest.model_fields` 한정) |
| QP-02 | **P1** | AGCore→AGTools 호출에 `X-Owner-Id`가 없어 AGTools가 `default_user`로 판정 → 타 사용자 문서가 조용히 0건 | `_headers(tenant, owner)`로 verified owner 전달, service/세션 경로에 배선 |
| QP-03 | P2 | `store_artifacts`가 `artifact_id`만 인정 → **Office가 실제 생성한 PPTX/DOCX가 run artifacts·Trajectory에 누락** | `document_id`/`checksum`/`name`을 artifact로 수집 |
| QP-04 | P2 | `pending_approval` 응답이 `target`·`args_hash`를 누락(§17.6 계약 위반) | 응답에 포함 |
| QP-05 | P2 | Office 쓰기(슬라이드 생성) 승인 게이트의 대상이 `null` | `title`을 승인 대상 파라미터로 추가 |

## 5. 잔존 결함 (AGTools 소유 — 이번 작업에서 수정하지 않음)

| ID | 심각도 | 내용 | 영향 | 상태 |
|---|---|---|---|---|
| QP-06 | **P1** | `GET /api/v1/knowledge/documents/{id}/content`가 **비ASCII(한국어) 파일명**에서 500 (`Content-Disposition` latin-1 인코딩) | 한국어 이름 산출물(예: "분기 매출 보고서.pptx") 다운로드 불가 → 제품 사용성 직접 영향 | strict xfail로 고정, `docs` 기록 |
| QP-07 | P2 | `pdf_engine.read_pdf`가 `next_cursor`는 내지만 `request.cursor`를 소비하지 않음 | 500페이지급 PDF의 두 번째 윈도 읽기 불가(첫 윈도만) | strict xfail |
| QP-08 | P3 | Federated search 응답이 vector 단독 요청에도 `mode_effective="keyword"` | UI/감사 로그의 모드 표기 오해 소지(실행은 정상) | 기록 |
| QP-09 | P3 | DOCX 표 셀 수정(`set_cell`) 미지원 → `skipped` 보고 | "표 수정" 요구 일부 미충족(은폐 없이 보고) | 기록 |
| QP-10 | P3 | XLSX 쓰기에서 number_format 지정 불가, 수식 재계산 미지원(수정 시 캐시 소실 경고) | 서식 지정 쓰기·수식 결과 즉시 사용 불가 | 기록 |

## 6. 미검증 항목 (환경 제약)

- **실 외부 모델 provider**: Chat/Embedding/Vision 모두 로컬 stand-in 경유 → 실모델 품질·토큰 과금·provider 장애/페이오버는 WP-07 범위에서 실키 필요.
- **OCR(tesseract) fallback**: 미설치로 미실행(스캔 PDF는 Vision 경로로 처리됨).
- **bwrap 샌드박스, MCP 실 stdio/HTTP 서버**: WP-05 범위.
- **HD2AI 브라우저 E2E(390px/320px, 로그인·CSRF)**: WP-08 범위(Chromium 공유 라이브러리 부재).
- **다중 워커 lease 만료·동시 실행 경합**: 단일 워커 환경.
- **Raspberry Pi ARM64 / Windows**: 미실행(플랫폼 WP-09).

## 7. 실행 방법 및 결과

```bash
# 3-프로세스 실기동 자격 검증 (자체 기동/종료, 임시 스토어 사용)
/workspace/.venv-r2canvas/bin/python -m pytest \
  tests/test_wo_int_02_wp02_04_qualification.py \
  tests/test_wo_int_02_wp03_document_engines.py \
  tests/test_wo_int_02_wp04_workflows.py -q
# 81 passed, 2 xfailed  (83 collected)
```

```
# 전체 회귀 (AGCore, 2026-11-29)
$ /workspace/.venv-r2canvas/bin/python -m pytest tests -q
977 passed, 1 skipped, 2 xfailed in 121.85s
# skip: test_r21_contract_conformance.py (AGTools 소스 미존재 샌드박스 조건)
# xfail: QP-07(위 P2) / QP-06(위 P1) — 두 건 모두 명시적 strict xfail
```

> 검증 대상 형상의 `main` 병합·운영 배포·운영 Credential 변경은 수행하지 않았다.

## 8. 판정

| 게이트 | 판정 | 근거 |
|---|---|---|
| WP-02 실제 통합 환경 | **PASS** | 3-프로세스 실기동, 독립 스토어·자격증명, 실 HTTP 통합, provider만 허용된 대체 |
| WP-03 Knowledge & Document Engine | **CONDITIONAL** | RAG·Office·Vision 전 항목 실측 통과, 단 **QP-06(한국어 파일명 다운로드 500, P1)** 미해결 — AGTools 수정 필요 |
| WP-04 Workflow Runtime + A~E | **PASS** | Planner·시나리오 A~E·승인·복구 전 항목 실측, 산출물 재열람 무결성 확인 |
| 잔존 P1 | **1건 (QP-06)** | 출시 전 AGTools 교정 후 재검증 필요 (교정 시 본 문서의 strict xfail이 자동 실패하여 회귀 감지) |
