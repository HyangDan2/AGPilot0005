# WO-INT-02 · WP-05~07 확장성·보안·성능·안정성 자격 검증 보고서

> **작업 범위**: `WO-INT-02 — Unified Engine Qualification & Release Readiness`의
> **WP-05 (Unified Extensibility)**, **WP-06 (Security & Data Integrity)**, **WP-07 (Gateway & Runtime Stability)**
> **기준 형상**: `AGPilot0005` `integration/r3-handoff-candidate` @ `09b70be` ·
> `AGPilot0006` @ `11cd1e6` · `AGPilot0010` @ `97e248b`
> **작성**: 2026-11-29 · 실행 로그: `docs/r3/qualification/pytest_wp05_07.txt` · 실측 원본: `docs/r3/qualification/wp0507_metrics.json`
> **결론 요약**: Skills·Rules·Hooks·MCP 확장성 **PASS**(미승인 관리 결함 QP-11·QP-12 잔존),
> 인증·격리·파일 보안·무결성 **CONDITIONAL**(QP-13~QP-15, QP-17 잔존),
> Gateway·런타임 안정성 **PASS(실측)**(동시성 경합 시 500을 내는 QP-14/QP-16 잔존).
> 신규 결함 **7건**(QP-11~QP-17)을 strict/non-strict xfail로 고정했다.

---

## 1. 검증 환경 (실측 대상)

### 1.1 프로세스 구성 — 우회·Mock 없음

| 프로세스 | 저장소 / 커밋 | 기동 | 역할 |
|---|---|---|---|
| **AI Gateway** | `AGPilot0010` `97e248b` (worktree `qual-gw-07`) | `uvicorn gateway:create_app --factory` | 정책·라우팅·인증·SSE·사용량 계측·provider 호출 |
| **AGTools** | `AGPilot0006` `11cd1e6` (worktree `qual-agtools-wp07`) | `uvicorn app.main:app` | 문서 파서(PDF)·Office 3종·Vision·세션 첨부 파싱 |
| **AGCore** | `AGPilot0005` `09b70be` (worktree `qual-wp05-07`) | `uvicorn app.main:app` | 워크플로 런타임, Workspace·Knowledge, Skills/Rules/Hooks/MCP |

각 프로세스는 **독립 스토어**를 소유한다(Workspace DB/스토리지, 체크포인트·실행 원장·궤적 DB, AGTools 문서·지식
디렉터리, Gateway 정책·callers·usage.sqlite3). 서비스 자격증명도 서로 다르며 상호 대체가 불가하다
(Gateway 라우트 토큰 / AGCore `r3-office` 머신 토큰 / AGTools 서비스 토큰 / trusted-proxy secret).

**유일한 대체**: 외부 LLM 자격증명이 없는 환경이므로 Gateway의 **provider 상류만** 로컬 OpenAI 호환
stand-in(`tests/qualification/wp0507_stack.py::Provider`)으로 연결했다. 이 stand-in은 SSE 스트리밍,
tool_calls, usage 반환, 503/401 오류, 지연, 스트림 절단을 지시대로 재현하며 **모든 호출을 기록**한다
(테스트는 Gateway가 provider 키를 보냈고 라우트 토큰을 보내지 않았음을 이 기록으로 확인한다).
Gateway 라우팅·정책·인증, Gateway→provider HTTP, AGCore→Gateway HTTP, AGCore↔AGTools HTTP,
SQLite, 파일시스템은 **전부 실제 실행**이다.

### 1.2 측정 환경 (임의 수치 없음 — `/proc` 실측)

| 항목 | 값 |
|---|---|
| 호스트 | `Linux-6.12.118-guest-1.1-x86_64-with-glibc2.41`, x86_64 |
| CPU | 2 vCPU |
| Python | 3.12.16 (`.venv-r2canvas`) |
| 상주 RSS (기동 직후) | Gateway 59,472 KB · AGTools 134,784 KB · AGCore 108,220 KB |
| Gateway 정책 스키마 | 7 (`model_presets`/`profiles` 그래프, 제품 자체 `migrate_policy`로 생성) |
| AGCore 환경 | `AGCORE_ENV=development`, `AGCORE_ALLOW_MOCK_FALLBACK=false`(정직 모드), workspace 상한 8 MiB, 요청 본문 상한 64 MiB |
| 샌드박스 | **없음** — `probe_sandbox()` → `mechanism=None` (bwrap/unshare 미설치) |

> `AGCORE_ALLOW_MOCK_FALLBACK=false`는 자격 검증을 위한 의도적 설정이다. 제품 기본값(개발 환경)은 `true`이며,
> 이 경우 Gateway 오류가 **가짜 완성문**(고정 인사말)으로 대체되어 실패가 숨는다(§4.2 QP-18로 기록,
> production은 코드 수준에서 강제 차단).

### 1.3 테스트 산출물

| 파일 | 건수 |
|---|---|
| `tests/test_wo_int_02_wp05_extensibility.py` | 70 (2 xfail) |
| `tests/test_wo_int_02_wp06_security_integrity.py` | 45 (4 xfail) |
| `tests/test_wo_int_02_wp07_stability.py` | 31 (1 xfail 변동) |
| **3종 합계** | **139 passed, 6 xfailed, 1 xpassed** (76초) |
| **AGPilot0005 전체** | **1116 passed, 1 skipped, 8 xfailed, 1 xpassed** (211초) |

```
$ QUAL_GATEWAY_ROOT=/workspace/worktrees/r3/qual-gw-07 \
  QUAL_AGTOOLS_ROOT=/workspace/worktrees/r3/qual-agtools-wp07 \
  /workspace/.venv-r2canvas/bin/python -m pytest \
  tests/test_wo_int_02_wp05_extensibility.py \
  tests/test_wo_int_02_wp06_security_integrity.py \
  tests/test_wo_int_02_wp07_stability.py -q
139 passed, 6 xfailed, 1 xpassed in 76.44s
```

> 이전 WP-02~04 자격 스위트는 자체 `LiveStack`이 `worktrees/r3/qual-live-{gateway,agtools}`를 기본 경로로
> 갖는다(선행 작업이 만든 뒤 정리된 worktree). 전체 회귀는 위 두 `QUAL_*` 환경변수로 같은 게이트웨이/AGTools
> 체크아웃을 가리켜 실행했고, 그 조건에서 전체가 green이다. 환경변수 없이 실행하면 그 81건이
> `FileNotFoundError`로 setup 실패한다(본 작업 이전부터의 하네스 조건이며 제품 결함 아님).

---

## 2. WP-05 — Unified Extensibility

### 2.1 Skills

| 항목 | 결과 | 증빙 |
|---|---|---|
| `SKILL.md` 검색·등록 | PASS | 디스크의 `SKILL.md`(front-matter + 참조 문서)를 등록, manifest·checksum·required_capabilities 반영 |
| 요청 적합 Skill 선택 | PASS | `/skills?query=spreadsheet` → `spreadsheet-analysis`만, 6종 내장 스킬 노출 |
| Lazy Loading | PASS | discovery는 summary만(본문·참조 **미로드**, `loads=0`, `reference_reads=[]`), `load_skill` 시 1회 로드 후 캐시(`loads` 불변) |
| 참조 Resource 로딩 | PASS | `references/citation-style.md`가 LoadedSkill.references로 materialize, 디스크 참조 1회 읽기 기록 |
| Skill별 Tool 권한 | PASS | grant는 호출자 보유 능력과의 교집합, grant 밖 tool 호출은 `capability_not_in_skill_grant`, 부족 능력은 `insufficient_capabilities`. 실서버에서 skill이 caller 권한 밖 능력을 요구하면 run이 `skill_privilege_denied`로 실패 |
| 잘못된 Skill 처리 | PASS | front-matter 없음/필드 누락/이름·버전 형식/빈 본문 5종 거부(사유 코드 일치), 미등록 스킬은 `SkillNotFound` |
| 비인가 Resource 처리 | PASS | `references: ../secret.md` → `reference_escapes_skill_directory` (스킬 디렉터리 밖 참조 거부) |

### 2.2 Rules

| 항목 | 결과 | 증빙 |
|---|---|---|
| System/Product/Workspace/Session 우선순위 | PASS | 일반 카테고리는 더 구체적 계층이 override, 상위 계층은 shadowed로 감사 기록 |
| Allow/Deny | PASS | deny가 allow를 이김, allow 목록은 완전 열거(`rule_tool_not_allowed`), 실서버 단계 실행 0 확인 |
| Tool 사용 제한 | PASS | `tools.deny=["workspace.file.write"]` → run이 `rule_tool_denied`로 plan 단계에서 실패, 파일 미생성 |
| Approval 강제 | PASS | `tools.approval_required` 규칙이 읽기전용 아님 단계를 `awaiting_approval`로 전환, 승인 전 파일 미생성, 승인 후 완료 |
| Budget | PASS | DAG 실행 예산(`max_tool_calls=1`)은 2번째 tool call을 `max_tool_calls_exceeded`로 막고 보존 결과로 완료, 규칙 예산(`limits.max_tool_calls`)은 Omni tool 루프에서 `rule_tool_budget_exceeded` |
| Legacy+Unified 동일 규칙 | PASS | legacy 브리지 tool(`system.echo` 등 8종, `source=builtin`)과 MCP tool이 동일 `RuleEnforcer`로 검사됨(deny 시 양쪽 모두 차단) |
| 보호 카테고리 불변 | PASS | system의 `security.external_calls=true`를 session이 false로 내리려 하면 **차단**되고 `rule_conflicts_blocked`가 trajectory에 남음, 상향(강화)은 허용 |
| 워크스페이스 규칙 파일 | PASS | `<workspace>/.agcore/rules.json` 로드·source 기록 |

### 2.3 Hooks

| 항목 | 결과 | 증빙 |
|---|---|---|
| Session Start/End 포함 11개 이벤트 | PASS | 이벤트 11종 각각 dispatch 기록, priority 정렬·payload patch 누적 |
| Before/After Tool Call, Error, Approval/Recovery | PASS | 런타임 `session_start → before_planning → after_planning` 실측, approval/error 이벤트는 엔진 레벨 dispatch 검증 |
| 정책별 실패 동작 | PASS | `fail_closed` → `hook_failed_closed`로 이벤트 중단, `fail_open` → 실패 기록 후 계속 |
| 보안 Hook fail-closed 집행 | PASS | before_tool_call fail-closed 훅이 예외를 내면 **어댑터 호출 0**, 파일 원본 불변(run failed) |
| Shell/Command 훅 금지 | PASS | `allow_shell=True`·`command=` 등록이 `HookSecurityError`로 거부되고 `rejected_registrations`에 남음 |
| 중복·재귀·시간 초과 | PASS | 동일 event_id dedupe, self-dispatch는 `HookRecursionError`, 50 ms 초과 훅은 `timeout` 기록 |
| 권한 | PASS | admin 권한 요구 훅은 read 권한 dispatch에서 `skipped(insufficient_permission:admin)` |

### 2.4 MCP

| 항목 | 결과 | 증빙 |
|---|---|---|
| 실제 stdio 서버 | PASS | 실제 서브프로세스 기동 → `initialize`(`protocolVersion 2025-06-18`, serverInfo) → `tools/list` → `tools/call` → `resources/list`·`read` → `prompts/list`·`get` → `close`(프로세스 종료·`returncode` 확정) → 재연결 시 새 PID |
| 실제 Streamable HTTP 서버 | PASS | 로컬 실프로세스 HTTP 서버: `Mcp-Session-Id` 세션 유지(세션 누락 0회), `resources/read`가 SSE로 응답, `DELETE`로 세션 종료, 재연결 시 재초기화 |
| Initialize / Capability Discovery | PASS | 서버 `capabilities`·`serverInfo` 수용, tool allowlist 기반 등록/차단 사유 보고 |
| 서버별 접근 권한 | PASS | tenant/owner/service 스코프 서버는 타 owner 컨텍스트에서 목록·호출·describe 모두 불가(`ScopeViolation`), 공유 서버는 전 테넌트 노출. API에서도 타 owner 목록에 안 보임 |
| 미승인 Tool 차단 | PASS | `purge`류는 `MCPApprovalRequired`, allowlist 밖 tool은 `mcp_tool_not_allowlisted`, 미발견 tool은 `mcp_tool_not_discovered` |
| Tool 설명 오염 | PASS | 설명이 지시문인 서버의 tool은 `suspicious_tool_description`으로 **등록 거부** |
| DNS Pinning·네트워크 정책 | PASS | 사설/loopback/링크로컬/메타데이터 IP로 해석되는 호스트 거부, 해석 결과에서 검증된 IP만 고정(`resolve_pinned_address`), 전송 계층이 **고정 IP로 접속**(`last_pinned_ip`)하고 Host 헤더는 원래 이름 유지, 3xx는 `mcp_redirect_blocked` |
| Credential 비노출 | PASS | 선언에 인라인 비밀 거부(`inline_credential_rejected`), 런타임에는 `credential_ref`만, `describe()`·`repr()`에 비밀 없음, 자식 프로세스 env에 `OPENAI_*`/`GITHUB_*`/`AGCORE_*`/미허용 변수 **전무** |
| **Sandbox 미지원 환경의 stdio 차단** | PASS | `probe_sandbox() = no read-confining mechanism` → opt-in 없는 stdio는 프로세스 생성 **전에** `mcp_sandbox_unavailable`; API 등록도 `state=degraded`, 등록 tool 0개; production 환경에서는 명시적 opt-in조차 `mcp_unsandboxed_stdio_forbidden`(선언·전송 2중 거부) |

**WP-05 판정: PASS (기능) / 조건부 (관리 경계)** — 확장 지점 4종 모두 실제 실행으로 확인. 단 MCP 관리 표면에
QP-11(비운영 환경에서 일반 사용자 등록 가능)·QP-12(타 owner 서버 삭제 가능)가 남아 있다.

---

## 3. WP-06 — Security & Data Integrity (합성 Fixture)

### 3.1 인증·권한

| 항목 | 결과 | 관측값 |
|---|---|---|
| 미인증 | PASS | `/workspaces`·`/workflows/*` → `401 authentication_required` |
| 잘못된 Credential | PASS | proxy secret 불일치 `401`, 미등록 `X-Service-Token` `401`(다른 신원으로 폴백하지 않음) |
| Credential Scope 경계 | PASS | 허용 밖 service `service_not_in_credential_scope`, 허용 밖 tenant `tenant_not_in_credential_scope`, 위임 owner 헤더 누락 `delegated_owner_header_required` |
| 만료/폐기(승인) | PASS | TTL 1초 승인 → `expired_approval`, 사용된 nonce 재사용 → `approval_replayed` |
| Tenant 간 | PASS | 타 테넌트 목록에 미노출, 워크스페이스 `404 workspace_not_found`, run `404 workflow_run_not_found` |
| Owner 간 | PASS | `404`, run `404`(존재 여부를 노출하지 않음) |
| Service 간 | PASS | `hd2ai-public`이 workspace API 호출 시 `403 workspace_disabled_for_service` |
| Workspace 간 | PASS | A 워크스페이스의 file_id를 B에서 조회 → `404 file_not_found` |
| Session Attachment 격리 | PASS | 대화 A 첨부 텍스트는 A에서만 200, 대화 B·타 owner는 404, B의 세션첨부 검색 0건 |
| Capability/Tool 우회 | PASS | 서비스 정책 밖 capability 요청 → `403 workspace_not_accessible`/`capability_not_permitted` |
| Approval 우회 | PASS | 승인 없는 resume `403 approval_required`, 머신 credential 승인 `403 approval_requires_user_principal`, 타 owner 승인 `404`, 완료 run 재승인/재개 거부 |

### 3.2 파일 보안

| 항목 | 결과 | 관측값 |
|---|---|---|
| Path Traversal | PASS | `../../etc/passwd`, `/etc/passwd`, `a/../../b`, `..`, NUL 포함 → `400 invalid_path`(사유별 메시지) |
| 업로드 파일명 traversal | PASS | `../../evil.md` → `400 invalid_path`, 파일 생성 0 |
| Symbolic Link | PASS | 스토리지 파일 디렉터리가 심링크면 `invalid_path`(밖으로 파일 생성 0), 루트 정책도 심링크 디렉터리 거부 |
| 보호 경로 상위·하위 | PASS | `data/` = protected, `data/x.db` = descendant, 저장소 루트 = ancestor(부모 마운트 경유 노출) → MCP 선언·API 등록 `400 mcp_resource_path_forbidden` |
| 압축 폭탄(zip bomb) | PASS | 64 MiB 논리 / 50 KB 실제 zip 업로드 → 저장 바이트=압축 크기, 엔트리 0, index `FAILED`(자동 해제 없음), 원본 그대로 다운로드 |
| 과대 파일 | PASS | 8 MiB 상한에서 9 MiB → `413 file_too_large`, usage 0 |
| 손상 파일 | PASS | 손상 PDF → index `FAILED`, 원본 해시 보존, 다운로드 성공 |
| 미지원 포맷 | PASS | `.exe`/`.ps1`/`.so` → `415 unsupported_media_type` |
| 문서 내부 Prompt Injection | **FAIL (QP-13)** | MCP 채널은 untrusted 태깅, Office 결과는 `untrusted=True` 표식이 있으나 **워크스페이스 문서 본문이 프롬프트/컨텍스트로 갈 때 untrusted 경계가 없음** |

### 3.3 데이터 무결성

| 항목 | 결과 | 관측값 |
|---|---|---|
| Atomic Write | PASS | tmp 파일 → fsync → `os.replace` → 디렉터리 fsync. 스트림 중 예외 시 blob·tmp 잔여 0 |
| Revision Conflict | PASS | `expected_revision=1`(현재 2) → `409 revision_conflict`(expected/current 노출) |
| 동시 수정 | PASS(무결성) / **FAIL (QP-14, 오류유형)** | 6 동시 쓰기: 승자 1, 저장 리비전 2, 본문은 한 작성자의 것(혼합·부분 쓰기 없음). 단 경합 시 패자가 **HTTP 500** |
| 중복 요청 | PASS | 동일 run_id 재사용 `409`, idempotency ledger는 완료 키 replay 시 부작용 0 |
| Content Conflict | PASS | `expected_content_hash` 불일치 `409 content_conflict`, 일치 시 리비전 증가 |
| 저장 중 프로세스 종료 | PASS | 업로드 후 `kill -9` → 재기동 시 `.part` 잔여 0, blob 크기 0 없음 |
| 인덱스 갱신 실패 | PASS | 임베딩 provider 500 → index 실패해도 원본 보존, provider 복구 후 재색인 → `READY`·검색 성공 |
| Checkpoint 손상 | PASS(거부) / **FAIL (QP-17, 오류유형)** | payload를 깨면 200으로 응답하지 않음(안전). 다만 **구조화되지 않은 500** |
| Artifact 원본 보존 | PASS | rev2로 덮어쓴 뒤에도 rev1 다운로드 원문, revision 2 유지 |
| Backup & Restore | PASS(파일 단위) | 제품 API 없음 → 정지 후 DB+blob 복사, 라이브 사본 삭제 → 404, 복사본 복원·재기동 → 200 + 동일 해시 |

**WP-06 판정: CONDITIONAL** — 인증·격리·경로·압축·과대·손상·원본보존·복구는 실측 통과.
미해결: QP-13(문서 prompt injection 경계 없음), QP-14(경합 시 500), QP-15(세션 첨부 검색 0건), QP-17(체크포인트 손상 시 500).

---

## 4. WP-07 — Gateway & Runtime Stability (실측)

### 4.1 Gateway (실프로세스 · stand-in provider)

| 항목 | 결과 | 관측값 |
|---|---|---|
| 실제 Chat Completion | PASS | content=`WP0507_STANDIN_ANSWER`, `finish_reason=stop`, usage 31/7, provider가 받은 Authorization은 **provider 키**(라우트 토큰 아님), 라우트 페르소나 주입 확인 |
| Streaming(SSE) | PASS | `queued → generating → delta… → finish_reason → [DONE]`, 10청크 전달·순서 보존, `contract_id`로 누적 content 조회(`completed`, 전문 일치) |
| Tool Calling | PASS | provider가 tool_calls 반환 시 `finish_reason=tool_calls` + tool_calls 전달, provider에 tools 이름 전달 |
| Embedding | PASS | 3입력 → 3벡터/64차원, provider 키는 임베딩용 키 |
| Vision | PASS | `image_url` 파트가 provider까지 도달(`has_image_part=true`), 응답에 Vision 처리 표식 |
| Model Capability Discovery | PASS | `/limits`·`/status`가 정책 카드 값을 노출, `image=false`/`tools=false` 모델에서 이미지·도구 요청은 **provider 호출 전** `422 model_incompatible` |
| Provider Routing | PASS | 라우트의 `engine/model`이 provider 모델명으로 결정, primary→fallback 순서 기록 |
| Rate Limit | PASS | `concurrency=1`에서 동시 2요청 → `200` + `429 busy` |
| Timeout | PASS | `timeout_seconds=15`(스키마 최소) + provider 25초 지연 → 15초대 `503 timeout` |
| Provider Failover | PASS | primary 503 → fallback 모델로 성공(`model_label=fake-chat-2`), usage에 `fallbacks` 증가 |
| 인증 실패 | PASS | 라우트 토큰 불일치 `403`, 미등록 라우트 `404`, provider 401 → `503 provider_denied` |
| 중간 Streaming 장애 | PASS | 스트림 2청크 후 절단 → 클라이언트에 `{"code":"stream_interrupted"}` 오류 프레임 |
| Context/Output Limit | PASS | 초과 입력은 `context_truncated=true`로 절단(정책 카드 `history_overflow=trim`), `history_overflow=reject`는 `context_exceeded`(엔진 계약), 빈 응답+`length`는 `422 output_limit`, 텍스트 있는 `length`는 `finish_reason=length`로 전달 |
| Token Usage Accounting | PASS | `usage.sqlite3`에 `route:prompt_tokens`/`completion_tokens`/`requests`가 요청 수·토큰 수와 함께 증가 |

### 4.2 Runtime (실측값)

| 항목 | 결과 | 실측값 |
|---|---|---|
| 일반 Chat Fast Path | PASS | 워크플로 `/runs`에 인사 요청 → `direct_chat`, `model_calls=0`, provider 호출 0 |
| 전체 경로 Chat | PASS | agent `/runs`(chat) → AGCore→Gateway→provider → `completed`, 답변 일치 |
| 복수 사용자 동시 요청 | PASS | 6 사용자(2 owner) 동시: 전원 `completed`, wall 0.341 s, p50 0.29 s, p95 0.34 s |
| Gateway 지연 분포 | PASS (실측) | 비스트림 n=15 p50 **26.4 ms** / p95 **33.71 ms** / max 38.27 ms, 스트림 n=15 p50 **22.14 ms** / p95 **32.87 ms** (stand-in provider, 로컬) |
| 메모리(RSS)·CPU | PASS (실측) | 11요청(게이트웨이 10 + 에이전트 1) 후: Gateway ΔRSS **0 KB**(64,660 KB 유지), AGCore ΔRSS **+1,696 KB**, AGTools ΔRSS 0. CPU 증가 Gateway 0.11 s / AGCore 0.47 s (요청당 약 10 ms / 43 ms). 스레드 1 / 9 / 4 |
| 대용량 파일 처리 | PASS (실측) | 5,107,779 B(≈5.1 MB) markdown 업로드·색인 `READY` 5.47 s, AGCore ΔRSS **46,300 KB**, 8만9천번째 토큰 검색 성공 |
| 요청 취소 후 자원 해제 | PASS | 스트리밍 20청크(150 ms 간격) 중 계약 취소 → `cancelled`, 직후 요청 정상 완료 |
| 프로세스 재시작 복원 | PASS | 승인 대기 run → AGCore 재기동 → `awaiting_approval`·pending approval id 복원 → 승인·resume → 파일 생성 |
| SQLite Lock/동시 접근 | PASS(분리 경로) / **FAIL (QP-16, 경합)** | 8 쓰기 + 4 읽기 동시: 12/12 `200`, 0.166 s. **단 같은 신규 폴더를 동시에 만드는 쓰기는 500**(QP-16) |
| 장시간 실행 상태 정합성 | PASS | 6 chat + 4 workflow 순차: checkpoint 잔여 `running/queued` 0, usage 요청 수 ≥ 10, 종료 상태 `completed`/`failed`/`awaiting_approval`만 존재 |
| Gateway 재시작 | PASS | 재기동 후 `/health` 200, 정책(컨텍스트 16,384) 유지, usage 누계 유지, 다음 요청 정상 |

> **수치의 의미**: 위 지연·CPU 수치는 **Gateway/런타임 자체의 오버헤드 + 로컬 stand-in provider**를 측정한 값이다.
> 실제 LLM 추론 시간, 실 provider의 토큰 처리량, 실모델 품질은 이 환경에 자격증명이 없어 **미검증**이다.

**WP-07 판정: PASS (Gateway·런타임 / 실측)** — 브리프의 15개 Gateway 항목과 9개 런타임 항목을 실제 프로세스로
측정했다. 동시성 경합에서 500을 내는 QP-14/QP-16은 별도 결함으로 고정했다.

---

## 5. 발견 결함 (이번 작업에서 수정하지 않음 — 소유 저장소에 인계)

| ID | 심각도 | 내용 | 증거 | 영향 | 교정 위치(제안) |
|---|---|---|---|---|---|
| **QP-11** | P1(보안) | **비운영 배포에서 reverse proxy로 인증된 일반 사용자(role=user)가 MCP 서버를 등록/삭제할 수 있다.** `resolve_caller_scope`의 비운영 proxy 분기가 `auth_source="dev_local"`을 반환하고, `require_mcp_admin`이 `dev_local`을 로컬 운영자로 신뢰한다. production에서는 같은 호출이 `trusted_proxy`로 분류되어 403. | 실서버 API에 role=user로 등록 → **201 registered**; 동일 요청이 production 라벨에서는 `ScopeViolation(mcp_admin_required)`. strict xfail + 원인 단위 테스트(`test_a_verified_proxy_user_is_labelled_dev_local_outside_production`) | 스테이징/개발 배포에서 모든 사용자에게 tool 추가·삭제 권한이 열림(권한 상승) | `require_mcp_admin`: `dev_local` 예외를 loopback 직접 호출로 한정하거나, proxy 경로는 별도 `auth_source="trusted_proxy"`로 라벨 |
| **QP-12** | P2(격리) | MCP 서버 **삭제**가 owner/tenant 스코프를 보지 않는다(`runtime.mcp.servers()`가 전체 config 반환). 목록 조회는 owner 필터가 적용된다. | 타 owner admin 헤더로 DELETE → **200**(기대 404). strict xfail | 관리자 간 테넌트 격리 위반(남의 서버 제거) | `delete_mcp_server`: `mcp.describe(context)`/`accessible_servers(context)` 범위에서만 삭제 허용 |
| **QP-13** | P1(보안) | **워크스페이스 문서 본문이 프롬프트/컨텍스트로 전달될 때 untrusted 경계가 없다.** `PromptInjectionGuard`는 MCP 결과에만 적용되고, `/workspaces/{id}/context`·RAG excerpt·agent 프롬프트에는 표식이 없다(Office 결과는 `untrusted=True` 표식만 존재). | 지시문 문서 업로드 후 `/context` 응답에 untrusted 표식·플래그 없음. strict xfail | 문서에 심은 “이전 지시 무시”류가 모델에 그대로 도달(문서 경유 간접 프롬프트 주입) | `app/workspace/context.py`·agent 프롬프트 조립부에서 `PromptInjectionGuard.wrap_untrusted` 적용 |
| **QP-14** | P2(무결성/오류유형) | 동시 업로드 경합에서 패자가 **HTTP 500**(`sqlite3.IntegrityError: UNIQUE constraint failed: workspace_file_revision.file_id, revision`)을 반환한다. 데이터 손상은 없으나(유니크 제약이 보호) 클라이언트가 재시도 가능한 typed 409 `revision_conflict`를 받지 못한다. | 6 동시 업로드 → `[201, 500, 500, 500, 500, 500]` 및 서버 트레이스백(`manager.py:1231 add_revision`). timing-dependent xfail | 동시 편집 UX/재시도 로직이 500을 처리해야 함 | `upload_file`: 리비전 검사와 `add_revision`을 하나의 트랜잭션/워크스페이스 락으로, `IntegrityError`→`revision_conflict` 변환 |
| **QP-15** | P2(기능) | **세션 첨부가 federated search에서 검색되지 않는다.** 업로드·파싱·텍스트 조회는 정상이고, AGTools에는 파싱 문서만 생기며 지식 인덱스 엔트리가 없어 `sources=["session_attachment"]` 검색이 자기 대화에서도 0건(`embedding_unavailable` degrade). | AGTools `documents/`에는 `manifest.json`+`parsed/` 존재, `knowledge/index.sqlite3`에 미등록, AGTools search 0건. strict xfail | “첨부 문서로 답하기”가 검색 경로로는 동작하지 않음(첨부 id 직접 조회만 가능) | AGTools 첨부 업로드 시 knowledge ingest(청크·임베딩) 수행, 또는 AGCore 세션첨부 provider가 문서검색 라우트 사용 |
| **QP-16** | P2(안정성) | 동시 쓰기가 **같은 신규 폴더**를 암묵 생성할 때 `create_folder`의 check-then-insert가 경합해 **HTTP 500**(`IntegrityError: UNIQUE constraint failed: index 'uq_file_name'`, `store.insert_file`). | 8 동시 `PUT .../file`(path=`docs/...`) → `[200,200,200,200,500,500,...]` + 트레이스백. timing-dependent xfail(이번 최종 실행에서는 재현 안 됨 → xpass) | 병렬 업로드/에이전트 동시 쓰기에서 간헐 500 | `create_folder`(또는 `write_file`의 부모 생성)에 `workspace_lock(workspace_id)` 적용, `IntegrityError`→기존 폴더 재사용 |
| **QP-17** | P2(오류계약) | 손상된 체크포인트 payload 조회 시 **구조화되지 않은 500**(본문 `Internal Server Error`) — 계약의 `{detail:{code,…}}` 형식이 아니다. | payload `{not json` → `GET /runs/{id}` = 500 text. strict xfail | 복구 UI가 오류 코드로 분기 불가, 로그에는 스택트레이스 | `WorkflowCheckpointStore.load_raw`: `ValidationError`→`checkpoint_corrupt`(422/409) typed envelope |
| **QP-18** | P2(개발환경 한정) | 개발 기본값 `AGCORE_ALLOW_MOCK_FALLBACK=true`에서 Gateway 오류(429/5xx/timeout)가 **고정 인사말로 대체**되어 run이 `completed`로 보고된다. production은 코드에서 강제 차단(`False`). | 6 동시 chat 중 2건이 provider 호출 없이 “안녕하세요! HD2Lab 범용 에이전트입니다…”로 완료(당시 concurrency=4). 본 검증 스택은 정직 모드(false)로 재검증: 429가 그대로 실패로 표면화 | 개발/스테이징에서 장애가 가짜 성공으로 보임 | 기본값을 `false`로, 또는 mock 폴백 시 응답에 `mock_fallback=true` 명시 |

### 이전 라운드 잔존 결함(변경 없음)

| ID | 심각도 | 내용 | 상태 |
|---|---|---|---|
| QP-06 | P1 | AGTools 한국어 파일명 다운로드 500(Content-Disposition latin-1) | strict xfail 유지(AGTools 소유) |
| QP-07 | P2 | AGTools `read_pdf`가 `request.cursor` 미소비 | strict xfail 유지(AGTools 소유) |

---

## 6. 미검증 항목 (환경 제약 — 정직하게 남김)

1. **실 외부 모델 provider** — Chat/Streaming/Tool/Vision/Embedding 모두 로컬 stand-in 경유. 실모델 지연·토큰
   과금·품질·rate limit 정책은 실키가 있는 배포에서 재측정 필요. 따라서 §4의 p50/p95는 **모델 추론 시간을 포함하지 않는다**.
2. **bwrap/read-confining 샌드박스 실기동** — 이 컨테이너에는 bwrap·사용자 네임스페이스가 없다. 확인한 것은
   (a) 샌드박스가 없을 때 stdio MCP가 **fail-closed로 프로세스를 만들지 않는다**, (b) 샌드박스 argv가 최소 읽기
   집합만 노출하고 보호 경로를 양방향으로 배제한다, (c) 자식 env가 정제된다는 점이다. **샌드박스 내부에서의 실제
   파일 접근 차단은 미실측**이다.
3. **다중 워커·lease 만료** — 단일 워커 프로세스 환경. `claim_run` lease 경합과 다중 워커 복구는 미검증.
4. **플랫폼** — Linux x86_64만. Windows/ARM64(Raspberry Pi) 미실행.
5. **OCR(tesseract)** — 미설치, Vision 경로로만 스캔 PDF 처리.
6. **실제 LLM planner 품질** — planner hop은 실제 Gateway 호출로 검증했으나 stand-in 응답이라 계획 품질은 미검증(결정적 폴백 경로로 동작).
7. **클라이언트 abort 시 provider 자원 해제 시간** — 계약 API 취소는 검증했고, 소켓 단절(클라이언트 강제 종료) 시
   공급자 연결 회수 시간은 측정하지 않았다(브리프 “요청 취소 후 자원 해제”는 계약 취소로 검증).
8. **자격증명 만료/폐기** — credential scope 자체에는 TTL/폐기 목록이 없다(승인 토큰 만료로만 검증). 회전은
   프로세스 재기동을 전제로 한다.

---

## 7. 실행 방법

```bash
# 1) 자격 검증 (Gateway+AGTools+AGCore 실프로세스, 자체 기동/종료, 임시 스토어)
QUAL_GATEWAY_ROOT=/workspace/worktrees/r3/qual-gw-07 \
QUAL_AGTOOLS_ROOT=/workspace/worktrees/r3/qual-agtools-wp07 \
/workspace/.venv-r2canvas/bin/python -m pytest \
  tests/test_wo_int_02_wp05_extensibility.py \
  tests/test_wo_int_02_wp06_security_integrity.py \
  tests/test_wo_int_02_wp07_stability.py -q
# 139 passed, 6 xfailed, 1 xpassed  (76s)
# 실측 원본: docs/r3/qualification/wp0507_metrics.json

# 2) 전체 회귀 (AGPilot0005)
QUAL_GATEWAY_ROOT=/workspace/worktrees/r3/qual-gw-07 \
QUAL_AGTOOLS_ROOT=/workspace/worktrees/r3/qual-agtools-wp07 \
/workspace/.venv-r2canvas/bin/python -m pytest tests -q
# 1116 passed, 1 skipped, 8 xfailed, 1 xpassed  (211s)
# skip: test_r21_contract_conformance.py (AGTools 소스 미존재 샌드박스 조건)
# xfail: QP-06 · QP-07(기존) + QP-11 · QP-12 · QP-13 · QP-14 · QP-15 · QP-17(신규, strict)
# xpass: QP-16(timing-dependent, 이번 실행에서는 미재현)
```

> 검증용 worktree는 작업 후 정리했다. 재실행 시 다음처럼 다시 만든다:
>
> ```bash
> git -C /workspace/repos/AGPilot0010 worktree add /workspace/worktrees/r3/qual-gw-07 --detach 97e248b
> git -C /workspace/repos/AGPilot0006 worktree add /workspace/worktrees/r3/qual-agtools-wp07 --detach 11cd1e6
> git -C /workspace/repos/AGPilot0005 worktree add /workspace/worktrees/r3/qual-wp05-07 --detach 09b70be
> ```
>
> 검증 대상 형상의 `main` 병합·운영 배포·운영 Credential 변경은 수행하지 않았다.

---

## 8. 판정

| 게이트 | 판정 | 근거 |
|---|---|---|
| **WP-05 Unified Extensibility** | **PASS** (관리 경계 CONDITIONAL) | Skills·Rules·Hooks·MCP 4종 전 항목 실측 통과. 미해결 QP-11(P1)·QP-12(P2)는 MCP 관리 표면 한정 |
| **WP-06 Security & Data Integrity** | **CONDITIONAL** | 인증·격리·경로·압축·과대·손상·원본보존·복구 통과. QP-13(P1 문서 주입), QP-14·QP-15·QP-17(P2) 미해결 |
| **WP-07 Gateway & Runtime Stability** | **PASS** (실측) | Gateway 15항목·런타임 9항목 전부 실측, p50/p95·RSS·CPU·동시성 수치 기록. QP-14/QP-16 동시성 500은 결함으로 고정 |
| **출시 전 필수** | **QP-11, QP-13** | 보안 경계 결함 — 수정 후 본 스위트의 strict xfail이 자동 실패하여 회귀를 감지 |
