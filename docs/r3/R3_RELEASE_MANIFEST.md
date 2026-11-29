# WO-INT-02 Release Manifest — `integration/r3-handoff-candidate` (WP-10 최종)

- **Work Order**: `WO-INT-02 — Unified Engine Qualification & Release Readiness` (WP-10 최종 회귀·릴리스 게이트)
- **Generated At**: `2026-11-29T10:05:00+09:00` · WP-01 `15:45` · WP-02~07 `17:26` · **WP-10 `18:00`**
- **Manifest version**: `wo-int-02-wp10/v1`
- **Main Merge / Production Deploy**: **Forbidden (Not Executed)**
- **Release Readiness**: **CONDITIONAL** — 조건은 §WP-10.4

## Compatible Repository SHAs (Single Runnable Candidate)

아래 SHA는 **WP-10 검증을 그 커밋에서 직접 실행**한 값이다(§WP-10.3 실행 증빙). `AGPilot0005`만
기준 SHA(`37c9c26`)와 WP-10 커밋(`9b74080`)을 함께 적는다. 이 매니페스트를 SHA로 확정하는 커밋은
`9b74080` 위에 얹히며, 고정 SHA 필드만 바꾼다(브랜치 팁 = 그 갱신 커밋).
WP-01 라운드의 SHA·검증 내역은 §WP-01(이력)에 그대로 남긴다.

| Component | Repository | Branch | Pinned SHA | Contracts | Verification (WP-10) |
| --- | --- | --- | --- | --- | --- |
| **AGCore** | `HyangDan2/AGPilot0005` | `integration/r3-handoff-candidate` | `37c9c26` + **WP-10** `9b74080` | `r3-workflow/v1`, `r3-office/v1`, `dk/v1` | 전체 `1125 passed, 1 xfailed, 0 failed, 0 skipped` / WP-02~04 `83 passed` / WP-05~07 `145 passed, 1 xfailed` / `dk/v1` 교차 대조 `13 passed` |
| **AGTools** | `HyangDan2/AGPilot0006` | `integration/r3-handoff-candidate` | `fd12642` | `r3-capability/v1`, `r3-office/v1`, `dk/v1`, `agtools.dk_error/v1` | 전체 `147 passed, 0 failed` (QP-06·QP-07 교정 포함) |
| **Gateway** | `HyangDan2/AGPilot0010` | `integration/r3-handoff-candidate` | `97e248b` | `r3-gateway/v1` | 전체 `83 passed, 2 skipped`(skip = Server-HQ 배포 스크립트 2종), `0 failed` |
| **HD2AI** | `HyangDan2/AGPilot0011` | `integration/r3-handoff-candidate` | `1624ca8` | `r3-workflow/v1`, `dk/v1` | `hd2ai-admin` `tsc -b`+`vite build` exit 0, `187/187` · `hd2ai-beta` exit 0, `18/18` |

Dependency lock: 각 저장소 `docs/r3/DEPENDENCY_LOCK.txt`(`/workspace/.venv-r2canvas`, Python 3.12.16,
`pip freeze`).

> **HD2AI 브랜치 주의**: `1624ca8`은 `integration/r3-handoff-candidate`의 팁이며,
> `feat/r3-workflow-extensibility`(`caa3784`, `fix(r3-fix-05)`)는 **이 커밋의 조상이 아니다**.
> 두 선의 통합 방향은 Codex 인수 후 결정 사항이다(WP-10 인수 문서 §8-3).

## WP-10 — 잔존 결함 종결 (8건)

| ID | 심각도 | 내용 | 교정 위치 | 증거 |
| --- | --- | --- | --- | --- |
| QP-11 | P1(보안) | 비운영 reverse proxy 사용자가 MCP 서버 등록/삭제 가능(`auth_source=dev_local` 라벨). 게이트의 `ScopeViolation`이 잡히지 않아 실제 응답은 500이었다 | `app/core/auth.py`(proxy → `trusted_proxy` 전 환경) · `app/api/workflow.py`(`403 mcp_admin_required`) | `test_qp11_plain_user_cannot_register_an_mcp_server`, `test_a_verified_proxy_user_is_labelled_trusted_proxy_outside_production` |
| QP-12 | P2(격리) | MCP 서버 삭제가 owner/tenant 스코프 무시 | `delete_mcp_server` → `accessible_servers(context)` 범위, 밖은 404 | `test_qp12_another_owner_cannot_delete_my_mcp_server` |
| QP-13 | P1(보안) | 워크스페이스 문서 본문이 프롬프트/컨텍스트로 갈 때 untrusted 경계 없음 | `app/workspace/context.py`(`<<<UNTRUSTED_DATA …>>>` 래핑) · `app/workspace/contracts.py`(`excerpts[]`, `untrusted_data`) · `app/knowledge/service.py` | `test_document_prompt_injection_is_neutralised` |
| QP-14 | P2(무결성/오류유형) | 동시 업로드 패자가 HTTP 500 | `app/workspace/manager.py`(워크스페이스 임계구역 + `IntegrityError`→409) | `test_qp14_concurrent_losers_receive_a_typed_conflict` |
| QP-17 | P2(오류계약) | 손상 체크포인트가 bare 500 | `app/workflow/checkpoint.py`(`checkpoint_corrupted`) · `app/api/workflow.py`(422 봉투) | `test_qp17_corrupt_checkpoint_answers_a_typed_error` |
| QP-16 | P2(안정성) | 같은 신규 폴더 동시 생성 시 500 | QP-14와 같은 임계구역 + `409 file_exists` | `test_qp16_concurrent_writes_into_the_same_new_folder` (부수 해소) |
| QP-06 | P1(AGTools) | 한글 파일명 다운로드 500 | AGTools `fd12642` | `test_korean_named_document_can_be_downloaded` (xfail → PASS) |
| QP-07 | P2(AGTools) | `read_pdf`가 `cursor` 미소비 | AGTools `fd12642` | `test_large_pdf_continuation_honours_the_cursor` (xfail → PASS) |

### WP-10.1 잔존 결함 (출시 차단 아님)

| ID | 심각도 | 내용 | 상태 |
| --- | --- | --- | --- |
| QP-15 | P2(기능) | 세션 첨부가 knowledge 인덱스에 없어 `sources=["session_attachment"]` 검색 0건 | strict xfail 1건, AGTools 기능 추가 필요 |
| QP-18 | P2(개발 한정) | `AGCORE_ALLOW_MOCK_FALLBACK=true`에서 Gateway 장애가 고정 인사말로 완료 처리 | 운영은 코드 강제 차단, 기본값 정책은 Codex 인수 항목 |
| KI-01~KI-10 | P2/P3 | HD2AI 알려진 문제·미지원 기능 | `AGPilot0011 docs/r3/KNOWN_ISSUES_AND_LIMITATIONS.md` 단일 원본 |

### WP-10.2 하네스 정리 (재현성)

삭제된 임시 worktree 경로(`qual-live-*`, `qual-gw-07`) 의존을 제거했다.
`tests/qualification/live_stack.py::resolve_companion_root`가 env → 기존 경로 → `/workspace/repos`,
`worktrees/r3` 순으로 탐색하되 **발견된 체크아웃의 HEAD가 자격 기준 커밋(`fd12642`/`97e248b`)과
일치할 때만** 채택하고, 없으면 `pytest.skip(필요 리비전 + 생성 명령)`. WP-07의 하드코딩 경로 1건,
`dk/v1` 교차 대조 테스트의 AGTools 소스 탐색도 같은 방식으로 고쳤다.

### WP-10.3 검증 산출물

| 파일 | 내용 |
| --- | --- |
| `docs/r3/qualification/pytest_wp10_final.txt` | AGCore 전체 회귀 원본(`-rsxX`, 1125 passed / 1 xfailed) |
| `docs/r3/qualification/wp10_metrics.json` | WP-10 실측(RSS·지연·동시성·대용량·장기 시퀀스) |
| `docs/r3/qualification/WP10_CODEX_HANDOFF_AND_RELEASE_GATE.md` | 인수 문서·게이트 G1~G8·Codex 작업 목록 |
| `docs/r3/WORKFLOW_EXECUTION_CONTRACT.md` §23 | WP-10 최종 종결 기록 |

### WP-10.4 Release Gate 요약 (상세: 인수 문서 §7)

| Gate | 판정 |
| --- | --- |
| G1 자동 회귀(4 저장소 green, P0/P1 0) | **PASS** |
| G2 보안 경계 | **PASS** |
| G3 데이터 무결성·오류 계약 | **PASS** |
| G4 계약 동결·교차 저장소 정합 | **PASS** |
| G5 실환경 3프로세스 수행성 | **PASS** |
| G6 재현성 | **PASS** |
| G7 실브라우저 E2E(390px/320px) | **NOT TESTED** |
| G8 운영 형상(실 모델·bwrap·ARM64/Windows·운영 인증) | **NOT TESTED** |

**Release Readiness: CONDITIONAL.** 조건: (1) Chromium 의존성이 있는 호스트의 390px/320px 실브라우저
E2E, (2) 실 LLM/Embedding/Vision 키로 지연·토큰 재측정, (3) user namespace 가능 호스트의 `bwrap`
실샌드박스 확인, (4) ARM64·Windows 러너에서 기동 1회.

---

## WP-01 — residual defects closed (이력, 2026-11-29 15:45)

> 아래는 WP-01 라운드의 기록이다. 그 시점의 측정 커밋은 `bf53158`(AGCore)·`9509899`(AGTools)·
> `9932d82`(Gateway)·`b77f294`(HD2AI)이며, 현재 후보 SHA는 위 표를 따른다. 3.x 절 번호는 원문 유지.

### 3.1 Evidence coverage (`AGPilot0005` `app/workflow/evidence.py`)

| Defect | Before | After |
| --- | --- | --- |
| Early return on a `citation_ref` that matched a hit identity | a hit carrying only that address was `covered` — the identity/type/revision/body verdict never ran | removed; a citation reference is never an identity substitute and every verdict runs all four checks |
| Same filename credited a different document | a declaration with `id=doc_1, title=a.pdf` was covered by `document_id=doc_9, name=a.pdf` | a declaration that names an id is matched on that id only; the name/path fallback exists only for a declaration with no id |
| A pinned revision credited by an unnamed hit | `revision=2` declaration covered by a hit with no revision | `failed` / `revision_unverified` |
| Same id, different revision | already `revision_mismatch` (unchanged) | unchanged |
| Empty body / metadata only | already `evidence_body_missing` (unchanged) | unchanged, now asserted together with the cases above |

Aggregation and surfaces: `requested/covered/missing/failed` plus `missing_references` and
`reasons` are derived from the entries, and the REST snapshot, the SSE terminal frame, the
checkpoint, the agent view (`status=partial`) and the trajectory metadata all carry the same
projection — asserted end to end with one covered, one `evidence_body_missing` and one missing
source (`tests/test_r3_wp01_residual_closure.py::TestWp01CoverageSurfaces`).

### 3.2 Office adapter authentication (`AGPilot0005` `app/workflow/office_adapter.py`)

Before: every root received one shared credential path and only `X-HD2Lab-*` headers. AGTools
authenticates with `X-Service-Token`/`Authorization` and reads `X-Owner-Id`/`X-Tenant-Id`, so
an AGTools call ran as `default_user` in `default_tenant` (its fallback) with no credential at
all. After:

* **Per-service authentication** — `service_tokens={"agcore": …, "agtools": …}`: each capability
  is called with the credential of the service that owns it (`X-Service-Token`), never the
  other service's. A token may be a provider callable, so a rotation is re-read per call.
* **Per-service identity vocabulary** — `SERVICE_IDENTITY_HEADERS`: AGCore gets
  `X-HD2Lab-Tenant/User/Service/Workspace/Conversation`, AGTools gets
  `X-Owner-Id`/`X-Tenant-Id`/`X-Access-Scope` plus the R3 aliases its office router already
  honours. Discovery and health requests use the same profile.
* **Fail-closed credentials** — once per-service credentials are configured, a missing,
  expired or unreadable credential raises `credential_missing`/`credential_unavailable`
  **before** any request is built; `401`/`403` from either service raises
  `credential_rejected` with no retry and no re-route to the other service root.
* **Scope cannot be restated** — `SCOPE_OVERRIDE_KEYS`: a plan step body or model-produced
  argument naming a tenant/owner/service/role/token/header is refused with
  `scope_override_rejected`; `AdapterCallScope.extra_headers` can no longer override a verified
  identity header (reserved names are dropped). Only the server-side `ExecutionScope` decides
  attribution.
* **Discovery ↔ execution** — only a capability the owning service confirmed in its
  `r3-office/v1` manifest runs after `refresh_capabilities`; a failed discovery (`401`) leaves
  the capability set empty, so nothing executes, and the refused call sends no request.

### 3.3 Pre-existing regressions

| Suite | Failure | Root cause | Resolution |
| --- | --- | --- | --- |
| AGCore `test_add_02` | `AttributeError: '_DummyNoop' object has no attribute 'create'` | **Test fixture**: durable analysis is gated by `AGCORE_DURABLE_ANALYSIS_SERVICES`; the test never enabled it for `hd2ai-beta`, so `AnalysisServices.create` took the legacy path the test forbids | fixture: service allowlist enabled for the test, and the legacy dummy now raises `legacy_analysis_fallback_used` so the durable path is proven, not assumed |
| AGTools `test_root_page` | `'문서 색인 관리' not in …` | **Stale assertion**: `4a28962` renamed the console to the AGTools admin shell (`AGTools · HD2Lab`, queue view) and the test kept the old title | assertion updated to the console's current contract (queue view + JS asset), not weakened |
| AGTools `test_search_engine` | `502` from the admin test search | **Test fixture**: the provider double's signature predates the `category`/`time_range`/`max_snippet_chars` keyword arguments, so both providers raised `TypeError` | double accepts `**kwargs` |
| AGTools web search rate limit | (exposed by the fixed fixture) public tenant got `200` on a cached answer after its RPM was spent | **Product defect**: the shared TTL cache was read before the per-tenant rate limit, so a public caller could search without limit off one cached answer | rate limit charged before the cache read; regression test `test_a_cached_answer_is_still_charged_against_the_rate_limit` |
| Gateway 3 SKIPs | `test_release`, `test_socket_mode`, `test_startup_repair` | **Deployment artifacts outside this checkout**: `ai_gateway_release.py`/`ai_gateway_startup_repair.py` are `Server-HQ/scripts` ops scripts (`/var/www/scripts` on the host); `socket_mode.py` is product code that also ships in this repository | `socket_mode.py` tests now run against the in-repo module (4 tests, PASS); the two ops-script modules stay skipped here but are runnable via `AIGW_DEPLOYMENT_SCRIPTS=/path/to/Server-HQ/scripts` and pass (6/6) against the real scripts |

## Unverified (Requires Staging / Target Environment)

WP-10 시점의 미검증 목록은 §WP-10.4의 G7·G8과 `docs/r3/qualification/WP10_CODEX_HANDOFF_AND_RELEASE_GATE.md` §7.1이
최신이다. WP-01 시점의 목록은 다음과 같았다(2번은 WP-10에서도 여전히 미검증, 1번은 WP-02~04 실3프로세스
자격으로 해소).

1. Live multi-process AGCore ↔ AGTools ↔ Gateway HTTP smoke with `python-docx`/`openpyxl`/`python-pptx` installed.
2. `bwrap` live sandbox execution in a namespace-capable host.
3. Live Chromium 390px E2E + production auth/CSRF + real LLM/Embedding/Vision model calls.
