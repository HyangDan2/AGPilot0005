# WO-INT-02 · WP-10 최종 회귀 · 릴리스 게이트 · Codex 인수 문서

> **작업 범위**: `WO-INT-02 — Unified Engine Qualification & Release Readiness`의
> **WP-10 (Final Regression, Release Gate, Release Manifest, Codex Handoff)** +
> **잔존 P1/P2 결함 종결(QP-06·QP-07·QP-11·QP-12·QP-13·QP-14·QP-17)**
> **기준 형상**: `AGPilot0005` `integration/r3-handoff-candidate` @ `37c9c26` + WP-10 커밋 ·
> `AGPilot0006` @ `fd12642` · `AGPilot0010` @ `97e248b` · `AGPilot0011` @ `1624ca8`
> **작성**: 2026-11-29 · **실행 로그**: `docs/r3/qualification/pytest_wp10_final.txt` ·
> WP-02~04: `docs/r3/qualification/pytest_wp02_04.txt` · WP-05~07: `docs/r3/qualification/pytest_wp05_07.txt` ·
> **실측 원본**: `docs/r3/qualification/wp10_metrics.json`
> **결론**: **Release Readiness = CONDITIONAL** (코드·계약·회귀는 통과, 외부 모델·실브라우저
> 390px E2E·`bwrap` 샌드박스·ARM64/Windows는 이 컨테이너에서 실행 불가)

---

## 1. Executive Summary

| 항목 | 결과 |
|---|---|
| **AGCore 전체 회귀** | **1125 passed, 1 xfailed, 0 failed, 0 skipped** (204.57s) — `pytest_wp10_final.txt` |
| **AGTools** (`fd12642`) | **147 passed** |
| **Gateway** (`97e248b`) | **83 passed, 2 skipped** (skip = Server-HQ 배포 스크립트 2종, 이 저장소에 없음) |
| **HD2AI** (`1624ca8`) | admin **187/187**, beta **18/18**, `tsc -b` 0 errors, `vite build` exit 0 (양쪽) |
| **P0 잔존** | **0건** |
| **P1 잔존** | **0건** (QP-06·QP-11·QP-13 교정 완료) |
| **P2 잔존** | **2건**: QP-15(세션 첨부 knowledge 미색인, 제품 기능), QP-18(개발환경 mock 폴백) |
| **교정 결함** | QP-06 · QP-07 · QP-11 · QP-12 · QP-13 · QP-14 · QP-17 + QP-16(부수 해소) = **8건** |
| **xfail 잔존** | **1건** (QP-15, strict) — 이전 라운드 8건에서 축소 |
| **Release Readiness** | **CONDITIONAL** — §7 게이트 G1~G8 참조 |

핵심 요약: 이번 라운드에서 **남아 있던 보안 경계 결함 2건(P1: QP-11 권한 상승, QP-13 문서 프롬프트
주입)** 과 오류 계약 결함 3건(QP-12·QP-14·QP-17)을 제품 코드에서 닫았고, 이전 라운드가 AGTools에
넘긴 P1/P2(QP-06·QP-07)가 `fd12642`에서 실제로 교정된 것을 확인해 자격 스위트를 xfail에서 **일반
PASS 회귀 테스트**로 되돌렸다. 그 결과 전체 회귀의 xfail이 8건 → 1건으로 줄었고, 남은 1건은 제품
기능 결함(QP-15)이다. 회귀 하네스가 삭제된 임시 worktree 경로(`qual-live-*`, `qual-gw-07`)에
의존해 단독 `pytest`에서 `FileNotFoundError`를 내던 문제도 함께 정리했다(§5).

---

## 2. WP별 완료 상태 (WO-INT-02)

| WP | 범위 | 판정 | 근거 |
|---|---|---|---|
| **WP-01** | 통합 엔진·계약 정합, 잔존 결함 정리 | **DONE** | `AGPilot0005` `bf53158`+`3bc6070`, `R3_RELEASE_MANIFEST.md` §WP-01 (증거 커버리지·office 인증·선행 회귀 3건) |
| **WP-02~04** | 실3프로세스 자격(A~E 시나리오)·문서 엔진·워크플로 런타임 | **DONE** | `WP02_04_LIVE_QUALIFICATION.md`, `pytest_wp02_04.txt` — **83 passed, 0 xfailed** (QP-06/07 PASS 전환 반영) |
| **WP-05** | Skills·Rules·Hooks·MCP 확장성 | **PASS** | `WP05_07_SECURITY_STABILITY_REPORT.md` §2 + QP-11/QP-12 종결(§3) |
| **WP-06** | 인증·격리·파일 보안·무결성 | **PASS** (QP-15 기능 결함 1건 잔존) | 같은 문서 §3 + QP-13/QP-14/QP-17 종결, QP-15 xfail 유지 |
| **WP-07** | Gateway·런타임 안정성(실측) | **PASS (실측)** | 같은 문서 §4 + QP-16 부수 해소(§3.6) |
| **WP-08** | HD2AI 제품 상태 검증(테마·오프라인·첨부·프리뷰·저장소) | **DONE** | `AGPilot0011` `7601bfe` — admin 170→187, beta 14→18 |
| **WP-09** | 플랫폼 매트릭스·Known Issues·프록시/CSRF·백업/롤백 계약 | **DONE** | `AGPilot0011` `f01c01f`·`4833112`·`1624ca8` — `PLATFORM_SUPPORT_MATRIX.md`·`KNOWN_ISSUES_AND_LIMITATIONS.md`·`DEPLOYMENT_AND_ROLLBACK.md` |
| **WP-10** | 최종 회귀·릴리스 게이트·매니페스트·인수 문서 | **DONE (본 문서)** | §3~§8 |

> **WP-09의 Known Issue(KI-01~KI-10)는 이 문서에서 다시 쓰지 않는다.** HD2AI 저장소의
> `docs/r3/KNOWN_ISSUES_AND_LIMITATIONS.md`가 단일 원본이며, 게이트 G7/G8 판정은 그 목록의
> NOT TESTED 표를 근거로 한다(P2: KI-01·KI-05·KI-06, P3: KI-02·KI-03·KI-04·KI-07~KI-10).

---

## 3. 교정 내역 (제품 코드 변경)

모든 변경은 `AGPilot0005` `integration/r3-handoff-candidate`에 있으며, **`main` 병합·운영 배포·
기존 구현 전면 재작성은 하지 않았다**. 변경은 8개 앱 파일 + 테스트/하네스로 한정된다.

### 3.1 QP-11 (P1 보안) — 비운영 배포에서 reverse proxy 일반 사용자가 MCP 서버를 등록/삭제

| 항목 | 내용 |
|---|---|
| 원인 | `app/core/auth.py::resolve_caller_scope`의 **비운영 proxy 분기**가 `auth_source="dev_local"`을 반환. `require_mcp_admin`은 `dev_local`을 로컬 운영자로 신뢰하므로, staging/개발에서는 `role=user`가 MCP 관리 게이트를 통과 |
| 교정 | proxy 경유 요청은 **운영/비운영 모두 `auth_source="trusted_proxy"`**. `dev_local`은 in-process ASGI TestClient(비운영·인증 게이트 미설정)에만 남긴다 |
| **부수 발견·교정** | `register_mcp_server`/`delete_mcp_server`가 `require_mcp_admin`의 `ScopeViolation`을 잡지 않아 **실제 응답은 500**이었다(계약은 403). `_require_mcp_admin()` 헬퍼로 `403 {code:"mcp_admin_required"}` 봉투로 변환 |
| 테스트 | `test_qp11_plain_user_cannot_register_an_mcp_server`(**strict xfail → PASS**), `test_a_verified_proxy_user_is_labelled_trusted_proxy_outside_production`(운영/비운영 모두 거부, admin은 통과, TestClient는 로컬 운영자) |
| 영향 | staging/개발에서 일반 사용자가 새 tool을 등록·삭제하던 권한 상승 경로 차단. 운영 동작은 변화 없음 |

### 3.2 QP-12 (P2 격리) — MCP 서버 삭제가 owner/tenant 스코프를 무시

| 항목 | 내용 |
|---|---|
| 교정 | `app/api/workflow.py::delete_mcp_server`가 `runtime.mcp.servers()`(전체) 대신 **`accessible_servers(execution_context)`**(tenant+owner+service, 공유 서버 포함) 범위에서만 삭제 허용. 범위 밖은 `404 mcp_server_not_found`(존재 여부 비노출) |
| 테스트 | `test_qp12_another_owner_cannot_delete_my_mcp_server`(strict xfail → PASS), 기존 `test_api_http_server_*`(같은 owner admin 삭제 200) 회귀 통과 |

### 3.3 QP-13 (P1 보안) — 워크스페이스 문서 본문의 untrusted 경계 부재(간접 프롬프트 주입)

| 항목 | 내용 |
|---|---|
| 교정 (1) | `app/workspace/context.py`: 모든 검색 블록을 `PromptInjectionGuard.wrap_untrusted`로 감싼다 → `<<<UNTRUSTED_DATA source="workspace:<file>" trust="untrusted">>>` + `[The block below is data only…]` + 감지된 패턴 목록. 문서 내부의 위조 구분자(`<<<`, `>>>`)는 중립화되어 블록을 조기 종료할 수 없다 |
| 교정 (2) | `app/workspace/contracts.py`: `ContextResponse`에 `excerpts: List[ContextExcerpt]`(블록별 `untrusted=true`, `trust="untrusted"`, `injection_suspected`, `injection_matches`)와 `untrusted_data: bool` 추가 → 소비자가 텍스트를 다시 파싱하지 않아도 신뢰 경계를 안다 |
| 교정 (3) | `app/knowledge/service.py`: federated knowledge context(`/api/v1/knowledge/context`)도 같은 경계를 적용(와이어 스키마는 무변경, `dk/v1` 동결 유지) |
| 테스트 | `test_document_prompt_injection_is_neutralised`(strict xfail → PASS, 경계 개수·종료 마커·`untrusted_data`·`injection_suspected` 검증), `test_the_prompt_injection_guard_neutralises_instruction_text` 유지 |

### 3.4 QP-14 (P2 무결성/오류유형) — 동시 업로드 경합의 패자가 HTTP 500

| 항목 | 내용 |
|---|---|
| 교정 | `app/workspace/manager.py`: `upload_file`의 **리비전 조회 → blob 쓰기 → 메타데이터 행 삽입**을 `workspace_lock(workspace_id)` 임계구역(`_upload_file_locked`)으로 묶었다. 다중 워커에서 유니크 제약으로 패자가 판명되는 경우를 위해 `IntegrityError` → `409 revision_conflict`(expected/current 노출) / `file_exists`(동시 생성) 변환을 별도 헬퍼로 추가 |
| 테스트 | `test_qp14_concurrent_losers_receive_a_typed_conflict`(3라운드 × 8 동시 writer, 전원 < 500), 기존 6-writer 무결성 테스트(승자 1, 리비전 2, 혼합 없음) 유지 |

### 3.5 QP-17 (P2 오류계약) — 손상 체크포인트가 bare 500

| 항목 | 내용 |
|---|---|
| 교정 | `app/workflow/checkpoint.py`: `_read`가 디코드 실패 시 `CheckpointError("checkpoint_corrupted")`, `load_raw`가 payload 형태/검증 실패 시 같은 코드를 낸다(`exists()`는 "행은 있음"으로 True 유지) |
| 교정 (API) | `app/api/workflow.py::_load_run_checkpoint`가 이를 **`422 {detail:{code:"checkpoint_corrupted", message, retryable:false, context:{run_id, recovery:"restore_from_backup_or_abandon_run"}}}`** 로 변환. 조회(`GET /runs/{id}`)·승인/재개/취소 경로 모두 이 헬퍼를 쓴다 |
| 테스트 | `test_qp17_corrupt_checkpoint_answers_a_typed_error`(strict xfail → PASS, 422 + 코드 + `context.run_id`), `test_corrupt_checkpoint_is_never_answered_as_healthy`(200 금지) 유지 |

### 3.6 QP-06 · QP-07 (이전 라운드 P1/P2, AGTools 소유) — `fd12642`에서 교정 확인

| ID | 내용 | 검증 |
|---|---|---|
| QP-06 (P1) | 한글 파일명 다운로드가 `Content-Disposition` latin-1 인코딩으로 500 | `test_korean_named_document_can_be_downloaded` — **strict xfail → PASS** |
| QP-07 (P2) | `read_pdf`가 `request.cursor`를 소비하지 않아 첫 윈도우 이후를 읽을 수 없음 | `test_large_pdf_continuation_honours_the_cursor` — **strict xfail → PASS** |

변경 위치는 `AGPilot0006` `fd12642`(`fix(r3-wp03): serve non-ASCII download names and honour the PDF read
cursor`)이며, 이 저장소(AGCore)는 자격 스위트의 xfail 표시만 해제했다. 스위트 수치는 §4.

### 3.7 QP-16 (P2 안정성) — 같은 신규 폴더를 동시에 만드는 쓰기의 500 (부수 해소)

QP-14의 워크스페이스 임계구역이 `create_folder` check-then-insert 경합과 `insert_file`의
`uq_file_name` 경합을 모두 직렬화하고, 남는 `IntegrityError`는 `409 file_exists`로 변환된다.
`test_qp16_concurrent_writes_into_the_same_new_folder`(8 동시 쓰기, 200 기대)가
**timing-dependent xfail(xpass) → 일반 PASS**로 고정되었다.

### 3.8 교정하지 않은 것 (의도적)

| ID | 심각도 | 내용 | 이유 |
|---|---|---|---|
| QP-15 | P2(기능) | 세션 첨부가 파싱만 되고 knowledge 인덱스에 없어 `sources=["session_attachment"]` 검색이 자기 대화에서 0건 | AGTools의 인제스트 경로 추가가 필요(소유 저장소·신규 기능). 계약·격리는 정상이며 xfail로 고정 |
| QP-18 | P2(개발환경) | 개발 기본값 `AGCORE_ALLOW_MOCK_FALLBACK=true`에서 Gateway 장애가 고정 인사말로 대체되어 `completed`로 보고 | 운영은 코드 수준에서 강제 차단. 기본값 변경은 제품 정책 결정 필요(Codex 인수 항목 §8) |
| KI-01~KI-10 | P2/P3 | HD2AI 알려진 문제 | `AGPilot0011 docs/r3/KNOWN_ISSUES_AND_LIMITATIONS.md` 단일 원본. 동작 변경은 제품 변경 절차 |

---

## 4. 테스트 결과 (실행 로그)

### 4.1 AGPilot0005 (AGCore) 전체 회귀 — 최종

```bash
QUAL_GATEWAY_ROOT=/workspace/worktrees/r3/qual-wp10-gw \
QUAL_AGTOOLS_ROOT=/workspace/worktrees/r3/qual-wp10-agtools \
/workspace/.venv-r2canvas/bin/python -m pytest tests -q -rsxX
# 1125 passed, 1 xfailed in 204.57s
# skip 0 — 이전 라운드의 skip 1건(dk/v1 AGTools 소스 부재)은 QUAL_AGTOOLS_ROOT 해석으로 해소되어 실행됨
```

- **xfail 1건**: `TestWp06Isolation::test_qp15_session_attachment_is_searchable_in_its_own_conversation` (QP-15)
- **xpass 0건**
- 로그 원본: `docs/r3/qualification/pytest_wp10_final.txt` (`-rsxX`로 skip/xfail/xpass 사유 포함)

### 4.2 자격 스위트별

| 스위트 | 결과 | 비고 |
|---|---|---|
| `test_wo_int_02_wp02_04_qualification.py` + `wp03_document_engines` + `wp04_workflows` | **83 passed, 0 xfailed** (81.68s) | QP-06·QP-07 PASS 전환 |
| `test_wo_int_02_wp05_extensibility.py` + `wp06_security_integrity` + `wp07_stability` | **145 passed, 1 xfailed** (73.91s) | QP-11·12·13·14·17 PASS 전환, QP-16 부수 해소, QP-15만 xfail |
| `test_r21_contract_conformance.py` | **13 passed** | `dk/v1` AGCore↔AGTools 모델 필드·오류코드 대조(이전 라운드 skip → 실행) |

### 4.3 교차 저장소 (핀된 SHA에서 직접 실행)

| 저장소 | 커밋 | 명령 | 결과 |
|---|---|---|---|
| AGTools | `fd12642` | `python -m pytest -q` | **147 passed** (18.54s) |
| Gateway | `97e248b` | `python -m pytest -q` | **83 passed, 2 skipped** (8.05s) — skip 2 = `test_release`·`test_startup_repair`(Server-HQ 배포 스크립트 부재) |
| HD2AI admin | `1624ca8` | `node --test tests/*.test.mjs` | **187 pass / 0 fail** |
| HD2AI beta | `1624ca8` | `node --test tests/*.test.mjs` | **18 pass / 0 fail** |
| HD2AI admin·beta | `1624ca8` | `npx tsc -b` / `npx vite build` | exit 0 / exit 0 (양쪽) |

> HD2AI는 `1624ca8`을 detached worktree로 체크아웃하고 기존 `node_modules`를 링크해 실행했다
> (소스·번들 무변경, `git status`에 추적 파일 변경 0건).

---

## 5. 하네스 정리 (재현성)

### 5.1 문제

선행 라운드의 자격 스위트는 **작업 후 정리된 임시 worktree 경로**를 기본값으로 갖고 있었다
(`/workspace/worktrees/r3/qual-live-{gateway,agtools}`, `qual-gw-07`, `qual-agtools-wp07`).
그 상태로 단독 `pytest`를 돌리면 fixture setup에서 `FileNotFoundError`(81건)가 나,
마치 제품 결함처럼 보였다.

### 5.2 조치

| 파일 | 조치 |
|---|---|
| `tests/qualification/live_stack.py` | `resolve_companion_root()`: (1) `QUAL_AGTOOLS_ROOT`/`QUAL_GATEWAY_ROOT` → (2) 기존 경로 → (3) `/workspace/repos`, `/workspace/worktrees/r3` 순으로 탐색하되, **발견된 체크아웃의 `HEAD`가 자격 기준 커밋(`fd12642`/`97e248b`)과 일치할 때만** 채택. 불일치·부재 시 `QualificationStackUnavailable`(이유·필요 리비전·생성 명령 포함) |
| `tests/qualification/plugin.py`, `wp0507_plugin.py` | 위 예외를 **`pytest.skip(사유)`** 로 변환 → `FileNotFoundError` 대신 명확한 skip |
| `tests/qualification/wp0507_stack.py` | 하드코딩 기본 경로를 같은 해석기로 위임(모듈 상수는 import 시 해석, 실패는 `Stack()` 생성 시 보고) |
| `tests/test_wo_int_02_wp07_stability.py` | `sys.path.insert("/workspace/worktrees/r3/qual-gw-07")` 하드코딩 → 해석된 `GATEWAY_ROOT` |
| `tests/test_r21_contract_conformance.py` | `QUAL_AGTOOLS_ROOT`를 계약 파일 탐색 경로에 추가 → 교차 저장소 동등성 테스트가 실제로 실행 |

**검증**: env 없이 단독 실행 시 WP-02~04 **21건 skip**(사유 문구에 필요한 리비전과
`git worktree add … --detach fd12642` 명령이 그대로 출력), WP-05~07 57 passed/13 skipped,
`FileNotFoundError` 0건.

---

## 6. 실제 환경 검증 결과 (이 컨테이너에서 실행한 것)

3개 실제 프로세스(Gateway `uvicorn gateway:create_app`, AGTools `app.main:app`,
AGCore `app.main:app`)를 loopback에서 기동하고, **provider 상류만** 로컬 OpenAI 호환 stand-in으로
대체했다(외부 LLM 자격증명 없음 — 계약이 허용하는 유일한 대체). 라우팅·정책·인증·SSE·사용량 계측·
HTTP 홉·SQLite·파일시스템·PDF/Office 엔진은 전부 실제 실행이다.

| 항목 | 이번 라운드 실측 (2026-11-29 17:51~17:52) |
|---|---|
| 상주 RSS | Gateway **58,500 KB** · AGTools **135,300 KB** · AGCore **106,992 KB** |
| Gateway 지연 (n=15, stand-in provider) | 비스트림 p50 **19.93 ms** / p95 **26.64 ms** / max 27.30 · 스트림 p50 **19.71 ms** / p95 **27.51 ms** |
| 복수 사용자 동시 6(2 owner) | 전원 completed, wall **0.283 s**, p50 0.28 / p95 0.28 |
| 11요청 후 자원 | Gateway ΔRSS 0 KB · AGTools 0 KB · AGCore **+1,660 KB**, CPU 0.09 / 0.00 / 0.02 s, 스레드 1/4/7 |
| 5.1 MB 문서 업로드·색인 | **4.67 s**, AGCore ΔRSS **+43,136 KB** |
| SQLite 동시 8쓰기+4읽기 | **12/12 200**, 0.134 s |
| 10 run 장기 시퀀스 | 1.67 s, 잔여 checkpoint 상태 = `awaiting_approval`·`completed`·`failed`만 |
| 동시 업로드 경합(3×8) | 전원 < 500, 승자 1 / 리비전 2 / 본문 무혼합 (QP-14·16 회귀) |
| 손상 체크포인트 | **422 `checkpoint_corrupted`** 구조화 응답 (QP-17 회귀) |

원본: `docs/r3/qualification/wp10_metrics.json` (WP-05~07 라운드 원본 `wp0507_metrics.json`은 그대로 보존).

> **주의**: 위 지연 수치는 **Gateway/런타임 오버헤드 + 로컬 stand-in provider**의 값이다. 실제
> 모델 추론 시간·토큰 과금·모델 품질은 포함하지 않는다(§7 G8).

---

## 7. Release Gate (G1~G8)

| 게이트 | 항목 | 판정 | 근거 / 미비점 |
|---|---|---|---|
| **G1** | 자동 회귀 — 4개 저장소 전부 green, P0/P1 실패 0 | **PASS** | AGCore 1125 passed/1 xfailed · AGTools 147 · Gateway 83(+2 skip) · HD2AI 187+18, 빌드 exit 0 |
| **G2** | 보안 경계 — 인증·권한 상승·테넌트/오너 격리·문서 신뢰 경계 | **PASS** | QP-11·QP-12·QP-13 종결 + WP-06 인증/격리/파일보안 실측(`WP05_07_SECURITY_STABILITY_REPORT.md` §3) |
| **G3** | 데이터 무결성·오류 계약 — 원자성·리비전/콘텐츠 충돌·동시 쓰기·손상 체크포인트 | **PASS** | QP-14·QP-17 종결, QP-16 부수 해소, `{detail:{code,…}}` 봉투 준수 |
| **G4** | 계약 동결·교차 저장소 정합 | **PASS** | `dk/v1` 13 passed(AGCore↔AGTools 필드·오류코드 대조), `r3-office/v1`·`r3-capability/v1`·`r3-gateway/v1` 매니페스트 일치(manifest §repositories) |
| **G5** | 실환경 3프로세스 수행성(실 SQLite·FS·PDF/Office·SSE·승인·재개) | **PASS** | §6 실측 + WP-02~04 A~E 시나리오 83 passed, WP-07 런타임 9항목 |
| **G6** | 재현성 — 문서화된 명령으로 제3자가 동일 결과 재현 | **PASS** | §5 하네스 해석(env → 경로 → 리비전 검증 → skip 사유), `DEPENDENCY_LOCK.txt`, `pytest_wp10_final.txt` |
| **G7** | 실브라우저 E2E — Chromium 390px/320px 레이아웃, 승인 카드 클릭→재개, 다크/라이트 전환 | **NOT TESTED** | 컨테이너 Chromium 공유 라이브러리 13종 부재(`libnspr4.so` 등)로 실행 즉시 종료. 화면 상태 투영·버튼 노출 조건은 JS 테스트 187+18건으로 고정(KI-10, `PLATFORM_SUPPORT_MATRIX.md` §4) |
| **G8** | 운영 형상 — 실 외부 모델, `bwrap` 실샌드박스, ARM64/Windows, 운영 인증·CSRF, 실 AGCore↔AGTools 프로덕션 프록시 | **NOT TESTED** | provider는 로컬 stand-in(모델 지연·과금·품질 미측정), 컨테이너에 user namespace 없음(§`mcp_sandbox_unavailable` 게이트만 검증), ARM64/Windows 러너 없음, 운영 인증은 Server-HQ/프록시 소유 |

### 7.1 Release Readiness: **CONDITIONAL**

조건(닫으면 READY로 승격):

1. **G7 실브라우저 E2E** — Chromium 의존 패키지가 있는 호스트에서 390px/320px 레이아웃,
   워크플로 승인 카드 클릭→`approve`→재개, 오프라인 배너(KI-01), 테마 전환을 1회 실행.
2. **G8 실 외부 모델** — 실 LLM/Embedding/Vision 키로 §6의 지연·토큰 계측을 재측정(§6 수치는
   모델 추론 시간을 포함하지 않는다).
3. **G8 `bwrap` 실샌드박스** — user namespace가 가능한 호스트에서 stdio MCP가 샌드박스 내부에서
   실제로 읽기를 제한하는지 확인(현재는 "샌드박스 없으면 프로세스를 만들지 않는다"는 fail-closed만
   검증).
4. **G8 플랫폼** — Linux ARM64(Raspberry Pi)·Windows 러너에서 AGCore/AGTools 바이너리 기동 1회.
5. **QX-15(선택)** — 세션 첨부 knowledge 인제스트. P2 기능 결함으로 출시 차단 요건은 아니다.

---

## 8. Codex 인수 후 수행 작업

| # | 작업 | 근거 / 주의 |
|---|---|---|
| 1 | `HOTFIX-08B`(`5949941`) 병합 시 충돌 해소 — AGCore 2곳(`App.tsx` 인접 로직), HD2AI 1곳 | `AGPilot0011` `20455bd` 커밋 메시지의 실측 충돌 목록. **기존 구현 전면 재작성 금지** |
| 2 | `feat/r3-workflow-extensibility`·`feat/r2-canvas` 등 R2/R3 브랜치를 `main`에 단계적 통합 | 이번 라운드는 `integration/r3-handoff-candidate`에만 반영. `main` 병합·운영 배포는 미실행 |
| 3 | HD2AI `feat/r3-workflow-extensibility`(`caa3784`, `fix(r3-fix-05)`)와 `integration/r3-handoff-candidate`(`1624ca8`)의 **통합 방향 확정** | `1624ca8`은 `caa3784`의 조상이 아니다(서로 다른 선). 매니페스트는 `1624ca8`을 후보로 고정했고, 통합은 Codex 판단 대상 |
| 4 | QP-15 — AGTools 세션 첨부 knowledge 인제스트(청크·임베딩) 또는 AGCore 세션첨부 provider를 문서검색 라우트로 전환 | xfail 1건이 이 항목만 가리킨다 |
| 5 | QP-18 — `AGCORE_ALLOW_MOCK_FALLBACK` 기본값 정책(개발 기본 false 또는 `mock_fallback=true` 응답 표기) | 운영은 코드 강제 차단 상태 |
| 6 | G7·G8 재측정(실브라우저 390px, 실 모델, `bwrap`, ARM64/Windows) | §7.1 조건 1~4 |
| 7 | `office.*` 실라우트 개통 및 R3 Evidence 실수집 | 이전 라운드 §19.12·FIX-05 항목, 이번 라운드 범위 밖 |
| 8 | `EventJournal` 내구성(KI-06) — 재시작 후 `Last-Event-ID` 재생 | 현재 인메모리, 재시작 시 `410 event_replay_expired` 후 스냅샷 복원 |
| 9 | `integration/r3-handoff-candidate`를 `main`에 병합할 때 매니페스트의 `wp10_commit`(`9b74080`)과 갱신 커밋을 함께 확인 | §9 참조(문서와 커밋 SHA의 자기참조 방지) |

---

## 9. 형상 고정 (Release Manifest)

`docs/r3/R3_RELEASE_MANIFEST.{json,md}`가 4개 저장소의 호환 SHA를 고정한다.

| 저장소 | 브랜치 | 핀 SHA | 비고 |
|---|---|---|---|
| `AGPilot0005` (AGCore) | `integration/r3-handoff-candidate` | `37c9c26` + **WP-10 `9b74080`** | 이 문서·매니페스트·테스트가 `9b74080`에 포함된다. 매니페스트 갱신 커밋(`wp10_commit` 필드 확정)이 그 위에 얹히며, 그 커밋이 브랜치 팁이다 |
| `AGPilot0006` (AGTools) | `integration/r3-handoff-candidate` | `fd12642` | QP-06·QP-07 교정 |
| `AGPilot0010` (Gateway) | `integration/r3-handoff-candidate` | `97e248b` | |
| `AGPilot0011` (HD2AI) | `integration/r3-handoff-candidate` | `1624ca8` | WP-08·WP-09 문서 포함 |

검증은 §4.3의 SHA에서 직접 실행했다. `main` 병합·운영 배포·운영 자격증명 변경은 **하지 않았다**.

---

## 10. 재현 명령 (그대로 실행)

```bash
# 1) 자격용 체크아웃 (핀된 SHA)
git -C /workspace/repos/AGPilot0006 worktree add /workspace/worktrees/r3/qual-wp10-agtools --detach fd12642
git -C /workspace/repos/AGPilot0010 worktree add /workspace/worktrees/r3/qual-wp10-gw       --detach 97e248b
git -C /workspace/repos/AGPilot0005 worktree add /workspace/worktrees/r3/qual-wp10        integration/r3-handoff-candidate

# 2) AGCore 전체 회귀 (3프로세스 실제 기동, provider만 stand-in)
cd /workspace/worktrees/r3/qual-wp10
QUAL_GATEWAY_ROOT=/workspace/worktrees/r3/qual-wp10-gw \
QUAL_AGTOOLS_ROOT=/workspace/worktrees/r3/qual-wp10-agtools \
/workspace/.venv-r2canvas/bin/python -m pytest tests -q -rsxX
# 1125 passed, 1 xfailed (QP-15)

# 3) 교차 저장소
(cd /workspace/worktrees/r3/qual-wp10-agtools && /workspace/.venv-r2canvas/bin/python -m pytest -q)  # 147 passed
(cd /workspace/worktrees/r3/qual-wp10-gw      && /workspace/.venv-r2canvas/bin/python -m pytest -q)  # 83 passed, 2 skipped

# 4) HD2AI (핀 1624ca8)
git -C /workspace/repos/AGPilot0011 worktree add /workspace/worktrees/r3/qual-wp10-hd2ai --detach 1624ca8
export PATH=/workspace/node/bin:$PATH
(cd /workspace/worktrees/r3/qual-wp10-hd2ai/hd2ai-admin && ln -sfn <기존>/node_modules node_modules && npx tsc -b && npx vite build && node --test tests/*.test.mjs)  # 187 pass
(cd /workspace/worktrees/r3/qual-wp10-hd2ai/hd2ai-beta  && ln -sfn <기존>/node_modules node_modules && npx tsc -b && npx vite build && node --test tests/*.test.mjs)  # 18 pass

# 5) env 없이 단독 실행 (하네스 skip 동작 확인 — FileNotFoundError가 아니어야 한다)
cd /workspace/worktrees/r3/qual-wp10 && /workspace/.venv-r2canvas/bin/python -m pytest tests/test_wo_int_02_wp02_04_qualification.py -q -rs
# 21 skipped — 사유에 필요한 리비전(fd12642)과 worktree 생성 명령이 출력된다
```

검증 worktree는 작업 후 정리했다. 재실행 시 위 1)·4) 명령으로 다시 만든다.
