# R3 Workflow Execution Contract — WO-R3-PREDEV

> **대상 저장소**: AGPilot0005 (AGCore) · 브랜치 `feat/r3-workflow-extensibility`
> **선행 커밋**: `552df4b` (WP-03~WP-08, WP-10 엔진) · **본 작업**: WP-01/02/09 + Runtime/API/Acceptance/Docs
> **버전**: R3-PREDEV v1.1 (2026-11-28) — §17 Runtime·안전성 교정(FIX-01~08) 반영
> **범위**: Planner, Execution Plan, Skill, Rules, Hook, MCP, Unified Tool Registry, Checkpoint/Resume,
> Trajectory, REST/SSE API, Acceptance A~H, R2.1 및 Codex 통합 요구사항.
> **Lean Engineering v1.1 준수**: `app/runtime/langgraph_r1.py`, `app/workspace/*`, `app/canvas/*`는 무수정.
> `app/schemas/events.py`와 `app/main.py`에는 additive 확장만 넣었다.

---

## 0. 구성 파일

| 파일 | 역할 | 성격 |
|---|---|---|
| `app/workflow/safety.py` | WP-10 실행 스코프, 승인 토큰, 프롬프트 인젝션 방어, 멱등 원장 | 선행(552df4b) |
| `app/workflow/registry.py` | WP-07 통합 도구 카탈로그 | 선행 + 정책 1건 확장 |
| `app/workflow/rules.py` | WP-04 4계층 규칙 해석 | 선행 |
| `app/workflow/skills.py` | WP-03 SKILL.md 발견·지연 로딩·capability 위임 | 선행 |
| `app/workflow/hooks.py` | WP-05 11개 훅 이벤트, fail-open/closed | 선행 |
| `app/workflow/mcp.py` | WP-06 MCP 수명주기·정규화·자격증명 격리 | 선행 |
| `app/workflow/budget.py` | WP-08 컨텍스트 배분·압축·실행 한도 | 선행 |
| `app/workflow/office_adapter.py` | R2.1/AGTools 5-capability 어댑터(Mock/Runtime) | 선행 |
| **`app/workflow/planner.py`** | **WP-01 라우팅·플랜 DAG·조건부 Replanning** | 신규 |
| **`app/workflow/checkpoint.py`** | **WP-02 체크포인트 저장/재개 + WP-10 재검증** | 신규 |
| **`app/workflow/trajectory.py`** | **WP-09 구조화 Trajectory, 시크릿 마스킹** | 신규 |
| **`app/workflow/runtime.py`** | **WP-02 LangGraph 실행 그래프, 승인 게이트, SSE** | 신규 |
| **`app/api/workflow.py`** | **`/agent/workflows/*` REST + SSE** | 신규 |
| **`app/schemas/events.py`** | `EventType`에 `workflow.*` 9종 additive 추가 | 10줄 추가 |
| **`app/main.py`** | `workflow_router` 등록 | 2줄 추가 |
| **`tests/test_r3_workflow_acceptance.py`** | **Acceptance A~H + API 스모크 (40 tests)** | 신규 |
| **`tests/test_r3_fix01_hardening.py`** | **FIX-01~08 하드닝 검증 (57 tests)** | §17 (FIX WO) |
| **`app/workflow/{scope,ledger,transport,isolation,omni}.py`** | **FIX-01/02/03/07/04 신규 엔진** | §17 |

---

## 1. Workflow Execution Contract (실행 계약)

### 1.1 두 개의 라우트 — 섞이지 않는다

`Planner.plan()`은 요청을 둘 중 하나로만 보낸다.

| route | 조건 | 보장 |
|---|---|---|
| `direct_chat` | `execution_mode="direct"` / capability 없음(auto) / 작업 신호 없음(auto) | **추가 모델 호출 0건, Skill 로딩 0건, Workflow 그래프 실행 0건** (구조적 보장 — planner가 해당 컴포넌트를 호출하기 전에 반환) |
| `workflow` | `execution_mode="workflow"` 또는(auto) capability + 작업 신호 존재 | `ExecutionPlan` DAG 실행, 단계별 체크포인트·Trajectory·이벤트 |

작업 신호(`Planner._looks_like_work`): `context.force_workflow=true`, `context.requires_tools=true`,
`context.params` 존재, 또는 질의에 `작성/만들/생성/분석/비교/정리/보고서/슬라이드/workflow/report/anal/compar/generate/build/draft/summar` 중 하나 포함.

> 해석 주의: `auto` 모드에서 `available_capabilities`만으로는 workflow로 가지 않는다. 잡담("ㅇㅇ")에
> 5개 capability가 붙어 있어도 `direct_chat`이다 (Acceptance H, `test_auto_mode_ignores_capabilities_without_a_work_signal`).

### 1.2 실행 단계 (LangGraph 노드)

```
START ─(entry)─> context_resolve ─> rules_resolve ─> capability_discover ─> plan ─> execute_dag
                        │(실패)          │(실패)                              │(실패)
                        └──────────────> report <─────────────────────────────┘
execute_dag ─(completed)─> validate_hooks ─> store_artifacts ─> report ─> END
            └(그 외)──────────────────────────────────────────> report
```

| 노드 | 책임 | 실패 시 |
|---|---|---|
| `context_resolve` | `workflow.started` 발행, `session_start` 훅, 컨텍스트 토큰 계측, 체크포인트 생성 | 예외는 실행기 최상위에서 `failed` |
| `rules_resolve` | `RulesEngine` 구성·해석, 적용 규칙 Trajectory 기록 | `rule_resolution_failed` → `report` |
| `capability_discover` | 도구/office capability 열거, Skill **요약만** 발견(본문 로딩 없음) | - |
| `plan` | `before/after_planning` 훅, Planner 호출, Skill 권한 검증·로딩, `workflow.plan.created` | `planner` 단계 실패 → `report` |
| `execute_dag` | DAG 스케줄러(직렬/병렬 fan-out·fan-in/조건부 skip/재시도/타임아웃/취소/승인/Replan) | `failed`/`awaiting_approval`/`cancelled` |
| `validate_hooks` | `workflow_completed` 훅 (fail-closed 시 런 실패) | `failed` |
| `store_artifacts` | 산출물(파일/pptx 등) Trajectory·결과에 수집 | - |
| `report` | `session_end` 훅, Trajectory 종료, 최종 체크포인트, 종료 이벤트 | - |

그래프는 프로세스당 1회 컴파일(`get_compiled_workflow_graph()`), 실행별 상태는
`config["configurable"]["run_ctx"]`로 주입한다 (R1.3 `langgraph_r1.py` 관례 동일).

### 1.3 상태 전이

| 상태 | 의미 | 다음 가능 상태 |
|---|---|---|
| `pending` | 체크포인트 생성 직후 | `running` |
| `running` | 실행 중 (단계 완료마다 재저장) | `awaiting_approval` · `completed` · `failed` · `cancelled` |
| `awaiting_approval` | 휴먼 승인 대기 (`pending_approval_id` 존재) | `running`(승인 후 resume) · `cancelled` |
| `completed` | 모든 단계 완료(또는 skip) | 종료 |
| `failed` | 복구 불가 실패 (원인 보존) | 종료 (`resume`은 재시도 용도로만 허용) |
| `cancelled` | 호출자 취소 | 종료 (`resume` 거부: `workflow_run_cancelled`) |

REST 결과에는 `direct_chat`(워크플로 미실행)이 추가로 나타나며, 이 경우 체크포인트 상태는 `completed`로 남는다.

### 1.4 보장 / 비보장

**보장**
1. 완료 단계는 재개 시 **재실행되지 않는다** (체크포인트 `completed_steps` + 멱등 원장 2중).
2. 승인 없이는 `approval_required` 단계가 실행되지 않으며, **모델이 만든 승인 토큰은 구조적으로 거부**된다.
3. `before_file_write` fail-closed 훅이 실패하면 **원본 파일은 변경되지 않는다** (어댑터 호출 자체가 없다).
4. 단계 실행은 `timeout_seconds`로 상한이 있고, 재시도는 `max_retries`로 상한이 있다.
5. 다른 tenant/owner/service/session/workspace의 런은 읽기·재개가 불가하다.
6. 실행 예산(`max_steps`, `max_tool_calls`, 컨텍스트 토큰)을 넘으면 실행이 중단되고 코드가 남는다.
7. 실패 시 **실제 원인 코드/메시지**가 `error`와 `trajectory.failures`에 남는다.

**비보장 (명시적 한계)**
- `AGPolicy` RL 학습은 미구현. `WorkflowTrajectory.learning_payload()`로 특징만 제공한다.
- 취소는 **협조적**이다: 실행 중인 단일 도구 호출은 끝까지 진행되고, 다음 단계 경계에서 취소가 반영된다.
- 진행 중인 런에 대한 `cancel`과 런 자신의 최종 저장이 경합하면 마지막 저장이 이긴다(운영 시 cancel은 승인 대기/유휴 런에 사용 권장).
- LLM 기반 자동 플래닝은 미구현(모델 훅만 존재). 현재 플랜은 결정적 레시피/명시 단계에서 만든다.
- 실시간 메트릭(Prometheus 등) 미연동. 관측은 Trajectory + SSE 이벤트까지다.

---

## 2. Planner Schema (WP-01)

### 2.1 `PlannerRequest` (입력)

| 필드 | 타입 | 기본 | 설명 |
|---|---|---|---|
| `query` | str | `""` | 사용자 요청 |
| `context` | dict | `{}` | `params`, `rules`, `workspace_root`, `workspace_id`, `session_id`, `inputs` 등 |
| `budget` | dict | `{}` | `max_steps`, `max_retries`, `max_estimated_tokens`, `replan_on_failure` |
| `execution_mode` | `auto`\|`direct`\|`workflow` | `auto` | 라우팅 강제 |
| `available_capabilities` | tuple[str] | `()` | 호출자가 위임받은 capability 목록 |

### 2.2 `PlannerDecision` (출력)

```json
{ "route": "workflow", "reason": "workflow_planned",
  "plan": { "plan_id": "plan_3f1c...", "version": 1, "goal": "...", "step_count": 5,
            "steps": ["s1_research", "..."], "capabilities": ["workspace.rag.search", "..."],
            "parallel_groups": {"analysis": ["s2_table", "s3_diff"]},
            "max_steps": 10, "max_retries": 2, "estimated_tokens": 812,
            "replan_on_failure": true } }
```

`reason` 코드: `explicit_direct_mode`, `fast_path_no_capability_required`, `fast_path_simple_query`,
`workflow_planned`, `workflow_capability_signal`, `explicit_plan`.

### 2.3 `PlanStep`

| 필드 | 타입 | 기본 | 비고 |
|---|---|---|---|
| `step_id` | str | 필수 | `^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$`, 플랜 내 유일 |
| `name` | str | `""` | 표시용 |
| `capability` | str | 필수 | 실행 권한 키. **호출자 grant에 없으면 실행 거부** |
| `tool_name` | str? | null | Registry 정규화 이름(없으면 capability로 조회) |
| `skill_name` | str? | null | 지정 시 실행 전 권한 위임 검증 후 본문 로딩 |
| `depends_on` | tuple[str] | `()` | 선행 step id |
| `parallel_group` | str? | null | 같은 그룹은 동시 실행(fan-out), 그룹 내 상호 의존 금지 |
| `input_bindings` | dict | `{}` | §3 바인딩 언어 |
| `output_key` | str? | `step_id` | `$outputs.<key>`로 참조되는 저장 키 |
| `approval_required` | bool | false | true면 승인 게이트에서 정지 |
| `max_retries` | int | 0 | 0~10, 총 시도 = max_retries+1 |
| `timeout_seconds` | float | 30 | 0< t ≤600 |
| `condition` | str? | null | **additive 확장**: 조건부 분기/스킵 (§2.6) |

### 2.4 `ExecutionPlan`

`plan_id`(`^plan_[A-Za-z0-9_\-]{4,80}$`), `goal`, `steps`, `max_steps`, `max_retries`,
`estimated_tokens`, `replan_on_failure`, `version`, `parent_plan_id`, `notes`.

**생성 시 검증**(`validate_plan_dag`) — 위반은 `PlannerError.code`로 노출:

| 코드 | 의미 |
|---|---|
| `max_steps_exceeded` | 단계 수 > 예산 |
| `duplicate_step_id` | step_id 중복 |
| `dangling_dependency` | 존재하지 않는 선행 참조 |
| `cyclic_dependency` | DAG 순환 |
| `parallel_group_has_dependency` | 병렬 그룹 내부 의존 |
| `token_budget_exceeded` | 추정 토큰 > 예산 |
| `no_available_capability` | workflow 모드인데 capability 0개 |

### 2.5 결정적 레시피

1. **문서 파이프라인**: capability 집합이 `DOCUMENT_PIPELINE` 5종을 모두 포함하면 고정 레시피.
   `s1_research` → (`s2_table` ∥ `s3_diff`, `parallel_group="analysis"`) → `s4_deck` → `s5_report`.
   `s5_report`는 `$template`으로 research/table/diff/deck 산출을 보고서 본문으로 합성한다.
2. **단일 체인**: 그 외에는 `CAPABILITY_ORDER` 순서대로 1 capability = 1 step, 순차 체인.
   `workspace.*` capability는 `workspace_id` 기본 바인딩이 자동 주입된다.
3. **명시 단계**: `WorkflowRunRequest.plan_steps`가 있으면 그대로 사용(예산·DAG 검증은 동일).

### 2.6 조건부 분기 · Replanning

- `condition`: `"$outputs.diff.added_count > 0"` 형태의 비교식 또는 단일 참조(truthy). 평가 불가 시
  **스텝을 실행하지 않고 skip**(`condition_false`, `trajectory.metadata.condition_errors` 기록). 코드 실행 없음.
- 재시도: `attempts = max_retries + 1`. `NON_RETRYABLE_CODES`(예: `file_not_found`, `path_escape`,
  `invalid_parameters`, `permission_denied`, `scope_mismatch`, `prompt_injection_detected`)는 즉시 실패 처리.
- Replanning: `plan.replan_on_failure` + `replans < max_replans`(기본 1) + 원인이 `adapter`/`runtime`일 때만.
  - `REPLAN_FALLBACKS`(예: `office.pptx.generate` → `workspace.file.write`)가 있으면 **실패 스텝만 대체**하고
    후속 스텝의 `depends_on`을 대체 스텝으로 재지정, `output_key` 유지.
  - 폴백이 없으면 실패 스텝 **및 그 출력에 의존하는 모든 스텝을 제거**. 남는 스텝이 없으면
    `nothing_left_to_replan` → 런은 실패로 종료하고 **원래 오류 코드를 그대로 보고**한다.
  - 결과: `plan.version` 증가, `parent_plan_id` 연결, `trajectory.replans` 기록, `workflow.plan.created(replan=true)` 발행.

---

## 3. Binding 언어 (`input_bindings`)

| 표기 | 의미 |
|---|---|
| `$request.query` | 요청 질의 |
| `$context.inputs.table_ref` | `request.context` 경로 |
| `$scope.workspace_id` | 실행 스코프(tenant/owner/service/session/conversation/workspace) |
| `$outputs.research.hit_count` | 앞 단계 산출(`output_key`) |
| `$steps.s1_research.hit_count` | step_id 기준 산출 |
| `$rules.report.output_path` | 해석된 유효 규칙(플랫 키 우선, 없으면 중첩 탐색) |
| `{"$ref": "$outputs.research.hits"}` | 객체/리스트 그대로 참조 |
| `{"$template": "...{x}...", "vars": {"x": "$outputs.diff.added_count"}}` | 문자열 포맷 합성 |

리스트 인덱스는 `hits[0]` 형태만 허용한다. 표현식/함수 호출/eval은 **지원하지 않는다**(플랜을 저장·재생·감사 가능하게 유지).
미해결 참조는 `binding_unresolved`로 실패하며, 재시도하지 않는다.

---

## 4. Skill Manifest Schema (WP-03)

```yaml
---
name: report-generation          # ^[a-z0-9][a-z0-9-_]{1,63}$
version: 1.0.0                   # x.y[.z[.w]]
description: Assemble a sourced report from workspace research.
required_capabilities: [workspace.rag.search, workspace.file.write]
references: [report-outline.md]
scope: global                    # global | product | workspace | session
tags: [report, generation]
---
# 본문(instructions) …
```

| 계약 | 내용 |
|---|---|
| 발견(`discover_skills`) | `SkillSummary`만 반환(이름/버전/설명/필요 capability/참조 개수). **본문·참조 미로딩** |
| 로딩(`load_skill`) | 본문 + 참조 materialise, 캐시. 실행 단계에서만 호출 |
| 권한 위임(`authorize_execution`) | `required_capabilities ⊆ caller_capabilities`일 때만 `SkillExecutionGrant` 발급. 부족 시 `SkillPrivilegeError` |
| 실행 강제(`enforce_tool_call`) | grant에 없는 capability 호출은 `capability_not_in_skill_grant` |
| 실패 매핑 | 플랜 단계의 skill 위임 실패는 런 실패 `skill_privilege_denied` (플랜 자체가 잘못됨) |
| 내장 스킬 | `document-summary`, `document-comparison`, `spreadsheet-analysis`, `presentation-generation`, `report-generation`, `workspace-research` |

> **중요**: 스킬은 호출자 권한을 **넓힐 수 없다**. 문서 파이프라인은 각 스텝에 내장 스킬을 지정하므로,
> capability를 위임하지 않은 호출자는 그 스텝에서 실패한다(Acceptance C-2).

---

## 5. Rules Priority Contract (WP-04)

### 5.1 4계층과 권위

`RuleLayer`: `system` > `product` > `workspace` > `session` (권위 순, `LAYER_AUTHORITY`).
동일 키 충돌 시:

1. 상위 권위 레이어가 이긴다(`decision="applied"`, `reason="highest_authority"`).
2. **보호 범주**(`auth`, `security`, `approval`, `data_isolation`)는 하위 레이어가 **완화할 수 없다**.
   완화 시도는 `RuleConflict(blocked=True, reason="protected_rule_weakening_blocked")`로 기록되고 무시된다.
   더 엄격한 값(`is_stricter`: max/limit/budget 계열은 작은 값, min/required 계열은 큰 값)만 `override`로 승격된다.
3. 보호 범주가 아니면 더 구체적인 레이어가 상위 기본값을 정교화(`specific_layer_override`).
4. 값이 동일하면 `unchanged`, 열등하면 `shadowed`.

### 5.2 적용 경로

`RulesEngine.resolve()` → `effective` dict. 런타임은 `$rules.<key>` 바인딩으로 **실행 파라미터에 직접 반영**한다
(예: `report.output_path` 규칙 → `workspace.file.write`의 `path`). 적용 내역은
`trajectory.applied_rules[{key, rule_id, layer, decision, reason}]`에 남고, 차단된 충돌은
`trajectory.metadata.rule_conflicts_blocked`에 남는다.

### 5.3 워크스페이스 규칙 파일

`<root>/.agcore/rules/*.{md,json}`, `<root>/.agcore/rules.{md,json}`, `<root>/rules.{md,json}`.
md 형식은 `- key: value`, `# [priority=10]` 메타를 지원한다. 런타임은 `request.context.workspace_root`
(없으면 `WorkflowRuntime.workspace_root`)를 사용한다.

---

## 6. Hook Event Contract (WP-05)

| 이벤트 | 시점 | 차단 가능 | 기본 정책(등록 필요) |
|---|---|---|---|
| `session_start` | `context_resolve` 시작 | 예(관측용 fail-open 권장) | fail_closed |
| `before_planning` | Planner 호출 전 | 예 | fail_closed |
| `after_planning` | 플랜 확정 후 | 예 | fail_closed |
| `before_tool_call` | 모든 capability 호출 직전 | **예** | fail_closed |
| `after_tool_call` | 호출 성공 직후 | 예(부작용 후이므로 출력은 보존하고 런 실패) | fail_closed |
| `before_file_write` | `workspace.file.write` 직전 | **예 — 실패 시 원본 보호** | fail_closed |
| `after_file_write` | 파일 쓰기 성공 직후 | 예 | fail_closed |
| `on_approval_required` | 승인 게이트 진입 | 아니오(관측) | fail_open |
| `on_error` | 단계/런 실패 | 아니오(관측) | fail_open |
| `workflow_completed` | 모든 단계 완료 후 | **예** (검증 실패 → 런 실패) | fail_closed |
| `session_end` | `report` 단계 | 아니오(관측) | fail_open |

### 6.1 디스패치 규칙

- 런타임은 **플랫폼 주체**이므로 `granted_permission="admin"`으로 디스패치한다(훅은 운영자가 등록한 코드).
- 훅 핸들러는 `dict` payload를 받고, `{"blocked": true}`로 이벤트를 중단하거나 dict 패치를 반환할 수 있다.
- 실패 정책: `FAIL_CLOSED`(기본)는 `HookValidationError`를 올려 **가드 대상 동작을 중단**하고,
  `FAIL_OPEN`은 기록만 남기고 통과한다.
- 셸/커맨드 훅은 등록 자체가 거부된다(`allow_shell_forbidden`, `command_hook_forbidden`).
- 재귀 상한 `max_depth`(기본 4), 이벤트 중복 제거 `event_id` 창(기본 4096).
- fail-closed 실패도 `trajectory.hook_executions`에 `status="failed"`, `failure_policy="fail_closed"`로 남는다
  (dispatch가 raise하는 경로도 레지스트리 히스토리에서 복사).

### 6.2 원본 파일 보호 시퀀스 (Acceptance D)

```
before_tool_call ─> before_file_write ─(fail_closed 실패)─> [어댑터 미호출] ─> on_error ─> failed
```
어댑터 `workspace_file_write`는 호출되지 않으므로 파일 내용/`side_effects` 모두 불변이다.

---

## 7. MCP Integration Contract (WP-06)

### 7.1 등록

`MCPServerConfig(server_id, transport, command_or_url, allowed_tools, timeout_seconds, max_retries, credential_ref, description)`

- `server_id`: `^[a-z0-9][a-z0-9_\-]{0,47}$`, 프로세스 내 유일(중복 시 `MCPRegistrationError`).
- `transport`: `stdio` | `streamable_http`. `streamable_http`는 `http(s)://`만, `stdio`는 URL 금지.
- **자격증명은 참조만**: `credential_ref`가 `CredentialStore`에 없으면 `MCPConfigError("unknown_credential_ref")`.
  `Bearer …`, `sk-…`, `ghp_…` 같은 인라인 시크릿은 `inline_credential_rejected`로 거부.
- `allowed_tools`는 **allowlist**다. 목록에 없는 도구는 발견 단계에서 `not_in_allowlist`로 차단.

### 7.2 발견 → 등록

`discover_tools(server_id)`는 ① 이름 형식 검증 ② allowlist ③ **도구 설명 인젝션 스캔**을 통과한 도구만
`UnifiedToolSpec(namespace="mcp.<server>", capability="mcp.<server>.<tool>", source="mcp")`로 등록한다.
`destructiveHint=true` → `side_effect="destructive"` + `approval_required=true`(런타임 승인 게이트 강제).
`readOnlyHint=true` → `side_effect="read"`, `permission="read"`.

거부 사유 코드: `invalid_tool_name`, `not_in_allowlist`, `suspicious_tool_description`.

### 7.3 호출

- 런타임은 `capability = "mcp.<server>.<tool>"` 스텝을 만나면 미등록 서버에 대해 1회 `connect` + `discover_tools`를 수행한다.
- `allowed_tools`/`registry`/승인 3중 검사를 통과해야 호출된다(`mcp_tool_not_allowlisted`,
  `mcp_tool_not_discovered`, `mcp_user_approval_required`).
- 결과 텍스트는 `PromptInjectionGuard`로 감싸 `<<<UNTRUSTED_DATA …>>>` 블록으로 전달하고,
  Trajectory에는 `mcp_executions[{server_id, tool, status, suspicious_output}]`로 남긴다.
- 자격증명 값은 Trajectory/텔레메트리 어디에도 남지 않는다(`CredentialStore.redact` + Trajectory 마스킹).

---

## 8. Unified Tool Registry 명세 (WP-07)

`UnifiedToolSpec`: `name`, `namespace`, `version`, `description`, `input_schema`, `output_schema`,
`capability`, `permission(read|write|admin)`, `side_effect(none|read|write|external|destructive)`,
`timeout_seconds`, `error_contract`, `approval_required`, `source(builtin|agtools|mcp|skill|downstream)`, `tags`.

| 규칙 | 내용 |
|---|---|
| 정규화 이름 | `namespace.name` (충돌 시 `ToolCollisionError`) |
| capability 소유권 | capability당 구현 1개. 다른 source가 같은 capability를 등록하려면 `supersede=True` 필요(`DuplicateCapabilityError`) |
| 권한 바닥 | `execute(granted_permission=...)`가 spec.permission보다 낮으면 `PermissionError` |
| **정책 (본 작업에서 1건 확장)** | `write`/`destructive` + `permission="read"`는 **금지 유지**. `external` + `read`는 **허용**(읽기 전용 외부 호출: 웹 검색 등). `destructive`는 `approval_required=True` 필수 |
| `is_read_only` | `side_effect ∈ {none, read}` **그리고** `permission="read"`. `external`은 경계를 넘으므로 read-only 아님 |
| 지연 스키마 노출 | `select()/schemas_for()`로 선택 도구만 프롬프트에 노출 |

> **확장 근거**: AGPilot0006 `app/r3_capabilities.py`가 `agtools.web.search`(읽기 전용 웹 검색)를
> `permission="read"` + `side_effect="external"`로 표현해야 했다. 기존 검증은 이 조합을 거부했으므로
> `registry.py`의 `_consistent_policy`만 완화했고, `tests/test_r3_engines.py`의
> `test_write_tool_cannot_declare_read_permission`(write+read 거부)은 그대로 통과한다.
> 대안(권장하지 않음): 웹 검색을 `permission="write"`로 표기 — read 워크플로가 외부 호출 권한을 갖게 되어 의미가 뒤집힌다.

---

## 9. Checkpoint / Resume 계약 (WP-02 + WP-10)

### 9.1 저장 스키마 (`WorkflowCheckpoint`)

| 필드 | 설명 |
|---|---|
| `run_id` | `wfrun_<20hex>` 또는 호출자 지정(중복 불가) |
| `scope` | `tenant_id, owner_id, service_id, session_id, conversation_id, workspace_id` |
| `plan` | `ExecutionPlan.model_dump()` |
| `completed_steps` | 완료 step_id 목록(중복 없음) |
| `step_outputs` | `output_key → 산출` |
| `pending_approval_id` | 승인 대기 시 `apreq_<run_id>_<step_id>` |
| `status` | §1.3 |
| `updated_at` / `created_at` | UTC |
| *(additive)* `plan_version`, `replans`, `failures`, `metadata.request` | 재개·감사용 |

### 9.2 백엔드

| backend | 위치 | 용도 |
|---|---|---|
| `sqlite`(기본) | `AGCORE_R3_CHECKPOINT_DB` 또는 `data/workflow_checkpoints.db` (WAL) | 운영/서비스 |
| `file` | 디렉터리 내 `<run_id>.json` | 파일 기반 배포 |
| `memory` | 프로세스 내부 | 테스트/단명 런 |

Trajectory 스냅샷은 체크포인트 행에 함께 저장된다(가시성 캐시). 재개 시 이 스냅샷에서 복원해
`trajectory.step_records`가 이어지고, `s1_search`처럼 한 번 완료된 단계는 **기록도 1건**으로 유지된다.

### 9.3 접근 재검증 (WP-10)

```
API:  caller(credential) ──authorize_run──▶ checkpoint(소유 tenant/owner/service 대조)  [불일치 → 404]
      │
      └─ run_context(): tenant/owner/service = credential, session/conversation/workspace = 저장값
                        └─ store.load(run_id, context=ctx) ─▶ assert_scope_access  [불일치 → ScopeViolation → 404]
runtime: resume(run_id, ctx) ─▶ store.load(run_id, context=ctx) ─▶ assert_scope_access (동일)
```

- `assert_scope_access(context, checkpoint.scope, require=("tenant_id","owner_id"))`는 저장된 스코프의 **모든 차원**을
  대조한다(deny by default). 즉 같은 tenant라도 owner/session/workspace가 다르면 거부된다.
- 존재 여부를 숨기기 위해 권한 오류는 **404 `workflow_run_not_found`**로 응답한다(존재 추측 차단).
- `is_admin` + `can_access_tenant`인 호출자는 저장 tenant로 컨텍스트를 재구성해 열람할 수 있다(감사 목적, 문서화된 예외).

### 9.4 재개 규칙

| 상황 | 동작 |
|---|---|
| `awaiting_approval` + 승인 토큰 없음 | `ApprovalError("approval_required")` → 403 |
| `awaiting_approval` + 모델 발급 토큰 | `approval_source != "user"` → `model_generated_approval` → 403 |
| `awaiting_approval` + 사용자 토큰 | 서명·스코프·만료 검증 → `approval_id == pending_approval_id` 확인 → 해당 단계만 승인 표시 후 재개 |
| `cancelled` | `workflow_run_cancelled` → 409 |
| `completed` | 저장된 결과 반환(`reason="already_completed"`), 실행 없음 |
| `failed`/`running` | 남은 단계만 재개(완료 단계 skip) |

### 9.5 멱등성

`IdempotencyLedger` 키 = `(scope_hash, step_id, f"{run_id}:{step_id}")`.
- 스텝 완료 시 `begin → complete(결과)`.
- 재개/재시도 시 `lookup().status == "completed"`이면 **외부 부작용을 다시 일으키지 않고** 캐시 결과를 사용한다.
- 따라서 체크포인트(`completed_steps`)와 원장이 2중 방어선을 이룬다(Acceptance B: `side_effects` 길이 1).
- 같은 `run_id` 재사용은 거부(`run_id_conflict`)되므로 원장 키 충돌로 다른 런이 오염되지 않는다.

### 9.6 취소

`cancel(run_id, ctx)` → `cancelled` 체크포인트 + `pending_approval_id` 해제 + `workflow.cancelled` 발행.
진행 중 런은 단계 경계에서 `asyncio.Event`를 확인해 스스로 중단한다(협조적 취소, §1.4).

---

## 10. Trajectory Schema (WP-09)

| 필드 | 타입 | 내용 |
|---|---|---|
| `run_id` | str | 실행 식별자 |
| `plan_summary` | dict | `plan_id, version, parent_plan_id, goal, step_count, steps, capabilities, parallel_groups, max_steps, max_retries, estimated_tokens, replan_on_failure` |
| `step_records` | list[StepRecord] | `step_id, name, capability, status(completed/failed/skipped/replayed/pending), attempt, started_at, ended_at, duration_ms, output_key, error_code, error, replanned_from` |
| `tool_calls` | list[ToolCallRecord] | `step_id, capability, transport(office/registry/mcp), tool_name, attempt, arguments(마스킹), result_summary(요약), status(ok/error/timeout/denied), duration_ms, error_code, error` |
| `skill_selections` | list | `skill, version, reason, loaded, allowed_capabilities` |
| `applied_rules` | list[dict] | `key, rule_id, layer, decision, reason` |
| `hook_executions` | list | `event, hook_id, status, failure_policy, duration_ms, error, reason` |
| `mcp_executions` | list | `server_id, tool, status, duration_ms, error, suspicious_output` |
| `retries` | list | `step_id, capability, attempt, error_code, error, timeout` |
| `replans` | list | `from_plan_id, to_plan_id, version, failed_step_id, error_code, drop_completed, note` |
| `failures` | list | `step_id, capability, code, message, attempts, replanned, source(adapter/hook/planner/scope/approval/runtime/budget), cause_type` |
| `token_usage` | TokenUsage | `prompt/completion/total/model_calls/context_tokens` |
| `execution_latency_ms` | float | 벽시계 실행 시간 |
| `artifacts` | list | `artifact_id, kind(file/pptx/…), path, sha256, bytes, produced_by_step` |
| `status` | str | 최종 상태 |
| `created_at`, `completed_at`, `metadata` | | 부가 정보(route, reason, pending_approval, condition_errors, replan_error, skill_candidates, rule_conflicts_blocked, status_reason) |

### 10.1 직렬화 3형태

| 메서드 | 용도 | 보안 |
|---|---|---|
| `to_dict()` / `to_json()` | 내부 저장·API 응답 | 기록 시점 마스킹: `password/passwd/secret/token/api_key/apikey/authorization/auth_header/credential/private_key/bearer/cookie/session_key/access_key` 키와 `app/tracing/sanitizer.SECRET_VALUE_PATTERNS` 값 → `[redacted]`. 문자열 2 000자, 리스트 5개 상한 |
| `to_telemetry()` | 외부 텔레메트리 반출 | `sanitize_mapping()`(R1-FIX-13 allowlist)로 전면 재살균 |
| `learning_payload()` | 향후 `AGPolicy` 학습 특징 | 자유 텍스트 없이 구조화 특징만(plan/step_outcomes/skills/rules/hook_failures/retry·replan 수/failure_codes/artifacts/token/latency) |

> **RL 학습 자체는 미구현**이다(브리프 명시). `learning_payload()`는 스키마만 제공한다.

---

## 11. REST / SSE API

Base: `/api/v1/agent/workflows` (Nginx 관리자 프록시: `/admin/agcore/api/v1/agent/workflows`).
모든 엔드포인트는 `require_authenticated_caller`를 통과해야 하며 **본문으로 신원을 받지 않는다**.

| 메서드 | 경로 | 설명 | 주요 응답 |
|---|---|---|---|
| POST | `/plan` | 라우팅 결정 + 플랜(실행 없음) | 200 `{route, reason, plan, fast_path}` · 422 `PlannerError` 코드 |
| POST | `/runs` | 런 시작. `stream=true` → SSE | 200 완료/실패, 202 `awaiting_approval` |
| GET | `/runs/{run_id}` | 체크포인트 + Trajectory + 스텝 상태 | 200 · 404 |
| POST | `/runs/{run_id}/resume` | `{approval: <ApprovalToken>}`로 재개 | 200 · 403 · 404 · 409 |
| POST | `/runs/{run_id}/approve` | 사용자 승인 토큰 발급 | 200 `{approval, next}` · 409 |
| POST | `/runs/{run_id}/cancel` | 취소 | 200 `{checkpoint}` · 409 |
| GET | `/tools` | Registry/office/MCP 현황 | 200 |
| GET | `/skills` | Skill 요약(본문 미포함) + 로딩 수 | 200 |
| POST | `/mcp/servers` | MCP 서버 등록(+연결/발견) | 201 · 202(연결 실패) · 400 · 409 · 503 |

### 11.1 오류 봉투

```json
{"detail": {"code": "workflow_run_not_found", "message": "...", "retryable": false, "context": {}}}
```

| HTTP | 코드 |
|---|---|
| 400 | `invalid_scope`, `invalid_run_id`, `invalid_rules`, `invalid_rule_layer`, `mcp_config_invalid` |
| 403 | `approval_required`, `model_generated_approval`, `approval_mismatch`, `invalid_signature`, `expired_approval`, `scope_mismatch` (승인 스코프) |
| 404 | `workflow_run_not_found` (존재/권한 모두 동일 응답) |
| 409 | `run_id_conflict`, `workflow_run_cancelled`, `workflow_run_completed`, `workflow_run_terminal`, `approval_not_required`, `mcp_server_exists` |
| 422 | `max_steps_exceeded`, `token_budget_exceeded`, `cyclic_dependency`, `dangling_dependency`, `duplicate_step_id`, `parallel_group_has_dependency`, `no_available_capability` |
| 503 | `mcp_unavailable` |

### 11.2 `workflow.*` SSE 9종과 payload

`SSEEvent.to_sse()` 형식(`event: <type>` + `data: {run_id, event_id, timestamp, status, ...}`).
`app/schemas/events.py`의 `EventType`에 additive로 등록되어 스키마 검증을 통과한다.

| 이벤트 | data 필드 |
|---|---|
| `workflow.started` | `query, execution_mode, entry` |
| `workflow.plan.created` | `plan{plan_id,version,parent_plan_id,goal,step_count,steps,capabilities,parallel_groups,max_steps,max_retries,estimated_tokens,replan_on_failure}, replan(bool)` |
| `workflow.step.started` | `step_id, capability, name` |
| `workflow.step.completed` | `step_id, capability, output_key, duration_ms, attempt` |
| `workflow.approval.required` | `step_id, capability, approval_id, reason` |
| `workflow.checkpoint.saved` | `checkpoint_status, step_id, completed_steps(개수)` |
| `workflow.completed` | `steps(개수), artifacts(개수), duration_ms` |
| `workflow.failed` | `error{code, message, step_id?, capability?, attempts?, source?}` |
| `workflow.cancelled` | `reason` |

### 11.3 승인 게이트 흐름 (HTTP)

```
1) POST /runs            → 202 {status:"awaiting_approval", pending_approval:{approval_id, step_id, capability}}
2) POST /runs/{id}/approve {"approved_by":"user-1"}
   → 200 {approval:{approval_id, scope_hash, approved_by_user:true, approval_source:"user", signature, expires_at}, next:"…"}
3) POST /runs/{id}/resume {"approval": <위 토큰>}
   → 200 {status:"completed"}
```

`approve`는 **사용자 행위**를 대표하는 엔드포인트이며, `ApprovalAuthority.issue_user_approval`로만 토큰을 만든다.
모델이 만든 토큰(`approved_by_user=false`, `approval_source="model"`)은 서명 검증 이전에 구조적으로 거부된다.

---

## 12. 필수 테스트 Fixture 및 실행 결과

### 12.1 Fixture (`tests/test_r3_workflow_acceptance.py`)

| Fixture/더블 | 목적 |
|---|---|
| `MockOfficeAdapter(documents=...)` + `DOCUMENT_FILES` | 결정적 RAG/xlsx/docx/pptx/write (테이블 JSON, 정책 md, base/target md) |
| `SlowOfficeAdapter` | xlsx/docx 각 0.2s 지연 → 병렬 fan-out 증명 |
| `FlakyOfficeAdapter` | 1회 `transient_backend` 실패 후 성공 → 재시도 |
| `BrokenDeckAdapter` | `template_not_found` → Replanning(폴백) |
| `HangingAdapter` | 1s 지연 + `timeout_seconds=0.2` → 타임아웃 |
| `FakeMCPClient` | MCP 발견/호출/파괴적 도구/인젝션 설명 도구 |
| `RecordingHooks` | 11개 훅 디스패치 순서·횟수 기록 |
| `ctx(**overrides)` | 6차원 `ExecutionContext` |

### 12.2 시나리오 매트릭스

| ID | 시나리오 | 핵심 검증 (테스트 수) |
|---|---|---|
| **A** | 다단계 문서 작성 E2E | 5 capability 순서, 병렬 그룹 실행, 보고서 본문 합성, 산출물 2종, Trajectory 5 tool_calls, SSE 순서 (3) |
| **B** | 중단 Checkpoint 재개 | 완료 단계/부작용 **0회 중복**, 모델 토큰 거부, SQLite 재오픈, 멱등 원장, 스텝 1회 기록 (4) |
| **C** | Workspace Skill + Rules 보고서 | `.agcore/rules/report.md` → `reports/q4-review.md` 경로 반영, 스킬 로딩·권한 위임, 권한 확장 시도 실패 (2) |
| **D** | 파일 쓰기 전후 Validation Hook | fail_closed 시 원본 불변·어댑터 미호출, fail_open 통과, 11개 훅 디스패치 (3) |
| **E** | MCP 등록→발견→통합 실행 | allowlist 차단, `mcp_executions`, 파괴적 도구 승인 대기, 자격증명 참조 검증, 설명 인젝션 격리 (4) |
| **F** | 재시도/Replanning/실패 원인 | 1회 재시도 성공, 폴백 재계획, 복구 불가 시 `file_not_found` 원인 보고, 타임아웃 상한 (4) |
| **G** | 격리 | 타 tenant/owner 읽기·재개 차단, 타 workspace 스텝 차단, 미위임 capability 거부, 시크릿 마스킹, run_id 재사용 거부 (6) |
| **H** | 일반 Chat Fast-path | 모델/Skill/그래프 **0건**, `direct` 강제, `auto` 신호 없음, 런 실행 시 도구 0건 (4) |
| **API** | REST + SSE 스모크 | `/plan`, `/runs`(+stream), `/runs/{id}`, approve→resume, cancel, `/tools`, `/skills`, `/mcp/servers`, 9종 이벤트 스키마 (10) |

### 12.3 실행 결과 (2026-11-28, `/workspace/.venv-r2canvas/bin/python -m pytest`)

| 명령 | 결과 |
|---|---|
| `pytest tests/test_r3_engines.py -q` | **116 passed** |
| `pytest tests/test_r3_workflow_acceptance.py -q` | **40 passed** |
| `pytest tests/test_r3_engines.py tests/test_r3_workflow_acceptance.py -v` | **156 passed** |
| `pytest tests -q` (전체) | **580 passed, 1 failed** |
| R2 Canvas 주요 스위트 7종 | **110 passed** |

- 전체 1건 실패는 **선행 커밋 `552df4b`에서 이미 실패하던**
  `tests/test_r1_2_final_addendum.py::test_add_02_durable_analysis_real_orchestrator_create_resume_and_no_legacy_fallback`
  (`app/runtime/tasks/bootstrap.py:41` `_DummyNoop` has no attribute `create`)이다.
  `git archive HEAD`로 만든 클린 트리에서도 동일하게 실패함을 확인해 **본 작업과 무관**함을 검증했다.

---

## 13. R2.1 통합 요구사항

### 13.1 어댑터 교체

| 항목 | Mock (기본) | R2.1 Runtime |
|---|---|---|
| 선택 | `AGCORE_R3_OFFICE_ADAPTER=mock`(기본) | `AGCORE_R3_OFFICE_ADAPTER=runtime` + `AGCORE_AGTOOLS_BASE_URL` |
| 클래스 | `MockOfficeAdapter` | `RuntimeOfficeAdapter` |
| 운영 환경 | `assert_adapter_allowed`가 **production에서 Mock 금지** | 허용 |
| 실패 시 | - | 어댑터 미구성 시 `None` → capability 스텝이 `unknown_capability`로 명확히 실패(가짜 데이터 금지) |

`WorkflowService`는 `AGCORE_R3_OFFICE_ADAPTER`로 어댑터를 만들고, `r3` 서비스는
`build_workflow_stack(...)`의 registry/skills/hooks/mcp/approvals/ledger를 그대로 재사용한다.

### 13.2 capability ↔ AGTools 라우트 매핑 (AGPilot0006 `98113bc`, `app/r3_capabilities.py`)

- 19개 실제 라우트 매핑이 `AGPilot0006`에 확정되어 있다. 대표: `workspace.rag.search` → `agtools.document.search`.
- `office.*` 4종(`office.xlsx.analyze`, `office.docx.compare`, `office.pptx.generate`, `workspace.file.write`)은
  **Mock 담당**으로 정렬되어 있다(R2.1 실 어댑터 연결 전까지는 Mock으로 계약 검증).
- 본 런타임은 `OfficeCapabilityAdapter.invoke(capability, params)` 한 지점에서만 어댑터를 호출하므로,
  라우트 매핑이 확정되면 어댑터 내부 경로만 교체하면 된다(플랜/스텝 스키마 무변경).

### 13.3 `read + external` 표기 제약 (해소)

- AGPilot0006에서 `UnifiedToolSpec(permission="read", side_effect="external")` 조합이 거부되는 제약이 확인되었다
  (읽기 전용 웹 검색 `agtools.web.search`). 본 저장소는 §8대로 **해당 조합만 허용**하도록 검증을 완화했다.
- 남은 정렬 항목: AGPilot0006이 동일 규칙(또는 `permission="write"` 표기 유지)을 채택하는지 확인 필요.
  본 저장소 기준으로는 `external+read` 채택을 권장한다(웹 검색을 write 권한 없이 호출 가능).

### 13.4 GATEWAY 계약 (AGPilot0010 `e317130`, `docs/r3/GATEWAY_R3_CONTRACT.md`)

- 게이트웨이는 `workflow.*` 이벤트를 **가공 없이 통과**시키고 `Cache-Control: no-store`,
  `X-Accel-Buffering: no`를 유지해야 한다(SSE 버퍼링 방지).
- `POST /runs` 응답의 `202 + awaiting_approval`을 성공으로 취급하고, `pending_approval.approval_id`를
  프런트 승인 UI로 전달해야 한다.
- 게이트웨이 단계에서 요청 본문의 `capabilities`를 임의로 확장하지 말 것(권한 위임은 AGCore 자격증명이 결정).

---

## 14. Codex 통합 및 예상 충돌 목록

### 14.1 신규 파일 — 충돌 없음

`app/workflow/planner.py`, `checkpoint.py`, `trajectory.py`, `runtime.py`, `app/api/workflow.py`,
`tests/test_r3_workflow_acceptance.py`, `docs/r3/WORKFLOW_EXECUTION_CONTRACT.md`.

### 14.2 수정 파일 — 충돌 가능 지점과 해소

| 파일 | 변경 | 충돌 위험 | 해소 |
|---|---|---|---|
| `app/schemas/events.py` | `EventType` Literal에 9줄 추가 | Codex가 같은 Literal을 편집하면 hunk 충돌 | Literal 끝에 블록 단위로 추가되어 있어 **append-only 병합**으로 해결 |
| `app/main.py` | import 1줄 + `include_router` 1줄 | 라우터 등록 순서 변경과 충돌 | `canvas_router` 바로 뒤에 삽입. 순서 무관(경로 prefix 상이) |
| `app/workflow/__init__.py` | export 4블록 추가(총 56줄) | 선행 엔진 export와 같은 파일 | 기존 `__all__` 항목 무변경, 뒤에 블록 추가 |
| `app/workflow/registry.py` | `_consistent_policy` 조건 1건, `is_read_only` 주석 | 정책 변경은 의미 충돌 가능 | §8에 근거·대안·테스트 명시. `write+read` 거부는 유지 |
| `data/runtime_config.json` | 테스트 실행 중 생성된 `compaction_policy` | 런타임 설정 파일 | **커밋에서 제외**(작업트리 정리 시 HEAD로 복원) |

### 14.3 인터페이스 고정점 (Codex/게이트웨이가 의존해도 되는 것)

- `WORKFLOW_EVENT_TYPES` 9종 문자열과 §11.2 payload 필드명
- `PlannerDecision.route/reason/plan`, `ExecutionPlan.summary()` 필드
- `WorkflowRunResult` 필드(`run_id, status, route, reason, plan_id, plan_version, steps, answer, artifacts, failures, pending_approval, error, token_usage, duration_ms, trajectory`)
- 오류 봉투 `{detail:{code,message,retryable,context}}`
- `pending_approval.approval_id` ↔ `ApprovalToken.approval_id` 일치 규칙(`apreq_<run_id>_<step_id>`)

### 14.4 크로스 레포 정렬 완료 항목 (전달받은 선행 결과)

| 저장소 | 브랜치 / 커밋 | 정렬 내용 | 본 저장소 반영 |
|---|---|---|---|
| **AGPilot0006** | `feat/r3-workflow-extensibility` @ `98113bc` | `app/r3_capabilities.py` 라우트 19종 매핑(`workspace.rag.search` → `agtools.document.search`), `office.*` 4종은 Mock 담당, `read+external` 표기 제약 확인 | §13.2 / §13.3, `registry.py` 정책 완화 + `test_read_only_external_tool_spec_is_allowed` |
| **AGPilot0010** | `feat/r3-workflow-extensibility` @ `e317130` | `docs/r3/GATEWAY_R3_CONTRACT.md` 추가 | §13.4 (게이트웨이 통과·버퍼링·202 처리 요구) |
| **AGPilot0011** | `feat/r3-workflow-extensibility` @ `3d63150` | `hd2ai-shared/workflow-contract.ts`에 `workflow.*` SSE 9종 + `HumanApprovalGatePayload` 타입 추가 | §11.2 payload 표를 정본으로 대조 |

> **확인 필요(정직한 미확인 항목)**: `hd2ai-shared/workflow-contract.ts`의 실제 필드명(snake_case/camelCase)과
> `HumanApprovalGatePayload` 구성은 본 저장소에서 직접 확인하지 않았다. §11.2 표의 snake_case 이름을 기준으로
> 게이트웨이에서 camelCase 매핑해야 하며, 타입 정의와 1:1 대조가 남아 있다.
> `GATEWAY_R3_CONTRACT.md`의 실제 조항 번호도 대조가 필요하다(요구사항 수준만 반영).

---

## 15. 운영 파라미터 기본값

| 파라미터 | 기본 | 위치 |
|---|---|---|
| `max_steps` | 10 (요청/예산으로 하향 가능) | `Planner`, `WorkflowRuntime` |
| `max_retries` | 2 (스텝별 `max_retries`가 우선) | 동일 |
| `max_replans` | 1 | 동일 |
| `max_tool_calls` | 24 / 런 | `ContextBudgetManager` |
| `max_context_tokens` | 12 000 | 동일 |
| 승인 토큰 TTL | 300s | `ApprovalAuthority(default_ttl_seconds=300)` |
| 실행 Ledger | SQLite `data/workflow_ledger.db` (`memory`=테스트) | `ExecutionLedger` (§17.2) |
| 실행권 lease | 900s | `RunExecutionGuard` / `checkpoint.claim_run` |
| MCP tool 정책 | API 등록 시 `policy_mode="strict"` | `app/api/workflow.py` (§17.7) |
| 훅 타임아웃 | 5s (훅별 0~120s) | `HookDefinition` |
| MCP 타임아웃/재시도 | 15s / 2 | `MCPServerConfig` |

---

## 16. 남은 작업 (R3 후속) — §17에서 대부분 해소

> §17(FIX-01~08)에서 1·3·4·5 항목이 구현되었다. 현행 미완 목록은 §17.11을 정본으로 한다.

1. **LLM 자동 플래닝**: ~~`Planner(model=...)` 훅만 존재~~ → `LLMPlannerAdapter` + `Planner.aplan` 구현(§17.5).
2. **AGPolicy 학습 파이프라인**: `learning_payload()` 소비자(배치 러너/보상 정의) 미구현.
3. **R2.1 실 어댑터**: `RuntimeOfficeAdapter` 엔드포인트 확정(AGPilot0006 19종 매핑 대조) + production 전환.
4. **admin cross-tenant 열람 정책**: 현재 `is_admin + can_access_tenant` 예외만 존재. 감사 로그 요구사항 확정 필요.
5. **취소 강화**: 도구 호출 중 즉시 중단(현재는 협조적), 취소와 최종 저장 간 경합 정리.
6. **텔레메트리 연동**: Trajectory → 기존 tracing store/Prometheus 브리지.
7. **`hd2ai-shared` 타입 1:1 대조**: §11.2 ↔ `workflow-contract.ts`.
8. **선행 회귀 1건**: `test_add_02_durable_analysis_real_orchestrator_create_resume_and_no_legacy_fallback`
   (`552df4b`부터 실패, `bootstrap.py:41`) — R3 범위 밖이지만 별도 수정 필요.

---

# 17. Runtime Integration & Safety Hardening (WO-R3-PREDEV-FIX-01)

> **본 작업**: FIX-01~08 · **기준 HEAD**: `854afbc` → 본 WO 커밋
> **불변 조건**: 기존 156건 R3 PASS 유지, 기존 구현 전면 재작성 없음, 신규 경쟁 Runtime 없음,
> R2.1(`app/runtime/langgraph_r1.py`, `app/workspace/*`, `app/canvas/*`) 무수정.
> 아래 계약은 **§1~§16을 대체하지 않고 좁힌다**. 상충 시 본 장이 우선한다.

## 17.0 신규/변경 파일

| 파일 | 성격 | 내용 |
|---|---|---|
| `app/workflow/scope.py` | 신규 | FIX-01 `ExecutionScopeAuthority`, `ScopeEvidence`, `R2WorkspaceResolver`, `ToolAccessPolicy` |
| `app/workflow/ledger.py` | 신규 | FIX-02 `ExecutionLedger`(SQLite/memory), `StepLedgerRecord`, `RunExecutionGuard` |
| `app/workflow/transport.py` | 신규 | FIX-03 `StdioMCPClient`, `StreamableHTTPMCPClient`, JSON-RPC 세션/에러 |
| `app/workflow/isolation.py` | 신규 | FIX-07 `validate_endpoint`, `validate_command`, `MCPServerAccess`, `require_mcp_admin`, `mask_endpoint` |
| `app/workflow/omni.py` | 신규 | FIX-04 `OmniRuntimeBridge` (workflow를 Omni의 capability로) |
| `app/workflow/planner.py` | 수정 | FIX-05 `LLMPlannerAdapter`, `Planner.route()/aplan()` |
| `app/workflow/safety.py` | 수정 | FIX-06 `ApprovalBinding`, `approval_args_hash`, 토큰 바인딩·nonce 소비 |
| `app/workflow/checkpoint.py` | 수정 | FIX-02 `recovery_required` 상태, `claim_run`/`release_run`, `compare_and_set_status` |
| `app/workflow/runtime.py` | 수정 | Ledger claim, recovery hold, cancel race, approval binding, tool policy, office scope |
| `app/workflow/mcp.py` | 수정 | 실 transport 기본화, `tool_policies`/`policy_mode`/scope/isolation |
| `app/workflow/office_adapter.py` | 수정 | FIX-08 `AdapterCallScope`, `availability()`, AGTools 제공 매트릭스 |
| `app/workflow/__init__.py` | 수정 | 신규 심볼 export, `build_workflow_stack(ledger_*, gateway, enable_llm_planner)` |
| `app/api/workflow.py` | 수정 | scope authority 적용, admin MCP 관리, `/recovery`, approver 정본화, availability 노출 |
| `app/api/agent.py` | 수정 | FIX-04 workflow 진입·wfrun 조회·공통 세션 훅 |
| `app/schemas/agent.py` | 수정 | `execution_mode="workflow"`, `capabilities`, `workflow` (additive) |
| `tests/test_r3_fix01_hardening.py` | 신규 | FIX-01~08 필수 테스트 57건 |
| `tests/fixtures/mcp_stdio_server.py` · `mcp_http_server.py` | 신규 | 실제 로컬 MCP 서버(stdio/streamable-http) |

## 17.1 FIX-01 실행 스코프 (P0)

**권한 정본은 자격증명과 서버측 바인딩뿐이다.**

| 입력 | 처리 |
|---|---|
| Body `tenant_id`/`owner_id`/`role`/`scope`/`is_admin`/`authenticated`/`auth_source`/`allowed_*` | **거부** — `403 body_scope_overrides_forbidden` (값 비교 없음: 정본으로 신뢰하지 않는다) |
| Body `conversation_id`/`workspace_id`/`session_id` | `ExecutionScopeAuthority`가 **서버측 바인딩으로 재해석** |
| tenant/owner/service | `require_authenticated_caller`의 `ExecutionScope` |

`R2WorkspaceResolver`의 규칙:

1. 대화가 서버측에서 워크스페이스에 바인딩되어 있고 Body가 다른 `workspace_id`를 주장하면
   `conversation_workspace_mismatch`(403).
2. Body가 워크스페이스를 비우고 바인딩이 있으면 **바인딩 값 채택**(Body가 아니라 서버가 정한다).
3. 워크스페이스 엔진이 켜져 있으면 `WorkspaceManager.ensure_open(workspace_id, scope)`로 소유권·오픈 상태를
   확인하고 서비스 불일치/미존재는 `workspace_not_accessible`(403).
4. 워크스페이스 엔진이 꺼져 있으면(레지스트리 없음) `workspace_verified=False`로 기록하고,
   **워크스페이스/캔버스 도구는 실행하지 않는다**(§18.2 — FIX-02에서 "기록만 하고 통과"를 폐기).
5. R2 세션 바인딩은 불변이다(FIX-02 §18.1): 일반 chat(`workspace_id=None`)으로 등록된 대화에
   `workspace_id`를 붙이면 `conversation_workspace_unbound`(403), 다른 워크스페이스로 바꾸면
   `conversation_workspace_mismatch`(403).

**Resume 재검증**: `WorkflowService.run_context()`는 저장된 스코프를 현재 자격증명·현재 바인딩으로
`revalidate()`한다. 워크스페이스 권한이 회수되었거나 대화 바인딩이 사라졌으면 `404 workflow_run_not_found`
(존재 여부를 노출하지 않는 기존 규칙 유지)로 차단하고 어떤 단계도 실행하지 않는다.

**Tool 권한 정책**: registry 기반 capability는 실행 직전 `ToolAccessPolicy`가
`app/tools/policy.py`(`is_tool_allowed(qualified_name, service_id)`)로 서비스 허용 여부를 확인한다.
거부 시 `tool_not_permitted_for_service`로 실패하며 handler는 호출되지 않는다(office/MCP 어댑터는 각자의
스코프 규칙을 따른다).

## 17.2 FIX-02 멱등성·동시성 (P0)

### 실행 Ledger (`app/workflow/ledger.py`)

기본 백엔드 SQLite(`data/workflow_ledger.db`, `AGCORE_R3_LEDGER_DB` 재정의, 테스트는 `memory`).
키는 `(run_id, step_id, idempotency_key, scope_key)`이며 `scope_key = ExecutionContext.scope_hash()`다.

| 기존 상태 | `claim()` 결과 | 실행 여부 |
|---|---|---|
| 없음 | `claimed` | 실행 |
| `claimed` (동일 토큰) | `claimed` | 재진입 허용 |
| `claimed` (다른 토큰, lease 유효) | `in_flight` | **차단** (`step_in_flight` 실패) |
| `claimed` (lease 만료) | `recovery_required` (`lease_expired`) | **자동 재실행 금지** (FIX-02 §18.3) |
| `succeeded` | `replay` (+결과) | **재실행 없이 결과 재사용** |
| `failed` | `claimed` | 재시도 허용 |
| `uncertain` | `recovery_required` | **자동 재실행 금지** |

`write`/`external`/`destructive` side effect 단계만 claim 대상이며, 성공 시 `succeed`, 명확한 실패 시
`fail`, 결과 불명(`tool_timeout`, `mcp_timeout`, `mcp_http_unavailable`, `transport_error`,
`upstream_unavailable`, `timeout`, `mcp_stream_closed`)이면 `mark_uncertain` 후 실행 전체를
`recovery_required`로 전환한다.

### `recovery_required`

- 상태: `pending → running → (recovery_required) → running | failed | cancelled`
- `resume`은 **거부**한다(`409 recovery_required`).
- `POST /agent/workflows/runs/{run_id}/recovery` + `{action}`:
  - `retry`: 관리자가 "부작용이 발생하지 않았다"고 확인 → uncertain 기록을 `failed`로 내려 재시도 허용,
    상태를 `running`(승인 대기 중이면 `awaiting_approval`)으로 되돌린다.
  - `abandon`: 모호성을 수용 → `failed` (부작용을 다시 실행하지 않는다).
- 응답 `WorkflowRunResult.recovery = {step_id, capability, reason, ledger_status, failure_code, attempts}`.

### 실행권(Lease)

- `RunExecutionGuard`(프로세스 내) + `WorkflowCheckpointStore.claim_run/release_run`(SQLite 원자적).
- 동일 `run_id`의 동시 `start`/`resume`은 한쪽만 실행되고 다른 쪽은 `409 run_in_progress`.

### 취소/완료 경합

- `cancel()`은 `compare_and_set_status(expected=(pending, running, awaiting_approval, recovery_required))`.
- `save_checkpoint()`는 저장된 상태가 `cancelled`이면 완료/running으로 덮어쓰지 않는다(**취소 우선**).
- `report()`는 최종 저장 후 `cancelled`를 재확인하고 `workflow.cancelled`만 발행한다.
- 이미 `completed`인 run의 취소는 `409 workflow_run_completed`.

## 17.3 FIX-03 실제 MCP Transport (P1)

`app/workflow/transport.py` — `mcp` SDK 없이 JSON-RPC 2.0을 직접 구현한다.

### stdio
- `asyncio.create_subprocess_exec`(shlex 분해) → stdin/stdout newline-delimited JSON-RPC.
- 순서: `initialize` → `notifications/initialized` → `tools/list` → `tools/call` / `resources/*` / `prompts/*`.
- id 불일치(서버 알림·지연 응답)는 무시하고 계속 읽는다.
- 종료: stdin close → `terminate()` → 3초 내 미종료 시 `kill()`, stderr는 bounded deque로 소비.

### Streamable HTTP
- `httpx.AsyncClient` POST JSON-RPC, `Accept: application/json, text/event-stream`.
- 응답이 `text/event-stream`이면 `data:` 프레임을 파싱해 id 일치 결과를 사용.
- `initialize` 응답의 `Mcp-Session-Id`를 저장하고 이후 모든 요청에 `mcp-session-id` +
  `mcp-protocol-version` 헤더로 전송. 종료 시 `DELETE` 후 클라이언트 close.

### 오류·격리
- `MCPTransportError`(code) / `MCPTransportTimeout`(=`mcp_timeout`, 결과 불명) — 실행 Ledger의
  uncertain 판정과 직접 연결된다.
- Mock/가짜 client는 `unavailable_client_factory`(테스트 전용)와 주입된 `client_factory`로만 사용한다.
  `default_client_factory`는 항상 실제 transport를 만든다.

## 17.4 FIX-04 Omni Runtime 통합 (P1)

- `POST /api/v1/agent/runs` + `execution_mode="workflow"` → `OmniRuntimeBridge.start_from_agent_request`
  → **동일한** R3 런타임(동일 registry/skills/rules/hooks/mcp)에서 실행. 경쟁 Runtime 없음.
- 요청 추가 필드(additive): `capabilities: string[]`(필수, 없으면 `422 workflow_capabilities_required`),
  `workflow: object`(`workspace_id`, `conversation_id`, `params`, `plan_steps`, `budget` 등).
- 응답: `{run_id, agent_id, status, executor:"workflow", workflow_status, workflow:{...}}`,
  상태 매핑 `awaiting_approval→paused`, `recovery_required→needs_input`.
- 조회: `GET /api/v1/agent/runs/{wfrun_*}` (스코프·바인딩 재검증 후 `AgentRunResponse`).
- 일반 Omni 경로도 공통 훅을 쓴다: `session_start`를 공유 `HookRegistry`로 fail-open 디스패치.
  R3가 배선되지 않은 프로세스에서는 bridge가 `None`이라 아무 것도 생성하지 않는다(기존 채팅 경로 불변).
- `GET /agent/agents`는 `capabilities: ["workflow.run"]`을 함께 광고한다.

## 17.5 FIX-05 LLM Planner (P1)

- `Planner.route(request)` — 모델 호출 없이 `direct_chat`/`workflow`를 먼저 결정한다(**fast-path 구조 보장**).
- `Planner.aplan(request)` — workflow 라우트에서만 `LLMPlannerAdapter`를 호출하고 `model_calls += 1`.
  `direct_chat`은 gateway를 호출하지 않는다(테스트로 gateway 호출 0건 검증).
- `LLMPlannerAdapter`: capability 카탈로그(+`input_schema`·side_effect·approval)와 플랜 JSON Schema를
  프롬프트로 전달, `response_format={"type":"json_object"}`.
- 모델 출력 검증(결정적 Planner와 동일 기준): capability 화이트리스트(`llm_plan_capability_denied`),
  단계 수(`llm_plan_over_budget`), DAG/사이클(`llm_plan_invalid_dag`), 토큰 예산(`llm_plan_token_budget`).
  하나라도 위반하면 **결정적 Planner로 폴백**하고 `last_plan_source="deterministic_fallback"`,
  `last_llm_error={code, detail}`을 남긴다.
- 플래너 프롬프트에는 `token|secret|password|api_key|authorization|credential` 키를 제거한 컨텍스트만 전달.
- 활성화: `AGCORE_R3_LLM_PLANNER=on`(+ 기본 `app.gateway.client.gateway_client`) 또는
  `build_workflow_stack(gateway=..., enable_llm_planner=True)`.

## 17.6 FIX-06 승인 보안 (P1)

`ApprovalToken`에 다음 필드가 추가되고 **HMAC 서명 대상**(`canonical_payload`)에 포함된다:
`run_id, step_id, capability, target, args_hash`.

- `args_hash = approval_args_hash(resolved_params)` (정렬 JSON의 sha256) — 일시정지 시점의 확정 인자.
- `verify_user_approval(context, token, expected=ApprovalBinding(...))`:
  - 바인딩을 가진 토큰은 `expected` 없이 검증 불가(`approval_binding_required`).
  - 필드 불일치 `approval_binding_mismatch`(어느 필드인지 detail에 표기).
  - 서명 위조 `invalid_signature`, 만료 `expired_approval`, 모델 발급 `model_generated_approval`.
  - 성공 시 nonce 소비 → 같은 승인 재사용은 `approval_replayed`.
- `POST /approve`의 승인자는 **인증된 사용자**(`scope.owner_id`)이며 Body의 `approved_by`는 무시된다
  (응답 `approved_by_source="authenticated_scope"`). `role ∈ {service, tool, ai, assistant, automation, system, guest}`
  는 `403 approval_requires_user_principal`.
- `pending_approval` 응답에 `target`/`args_hash`가 포함되고, `approve`가 발급한 토큰이 그 값에 묶인다.
- 기존 상위 승인 정책(`app/canvas/approval.py`)은 그대로 유지되며 본 경로는 이를 우회하지 않는다.

## 17.7 FIX-07 MCP·도구 격리 (P1)

| 경계 | 규칙 |
|---|---|
| 관리 권한 | `require_mcp_admin` — `role ∈ {admin, admiral}`. 예외는 **비운영 환경의 `dev_local`(로컬 운영자 자격)** 뿐이며 `credential_scope`/`trusted_proxy`는 항상 admin 역할 필요. `POST/DELETE /mcp/servers`에 적용 |
| 소유 범위 | `MCPServerConfig(tenant_id, owner_id, service_id, shared)`. `servers(context)`/`describe(context)`는 보이는 것만, `call_tool`은 `mcp_server_not_accessible`로 차단 |
| 자격증명 | `credential_ref`만 보관, `describe()`는 `mask_endpoint`(userinfo·`token|key|secret|password|sig=` 값 마스킹) |
| Endpoint | `http`/`https`만, loopback/사설/링크로컬/메타데이터 IP 차단, `allowed_hosts` 옵션, `allow_private_network` 명시 시 예외 |
| 명령 | 신뢰 실행기 allowlist(`python`, `node`, `uvx` …) + 셸 메타문자(`; & | \` $ < > \`) 금지 |
| Annotation | **서버 정책이 정본**. `tool_policies`가 선언되면 annotation과 무관하게 그 값 사용. `policy_mode="strict"`(API 기본)에서 미선언 도구는 `external`/`write`/`approval_required=True`. `policy_mode="advisory"`(엔진 직접 배선, 하위호환)만 annotation을 참조하며 `tags=("policy_source:annotation",)`로 표시. annotation으로 admin 권한·destructive 완화는 불가 |

## 17.8 FIX-08 R2.1 Adapter 계약 (P1)

AGPilot0006 `98113bc`의 `SHARED_CAPABILITY_INTERFACE`와 동기화했다.

| capability | R2.1 상태 | R3 처리 |
|---|---|---|
| `workspace.rag.search` | provided (`document.search`) | `RuntimeOfficeAdapter` 호출 (`/api/v1/search`) |
| `office.xlsx.analyze` | not_provided | `availability().status="unavailable"` → 실행 시 `capability_unavailable` (Mock 결과 대체 금지) |
| `office.docx.compare` | not_provided | 동일 |
| `office.pptx.generate` | not_provided | 동일 |
| `workspace.file.write` | not_provided | 동일 |

- `AGTOOLS_PROVIDED_CAPABILITIES = {"workspace.rag.search"}` (테스트로 고정).
- 스코프/인증 전달: `AdapterCallScope(tenant_id, owner_id, service_id, access_token)` →
  `X-HD2Lab-Tenant` / `X-HD2Lab-User` / `X-HD2Lab-Service` / `Authorization: Bearer <token>`.
  토큰은 `token_provider`(callable)로만 주입되며 `repr`/trajectory/로그에 남지 않는다.
  `X-Access-Scope: admin`은 R3가 스스로 만들지 않는다(호출 주체 스코프 그대로 전달).
- `/tools` 응답에 `office_availability` 추가, `WorkflowRuntime`은 office 호출 전 `availability`를 확인한다.
- Production에서 Mock 어댑터는 `unavailable`(`mock_adapter_forbidden_in_production`).
- R2.1 저장소는 읽기만 했다(수정 없음).

## 17.9 API 계약 변경 요약

| Method | Path | 변경 |
|---|---|---|
| POST | `/agent/workflows/runs` | `recovery_required`는 `202`, Body 권한 필드/바인딩 위반은 `403`, 동시 실행은 `409 run_in_progress` |
| POST | `/agent/workflows/runs/{id}/approve` | 승인자=인증 주체, 토큰이 run/step/capability/args에 바인딩 |
| POST | `/agent/workflows/runs/{id}/resume` | 바인딩 불일치 `403`, recovery hold `409 recovery_required` |
| POST | `/agent/workflows/runs/{id}/recovery` | **신규** `{action: retry|abandon}` |
| GET | `/agent/workflows/tools` | `office_availability`, 스코프 필터된 `mcp` |
| GET/POST/DELETE | `/agent/workflows/mcp/servers[/{id}]` | GET 신규(스코프 필터), POST/DELETE 관리자 전용, `tool_policies`/`policy_mode`/`allowed_hosts`/`command_allowlist` 추가 |
| POST | `/agent/runs` | `execution_mode="workflow"` → R3 실행, `capabilities`/`workflow` 필드 추가 |
| GET | `/agent/runs/{wfrun_*}` | R3 런을 `AgentRunResponse`로 조회 |

오류 봉투(`{detail:{code,message,retryable,context}}`)와 `workflow.*` SSE 9종은 **변경 없음**.
`recovery_required`는 새 이벤트를 만들지 않고 `workflow.checkpoint.saved`의 `checkpoint_status`와
`WorkflowRunResult.status/recovery`로 노출한다(게이트웨이 계약 §13.4와 호환).

## 17.10 검증 증빙

```
$ /workspace/.venv-r2canvas/bin/python -m pytest tests/test_r3_engines.py tests/test_r3_workflow_acceptance.py -q
156 passed

$ /workspace/.venv-r2canvas/bin/python -m pytest tests/test_r3_fix01_hardening.py -q
57 passed

$ /workspace/.venv-r2canvas/bin/python -m pytest -q
636 passed, 1 failed
# 유일한 실패: test_r1_2_final_addendum.py::test_add_02_durable_analysis_real_orchestrator_create_resume_and_no_legacy_fallback
#  → 552df4b부터 존재하던 선행 결함(bootstrap.py:41 `_DummyNoop.create`), R3 범위 밖
```

시나리오 ↔ 테스트 클래스:

| Acceptance | 테스트 |
|---|---|
| 1. 권한 없는 Workspace/Session 차단 | `TestFix01ExecutionScope` (5) + `TestFix01ToolPolicyIntegration` (2) |
| 2. 동시 Resume/장애 복구 중복 방지 | `TestFix02IdempotencyAndConcurrency` (9) |
| 3. 실제 로컬 stdio/HTTP MCP 연결·호출 | `TestFix03RealMcpTransport` (5) |
| 4. 기존 Omni Agent에서 Workflow 진입 + 공통 훅 | `TestFix04OmniIntegration` (5) |
| 5. LLM Planner 구조화 DAG / 일반 Chat 무호출 | `TestFix05LlmPlanner` (7) |
| 6. 승인 토큰 바인딩·1회성·승인자 정본 | `TestFix06ApprovalSecurity` (8) |
| 7. MCP 격리·SSRF·정책 우선 | `TestFix07McpToolIsolation` (7) |
| 8. R2.1 Adapter `unavailable`/스코프 전달 | `TestFix08R21AdapterContract` (5) |
| 기존 R2 보존 | `TestR2Preservation` (3) |

## 17.11 남은 통합 항목 (정직한 미완)

1. **R2.1 실 라우트 개통**: `office.*` 4종은 여전히 `unavailable`이다. AGPilot0006이 parser/writer
   엔드포인트를 제공하면 `RuntimeOfficeAdapter.ENDPOINTS`와 `provided_capabilities`만 갱신하면 된다.
2. **`workspace.rag.search` 실 스코프**: AGTools는 문서 단위 검색만 제공하므로 워크스페이스 단위 RAG는
   여전히 Mock 또는 별도 서비스가 담당한다.
3. **승인 UI 연동**: `pending_approval.target/args_hash`를 프런트 승인 화면에 표시하는 작업은
   AGPilot0011 소관이다(본 저장소는 계약만 고정).
4. **다중 프로세스 fan-out**: 실행권은 SQLite lease로 막지만, 실제 다중 워커 큐/디스패처는 범위 밖이다.
5. **감사 로그**: recovery retry/abandon 결정은 checkpoint metadata에 기록되나, 별도 감사 저장소 연동은 미구현.

---

# 18. Final Safety Closure (WO-R3-PREDEV-FIX-02)

> **본 작업**: FIX-02 P0 4건 + P1 5건 교정 · **기준 HEAD**: `d0e7b54` → 본 WO 커밋
> **불변 조건**: 기존 R3 213건 PASS 유지, R2.1 브랜치·런타임 무수정, 운영 배포·`main` 병합 없음,
> 기존 Runtime 전면 재작성 없음. 아래 계약은 §17을 **대체하지 않고 좁힌다**(상충 시 §18 우선).
> **검증**: `tests/test_r3_fix02_closure.py` (32) + 기존 213건 = 245 PASS.

## 18.1 P0 — R2 immutable Session Binding 엄격 적용

`app/workflow/scope.py` `R2WorkspaceResolver.resolve()`:

| 대화 바인딩(서버측) | Body `workspace_id` | 결과 |
|---|---|---|
| 없음 | 있음 | 워크스페이스 엔진 ON이면 `ensure_open` 검증, OFF이면 `workspace_verified=False`(도구는 §18.2에서 차단) |
| 있음(워크스페이스 `ws-a`) | 없음/`ws-a` | 바인딩 값 채택(`ws-a`) |
| 있음(워크스페이스 `ws-a`) | `ws-b` | **403 `conversation_workspace_mismatch`** |
| 있음(**일반 chat**, `None`) | 있음 | **403 `conversation_workspace_unbound`** — 대화에 워크스페이스를 새로 붙일 수 없다 |

- 일반 chat 세션은 `bind_workspace`/`conversation_id` 계약(R2 `app/workspace/binding.py`)으로만
  워크스페이스를 얻는다. 워크플로 요청은 그 결정을 바꾸지 못한다.
- Resume은 §17.1 그대로 `revalidate()`로 현재 바인딩을 재확인한다(회수 시 `404 workflow_run_not_found`).

## 18.2 P0 — Workspace/Canvas 도구 fail-closed

`app/workflow/scope.py` `WorkspaceToolPolicy` — 런타임이 **도구 실행 직전**(`_invoke_capability`)에 호출한다.

| 실행 주체(transport) | 요구 조건 | 위반 시 코드 |
|---|---|---|
| R3 자체 실행 (`registry`, `mcp`, `engine`) | ① 런에 `workspace_id` 귀속 ② 서비스에 Workspace(+Canvas) 기능 ON ③ 지금 `WorkspaceManager.ensure_open` 성공 | ①`workspace_binding_required` ②`workspace_tool_disabled`/`canvas_tool_disabled` ③`workspace_binding_unverified` |
| R2.1 Adapter (`office`) — **변경(mutating)** capability | ① + ② | ②`workspace_tool_disabled`/`canvas_tool_disabled` |
| R2.1 Adapter (`office`) — read-only capability | ① (어댑터 자체 스코프 계약) | ①`workspace_binding_required` |
| 개발용 in-memory Mock(`is_mock`) | ① | ①`workspace_binding_required` |

- Workspace 엔진이 꺼진 배포에서는 **R3가 직접 실행하는** `workspace.*`/`canvas.*` 도구가 실행되지 않는다
  (불확실한 id 위에서 실행하지 않는다). `AGCORE_WORKSPACE_ENABLED=false` 배포에서 `workspace.file.write`를
  실 어댑터로 실행하면 `workspace_tool_disabled`로 실패한다.
- 번복 불가: 정책은 서비스(`WorkflowService`)가 런타임에 주입하며, 주입된 런타임에도 적용된다.

## 18.3 P0 — 만료된 실행권은 재실행 근거가 아니다

`app/workflow/ledger.py` `ExecutionLedger.claim()`:

| 기존 상태 | 이전(FIX-01) | 지금(FIX-02) |
|---|---|---|
| `claimed` (다른 토큰, lease **만료**) | `stale_claim_recovered` → 실행 | **`recovery_required` (`lease_expired`)** — 기록을 `uncertain`으로 내리고 실행하지 않는다 |

- 재실행은 오직 `POST /runs/{run_id}/recovery {"action":"retry"}`(사람의 명시 결정) 후에만 가능하다
  (`uncertain` → `failed` 전이 후 다음 claim 허용).

## 18.4 P0 — 불확실한 결과는 항상 `recovery_required`

- 부작용(`write`/`external`/`destructive`) 단계에서 `AMBIGUOUS_ERROR_CODES` **또는**
  `TimeoutError`/`ConnectionError`/`OSError`/MCP transport 오류가 나면 재시도하지 않고
  `recovery_required`로 정지한다(`runtime._is_ambiguous_failure`).
- `ScopeViolation`/`ApprovalError`/`IdempotencyConflict`/Hook 거부는 **확정 거부**(아무것도 전송되지 않음)라
  불확실로 취급하지 않는다.
- 부작용 실행 **후** `after_tool_call` 훅이 실패하면 결과를 ledger에 `succeed`로 기록한 뒤 run을 실패시킨다
  (재개 시 중복 실행 불가).
- `resume`은 `recovery_required`에서 `409 recovery_required`로 거부된다(§17.2 유지).

## 18.5 P1 — MCP HTTP egress: 실제 목적지 검증

- `isolate.validate_endpoint(resolve_dns=True)`: 호스트를 `socket.getaddrinfo`로 해석해
  loopback/RFC1918/link-local/multicast/reserved/cloud metadata 주소면 `mcp_private_endpoint_blocked`.
  해석 실패는 등록을 막지 않고 **접속 시점**에 `mcp_host_unresolvable`로 거부한다.
- `transport.StreamableHTTPMCPClient`: 요청마다 `assert_egress_target()`으로 재해석(DNS rebinding 방어),
  `follow_redirects=False`, `3xx`는 `mcp_redirect_blocked`(Location은 mask).
- `allow_private_network`는 등록자가 명시한 로컬/테스트 opt-in이며 기본값은 항상 엄격 차단이다.

## 18.6 P1 — MCP stdio 실행 파일·인자·환경·프로세스 격리

`isolate.validate_command` / `transport.StdioMCPClient`:

| 항목 | 규칙 |
|---|---|
| 실행 파일 | `shutil.which` + `os.path.realpath` 해석 후 **해석된 basename**이 allowlist에 있어야 한다(심볼릭 링크·경로 이탈 → `mcp_command_path_escape`), 실행 불가 → `mcp_command_not_executable` |
| 인자 | `-c`/`--code`/`-e`/`--eval`/`-p`/`--print`/`--require`/`--import`/`--loader`/`--inspect`/`-i`/`--interactive` 및 단축 플래그 클러스터(`-ic` 등)에 인라인 실행 플래그가 있으면 `mcp_command_inline_code_forbidden`; 셸 메타문자 → `mcp_command_shell_forbidden` (스크립트 파일·모듈 실행 인자는 허용: `python server.py`, `python -m pkg`) |
| 환경변수 | 화이트리스트(`SAFE_ENV_KEYS`)만 상속. `*_API_KEY`/`*_TOKEN`/`*_SECRET`/`AWS_*`/`GITHUB_TOKEN`/`DATABASE_URL`/승인 시크릿/`CREDENTIAL_*` 제거(`sanitize_child_env`) |
| 프로세스 | `start_new_session=True`(자체 세션·프로세스 그룹), `RLIMIT_CPU/AS/NOFILE/CORE`(`limit_child_process`), 종료 시 **프로세스 그룹 전체** SIGTERM→SIGKILL 및 그룹 잔여 프로세스 정리 |

## 18.7 P1 — Human Approval은 사람만

- `app/core/auth.py` `ExecutionScope.principal_kind` (`user`/`machine`/`anonymous`):
  `credential_scope:*`는 기본 **machine**(credential 설정에서 `"principal_kind": "user"`를 명시한 위임만 user),
  `trusted_proxy`/`dev_local`(로컬 운영자)은 **user**, 미인증은 **anonymous**.
- `app/workflow/safety.py` `classify_principal()` / `ensure_human_approver()`가 role 문자열이 아니라
  인증 주체 유형으로 판정한다. `role=admin`인 API 키/서비스 계정/봇도 **거부**된다.
- `ApprovalAuthority.issue_user_approval(principal_kind="machine")`는 발급 자체가 `403 approval_requires_user_principal`,
  토큰 `approver_kind`는 서명 대상이며 `verify_user_approval()`은 `machine` 토큰을 거부한다.
- REST `POST /runs/{run_id}/approve`와 `POST /runs/{run_id}/recovery` 모두 사람 principal 요구(403).

## 18.8 P1 — 일반 Omni Runtime에서도 공통 스택 연결

- `app/workflow/omni.py` `OmniRuntimeBridge.shared_services()`: 일반 chat 실행에도 공통
  `Tool Registry` capability 목록, 매칭된 `Skills`, 적용 중 `Rules`, `MCP` 서버·도구 목록, 훅 수를 제공한다.
- `app/runtime/runner.py`: `create_run(..., shared_services=...)`가 이를 `AgentState.shared_context`에 넣고
  시스템 메시지로 안내한다(`[공통 스킬]`/`[공통 규칙]`/`[공통 도구 카탈로그]`). `session_end`/`on_error` 훅이
  Omni 경로에서도 발화한다(fail-open).
- **fast-path 보존**: R3가 배선되지 않은 프로세스(`peek_workflow_service() is None`)에서는 아무것도 생성·조회하지
  않는다(일반 Chat 무호출 유지, §17.4 계약 유지).
- **FIX-03에서 갱신**: 도구 실행도 공용 스택으로 연결됐다(§19.5). MCP 도구·통합 Registry 도구·lazy skill은
  `OmniToolRuntime`이 실행하고, 규칙·사전/사후 훅이 적용된다. workflow 위임 경로도 그대로 유지된다.

## 18.9 명시적 후속 통합 대상 (본 WO 범위 밖)

1. **R2.1 실제 Adapter 연결** — AGTools parser/writer 라우트 개통(`RuntimeOfficeAdapter.ENDPOINTS`),
   `workspace.rag.search`의 워크스페이스 단위 실 스코프. ~~어댑터 경계 read-only 워크스페이스 호출의 기능
   플래그 집행~~ → **FIX-03에서 해소**(§19.2: 읽기/쓰기 모두 인증·귀속·플래그·liveness 검증).
2. **HD2AI Workflow UI 통합** — AGPilot0011 프런트: `workflow.*` SSE 9종 소비, 승인 화면
   (`pending_approval.target`/`args_hash` 표시 후 `/approve`), `recovery_required`에서 사람 결정(`/recovery`) UI,
   `needs_input`(=`recovery_required`) 상태 표시.
3. 다중 워커 큐/디스패처(실행권은 SQLite lease로만 방어), 별도 감사 저장소 연동(§17.11 유지).

## 18.10 검증 증빙 (2026-11-28)

```
$ /workspace/.venv-r2canvas/bin/python -m pytest tests/test_r3_engines.py tests/test_r3_workflow_acceptance.py tests/test_r3_fix01_hardening.py -q
213 passed

$ /workspace/.venv-r2canvas/bin/python -m pytest tests/test_r3_fix02_closure.py -q
32 passed

$ /workspace/.venv-r2canvas/bin/python -m pytest -q
669 passed, 1 failed
# 유일한 실패: test_r1_2_final_addendum.py::test_add_02_durable_analysis_real_orchestrator_create_resume_and_no_legacy_fallback
#  → `552df4b` 이전부터 존재하던 선행 결함(bootstrap.py:41 `_DummyNoop.create`), R3 범위 밖(§17.10과 동일)
```

시나리오 ↔ 테스트 (FIX-03 이후 전체 증빙은 §19.10):

| FIX-02 항목 | 테스트 |
|---|---|
| 18.1 세션 바인딩 | `TestFix02SessionBinding` (3) |
| 18.2 Workspace/Canvas fail-closed | `TestFix02WorkspaceToolGate` (8) |
| 18.3 만료 실행권 | `TestFix02LeaseAndRecovery::test_expired_lease_yields_recovery_not_a_second_execution`, `::test_run_holds_for_recovery_when_its_claim_expired` |
| 18.4 불확실 결과 | `TestFix02LeaseAndRecovery::test_broken_connection_is_treated_as_an_unknown_outcome` (+ FIX-01 `test_ambiguous_timeout_holds_the_run_for_recovery`) |
| 18.5 egress/DNS/redirect | `TestFix02Egress` (5) |
| 18.6 stdio 격리 | `TestFix02StdioIsolation` (5) |
| 18.7 Human Approval | `TestFix02HumanApproval` (4) |
| 18.8 Omni 공통 스택 | `TestFix02OmniSharedStack` (5) |

# 19. WO-R3-PREDEV-FIX-03 — 통합 준비 (Capability 권한, Adapter 스코프, MCP Egress/Process 격리, 통합 Omni)

기준 브랜치: `feat/r3-workflow-extensibility`, Base `5dbe010` → FIX-03 커밋 `cb4ad69`, 계약 정렬 `bea6699`,
문서/테스트 보강 `698ae02`, R2.1 정렬 `2f92758`(최종 tip).
R2.1(`AGPilot0006`) 브랜치와 `main`은 건드리지 않았다. 모든 변경은 R3 브랜치에만 있다.

## 19.0 신규/변경 파일

| 구분 | 파일 | 내용 |
|---|---|---|
| 신규 | `app/workflow/authorization.py` | FIX-01 Capability↔Tool 바인딩(`ToolAuthorizationPolicy`), FIX-05 런타임 규칙 집행(`RuleEnforcer`) |
| 신규 | `app/workflow/omni_tools.py` | FIX-05 Omni 공용 도구 런타임(MCP 호출, 통합 Registry 실행, 스킬 lazy 로딩, 훅/규칙 적용) |
| 변경 | `app/workflow/runtime.py` | 계획 단계/실행 단계 권한 검증, 실제 Tool 기준 Side Effect·Approval·Ledger, 규칙 집행, `sources`/`evidence_coverage` |
| 변경 | `app/workflow/office_adapter.py` | FIX-02 Workspace 스코프 계약(읽기 포함), R2.1 인증/귀속 전달, fail-closed 검증 |
| 변경 | `app/workflow/isolation.py` | FIX-03 DNS pinning, FIX-04 절대경로 Allowlist·인자/스크립트 검증·Sandbox 프로빙 |
| 변경 | `app/workflow/transport.py` | FIX-03 전 Verb egress·proxy/redirect 차단, FIX-04 Sandbox 실행·전용 작업 디렉터리 |
| 변경 | `app/workflow/mcp.py` | `MCPServerConfig`에 Sandbox 정책 필드, 팩토리 전달 |
| 변경 | `app/workflow/scope.py` | `WorkspaceToolPolicy`가 실 Adapter(`office`)의 읽기 호출도 플래그·검증 |
| 변경 | `app/workflow/omni.py` | FIX-05 공용 도구 런타임 배선, 자연어 Workflow 진입, `partial` 상태 매핑, `source_refs` 전달 |
| 변경 | `app/api/agent.py` | 자연어 Workflow 진입, `sources`/`evidence_coverage`/`partial` 응답 |
| 변경 | `app/runtime/runner.py`, `app/runtime/state.py`, `app/runtime/graph.py`, `app/tools/dispatcher.py` | 공용 스택 도구 노출·실행 경로 |
| 테스트 | `tests/test_r3_fix03_hardening.py` | 신규 41건 |
| 테스트 | `tests/test_r3_engines.py`, `test_r3_fix01_hardening.py`, `test_r3_fix02_closure.py` | 강화된 계약에 맞춘 5건 조정(아래 19.10) |

## 19.1 FIX-01 (P0) Capability Authorization — 선언된 capability와 실행 tool의 일치 강제

- `ToolAuthorizationPolicy.authorize(step, granted)`가 실행 전에 다음을 확정한다.
  - `step.capability`가 요청의 grant 목록에 없으면 `capability_not_granted`.
  - `step.tool_name`이 있으면 Registry에서 해석해 **그 spec의 capability가 step.capability와 다르면
    `capability_tool_mismatch`** 로 거부한다(`tool_name`으로 다른 도구를 실행하는 권한 우회 차단).
  - `tool_name`이 Registry에 없으면 `unknown_tool`, 같은 capability에 구현이 여럿이고 이름이
    일치하지 않으면 `ambiguous_capability`.
- Permission·Side Effect·Approval은 **실제 실행 Tool의 spec**에서 가져온다.
  - Side Effect → `execution_ledger` claim 종류, Approval → 사람 승인 게이트, Permission → Registry 실행
    하한(`granted_permission`)과 AGCore tool policy, Budget → `budget.guard_tool_call()`.
  - `destructive`는 계획이 승인을 생략해도 항상 승인 게이트를 연다.
- **Planner 생성 플랜과 명시적 `plan_steps` 모두** `plan_node`의 `_authorize_plan()`에서 사전 검증되고,
  실행 직전 `_authorize_step()`이 Registry 최신 상태(지연 발견된 MCP 도구 포함)로 다시 확정한다.
  MCP capability는 실행 전 `ensure_mcp_tool()`로 서버 정책을 먼저 발견해 승인/사이드이펙트를 서버 정책에서
  가져온다.
- 증빙: `TestFix03CapabilityBinding` (5).

## 19.2 FIX-02 (P0) Office Adapter Security — 읽기까지 포함한 Workspace 귀속 검증

- `AdapterCallScope`가 `workspace_id`/`conversation_id`를 포함하고, 인증된 tenant/owner가 없으면
  `authenticated=False`다. R2.1 호출 헤더에 `X-HD2Lab-Workspace`/`X-HD2Lab-Conversation`이 실린다.
- `OfficeCapabilityAdapter.authorize_call()`이 **`workspace.rag.search`(읽기)와 `workspace.file.write`(쓰기)를
  동일하게** 검사한다: ① Workspace ID 필수, ② 인증 스코프 필수(`adapter_scope_required`),
  ③ 스코프의 workspace와 요청 workspace 일치(`workspace_scope_mismatch`), ④ 서비스 기능 플래그
  (`workspace_tool_disabled`), ⑤ Workspace 열람 가능성 검증(`workspace_binding_unverified`).
- 실 Adapter(`RuntimeOfficeAdapter`)의 기본 검증기는 R2 WorkspaceManager `ensure_open`이며, 검증기가
  구성되지 않았거나 Workspace 엔진이 꺼져 있으면 `workspace_verification_unavailable`로 **fail-closed**한다.
  직접 capability 메서드 호출도 `invoke()`와 같은 계약을 통과한다(디스패치 경유 시 중복 검증은 생략).
- `WorkspaceToolPolicy`도 실 Adapter(`office`) 호출에 대해 읽기/쓰기 모두 기능 플래그와 liveness 검증을
  수행한다. 개발용 Mock(`adapter_dev`)만 예외이며 프로덕션에서 거부된다.
- 증빙: `TestFix03AdapterScope` (6) + `TestFix02WorkspaceToolGate`(기존).

## 19.3 FIX-03 (P1) MCP HTTP Security — DNS Rebinding(TOCTOU) 교정과 전 Verb egress

- `resolve_pinned_address()`가 호스트를 **한 번만** 해석하고, 검증된 IP 중 첫 주소를 연결 대상으로 고정한다.
- `StreamableHTTPMCPClient`는 요청마다 ① URL 수준 정책(scheme/userinfo/host allowlist) 검사, ② 단일 DNS
  해석·핀 고정, ③ `httpcore` 커스텀 NetworkBackend로 **핀 IP에만 TCP 연결**한다. URL 호스트는 그대로 두므로
  `Host` 헤더와 TLS SNI/인증서 이름이 유지된다(IP로 바꿔치기하지 않음).
- `POST`, `GET`, `DELETE`가 모두 같은 `_send()` 경로를 쓴다. 세션 종료 DELETE도 egress 검사를 받고 3xx를
  거부한다(`mcp_redirect_blocked`).
- `httpx.AsyncClient(trust_env=False, follow_redirects=False)`로 프록시 환경변수(`HTTP(S)_PROXY`)와
  리다이렉트 우회를 막는다.
- 증빙: `TestFix03HttpEgress` (4), `TestFix03Redirect` (1) + 기존 `TestFix02Egress`.

## 19.4 FIX-04 (P1) MCP Process Isolation — 절대경로 Allowlist·인자/스크립트·Sandbox

- **절대경로 기반 Allowlist**: `resolve_executable()`이 상대 경로 실행 파일(`./python`, `bin/python`)을
  `mcp_command_relative_path_forbidden`으로 거부하고, bare 이름은 `PATH`가 아니라 신뢰 디렉터리
  (`/usr/local/bin`, `/usr/bin`, `/bin`, … + 실행 중 인터프리터 디렉터리)에서만 찾는다. 해석된 실제 파일이
  Allowlist 인터프리터가 아니면 `mcp_command_path_escape`, 신뢰 디렉터리 밖이면
  `mcp_command_untrusted_location`.
- **인자/스크립트 검증**: `-c`/`-e`/`--eval` 등 인라인 실행 플래그, `../`·`~` 경로 이탈, 제어문자,
  `script_roots` 밖의 스크립트를 거부한다.
- **환경/작업 디렉터리**: Whitelist 환경변수만 전달하고 `LD_PRELOAD`, `LD_LIBRARY_PATH`, `PYTHONPATH`,
  `NODE_OPTIONS` 등 로더 계열은 `extra_allow`로도 절대 전달하지 않는다. 자식은 요청마다 생성한 0700 전용
  작업 디렉터리에서 실행되고, 명시 `cwd`는 절대경로·`workdir_root` 하위만 허용한다.
- **Sandbox 프로빙**: `probe_sandbox()`가 bwrap → firejail → unprivileged user+net namespace → macOS
  `sandbox-exec` 순으로 확인하고, 네트워크·파일시스템 격리가 불가능한 환경(예: 이 컨테이너)에서는
  `stdio` 실행을 `mcp_sandbox_unavailable`로 **차단**한다. 테스트/로컬은
  `MCPServerConfig.allow_unsandboxed_stdio=True`(또는 `AGCORE_MCP_STDIO_ALLOW_UNSANDBOXED=true`)라는
  **명시적 opt-in**이 있어야만 실행된다. 격리가 가능한 환경에서는 `build_sandboxed_argv()`가
  `--unshare-net`/`--net=none`으로 네트워크를 끊고 작업 디렉터리만 bind한다.
- 증빙: `TestFix03ProcessIsolation` (8) + 기존 `TestFix02StdioIsolation`.

## 19.5 FIX-05 (P1) Unified Omni Runtime

- **실제 MCP Tool 호출**: `OmniToolRuntime`이 공용 `UnifiedToolRegistry` + `MCPClientManager`로 `mcp.<server>.<tool>`을
  실행하고, 결과는 `untrusted` 태그와 함께 반환한다. `Model`에는 `definitions()`가 노출한다.
- **Lazy Skill**: discovery는 요약만 주고, 본문·참조 리소스는 `skill.load` 호출 시에만 로딩한다
  (`SkillsEngine.load_skill`, 캐시 유지).
- **Rules 런타임 집행**: `RuleEnforcer`가 `tools.deny`/`tools.allow`/`tools.approval_required`/
  `limits.max_tool_calls`를 호출 시점에 검사한다(`rule_tool_denied`, `rule_tool_not_allowed`,
  `rule_tool_budget_exceeded`). Workflow와 Omni 양쪽에서 동일하다.
- **공통 Hooks**: `before_tool_call`/`after_tool_call`이 Omni 도구 실행 전후에 발화하고, FAIL_CLOSED 훅이
  막으면 실행되지 않는다.
- **실행 경로 통합**: `ToolDispatcher`가 공용 스택 도구를 `OmniToolRuntime`으로 라우팅하고, 나머지는 기존
  Registry 경로를 유지한다. `AgentRunner`가 허용 도구 집합(`ConstraintSpec.allowed_tools`)에 노출된 공용
  도구를 더해 모델이 본 것과 실행 가능한 것이 일치한다.
- **사용자별 Capability만 노출**: Registry spec 중 legacy Registry가 이미 노출한 것은 제외하고, MCP 서버는
  tenant/owner/service ACL(`MCPServerManager.servers(context)`)과 AGCore tool policy로 필터링한다.
- **자연어 Workflow 진입**: `execution_mode`가 없고 명시 소스/워크스페이스/문서분석이 아닌 요청에서
  `워크플로|워크플로우|단계별|멀티스텝|workflow|step by step` 텍스트 매치 시 Workflow로 진입한다.
  **모델 호출 0회**로 라우팅하므로 일반 Chat fast-path는 그대로다(`execution_mode="workflow"` 기존 경로 유지).
- 증빙: `TestFix03OmniTools` (6), `TestFix03OmniDispatch` (2), `TestFix03NaturalLanguageEntry` (2).

## 19.6 HOTFIX-08B (`4e12f7a`) 호환성 검토 (코드/계약 정렬)

`git show 4e12f7a` 변경 계약: `app/runtime/source_evidence.py` 신규, `AgentState.sources`/`source_sections`/
`evidence_coverage`, `status="partial"`, `AgentRunRequest.source_refs`(`workspace_file`/`session_attachment`),
`AgentRunResponse.sources`, `run-source-` 접두, `ToolRegistration.evidence` 계약, 작업공간 파일 메타데이터 조회.

R3/Omni 정렬 결과:

| 계약 | 정렬 방식 |
|---|---|
| Document Reference(`source_refs`) | `OmniRuntimeBridge.workflow_request()`가 `source_refs`를 `context.sources`로 전달. |
| Evidence Coverage | R3에는 evidence 엔진이 없으므로 `trajectory.metadata.evidence_coverage = {declared, covered:0, complete:false, reason:"workflow_evidence_not_implemented"}`로 **명시 보고**. `WorkflowRunResult.sources`/`evidence_coverage`로 노출. |
| `partial` 결과 | `AGENT_STATUS_MAP["partial"]="partial"`. Workflow가 `completed`여도 선언 소스가 미커버면 API 응답 status를 `partial`로 매핑(생성·조회 양쪽). `AgentRunResponse.status` Literal에 이미 `partial` 포함. |
| 공통 파일 접점 | `app/runtime/graph.py`의 도구 목록/`first_document_step`, `app/runtime/runner.py` import부가 유일한 충돌 지점(19.7). 나머지는 자동 병합. |
| `partial` 상태 집행 | `4e12f7a` 병합 시 `AgentState.status` Literal에 `partial`이 추가되어도 R3 코드는 상태 값을 열거하지 않고 그대로 전달하므로 충돌 없음. |

**남은 계약 공백(정직한 미완)**: R3 Workflow는 `source_refs` 본문 증거를 실제로 수집하지 않는다(항상 미커버 보고).
실제 수집은 R2.1 evidence 엔진 연결 후 `_RunContext`의 step 결과에 `record_result` 상당의 커버리지 기록을
추가해야 한다. 그 전까지는 "partial"로 정직하게 보고하며, 완료로 위장하지 않는다.

## 19.7 예상 Git Conflict 및 해결 방안

`git worktree` 샌드박스에서 `bea6699`(FIX-03) + `4e12f7a` 가상 병합 결과 **충돌 2개**:

| 파일 | 충돌 내용 | 해결 |
|---|---|---|
| `app/runtime/graph.py` (1 hunk) | `model_node`의 도구 목록 구성 직후: R3는 공용 스택 정의 추가 블록, HOTFIX-08B는 `first_document_step = not state.sources and …` | **둘 다 유지**. 공용 스택 정의 추가 블록 뒤에 `first_document_step = not state.sources and bool(state.context_refs) and state.tool_call_count == 0`을 둔다. |
| `app/runtime/runner.py` (1 hunk) | import부: R3 `import inspect`, HOTFIX-08B `import httpx` | **둘 다 유지**(`import inspect` 다음 `import httpx`). |

자동 병합된 파일: `app/api/agent.py`, `app/runtime/state.py`, `app/schemas/agent.py`, `app/tools/registry.py`,
`app/workspace/store.py`, `app/workspace/tools.py`, `app/runtime/langgraph_r1.py`, `tests/test_r2_integration_cp05.py`,
`docs/R2_SESSION_ATTACHMENT_CONTRACT.md`, 신규 `app/runtime/source_evidence.py`.

주의: `app/api/agent.py`는 자동 병합되지만 **의미 충돌**이 없다. R3의 자연어 Workflow 진입은 `mode is None`이고
`source_refs`가 비었을 때만 동작하며(`detect_workflow_intent`가 `context_refs`/`analysis_refs`/`workspace`가 있으면
false), HOTFIX-08B의 `source_refs` 처리 블록보다 뒤에서 평가된다. 병합 후 `source_refs`가 있는 요청은 Omni
경로로 남고 Workflow로 빼앗기지 않는다.

## 19.8 Codex 최소 통합 절차 (main 병합 금지, R3 브랜치 기준)

1. `git fetch origin && git switch feat/r3-workflow-extensibility && git pull --ff-only`
2. `git merge 4e12f7a`(또는 `codex/r2-hotfix08b` 최신) → 19.7의 2개 hunk만 수동 해결.
3. 해결 규칙: `graph.py`는 공용 스택 정의 블록 유지 + `not state.sources` 조건 채택, `runner.py`는 import 2개 모두 유지.
4. `python -m compileall app` 후 아래 명령으로 검증:
   - `pytest tests/test_r3_engines.py tests/test_r3_workflow_acceptance.py tests/test_r3_fix01_hardening.py tests/test_r3_fix02_closure.py tests/test_r3_fix03_hardening.py -q` → 286 passed
   - `pytest tests/test_r2_integration_cp05.py -q` → 19 passed
   - `pytest -q` → 712 passed, 1 failed(선행 결함 `test_r1_2_final_addendum::test_add_02...`, `bootstrap.py:41`)
5. `partial`/`sources` 계약은 19.6 표대로 확인: Workflow 실행 응답에 `sources`, `evidence_coverage`,
   `status=partial`이 실려야 한다(`TestFix03Hotfix08bContract`).
6. `main` 병합·배포는 하지 않는다. R2.1(`AGPilot0006`)은 `98113bc` 계약만 참조하고 파일을 수정하지 않는다.

## 19.9 샌드박스 가상 병합 검증 (2026-11-28)

원본 브랜치를 오염시키지 않기 위해 `git worktree` 임시 디렉터리에서 `2f92758`(최종 tip) + `4e12f7a`를 병합했다.

```
$ git worktree add /workspace/tmp/mergecheck --detach 2f92758
$ git merge --no-commit --no-ff 4e12f7a
CONFLICT (content): Merge conflict in app/runtime/graph.py
CONFLICT (content): Merge conflict in app/runtime/runner.py
# -> 19.7 방식으로 2개 hunk 수동 해결 후

$ pytest tests/test_r3_engines.py tests/test_r3_workflow_acceptance.py \
         tests/test_r3_fix01_hardening.py tests/test_r3_fix02_closure.py \
         tests/test_r3_fix03_hardening.py -q
286 passed

$ pytest tests/test_r2_integration_cp05.py -q
19 passed

$ pytest -q
1 failed, 712 passed
# 유일한 실패: test_r1_2_final_addendum.py::test_add_02_durable_analysis_real_orchestrator_create_resume_and_no_legacy_fallback
#  → 5dbe010 이전부터 존재하던 선행 결함(bootstrap.py:41 `_DummyNoop.create`), R3 범위 밖
```

병합 샌드박스는 검증 후 제거하며 원본 worktree/브랜치는 변경하지 않는다.

## 19.10 검증 증빙 (2026-11-28, FIX-03)

```
$ /workspace/.venv-r2canvas/bin/python -m pytest \
    tests/test_r3_engines.py tests/test_r3_workflow_acceptance.py \
    tests/test_r3_fix01_hardening.py tests/test_r3_fix02_closure.py \
    tests/test_r3_fix03_hardening.py -q
286 passed

# 내역: 기존 245 (116 + 40 + 57 + 32) + 신규 41 (test_r3_fix03_hardening.py)

$ /workspace/.venv-r2canvas/bin/python -m pytest -q
1 failed, 710 passed
# 선행 결함 1건 외 전부 통과(위와 동일)
```

기존 테스트 중 계약 강화에 맞춰 조정한 5건(모두 새 계약을 명시적으로 만족시키는 변경):

| 테스트 | 변경 이유 |
|---|---|
| `test_r3_engines.py::TestRuntimeOfficeAdapter::test_contract_is_unwrapped` | 읽기 Workspace 호출도 인증 스코프를 요구(FIX-02). `invoke(..., call_scope=...)`로 변경. |
| `test_r3_fix01_hardening.py::TestFix08R21AdapterContract::test_scope_and_credential_are_propagated_to_the_runtime` | 스코프에 `workspace_id` 추가 + 검증기/플래그 주입(실 Adapter 기본 fail-closed). |
| 같은 파일 `::test_runtime_step_fails_explicitly_instead_of_returning_mock_data` | 실 Adapter가 미구성 상태로 workspace 호출하지 않도록 검증기/플래그 주입. |
| `test_r3_fix01_hardening.py` stdio 3건 / `test_r3_fix02_closure.py` stdio 1건 | Sandbox 없는 환경의 **테스트 전용 명시적 opt-in**(`allow_unsandboxed_stdio=True`). |

시나리오 ↔ 테스트:

| FIX-03 항목 | 테스트 |
|---|---|
| 19.1 Capability↔Tool | `TestFix03CapabilityBinding` (5) |
| 19.2 Adapter 스코프(읽기 포함) | `TestFix03AdapterScope` (6) |
| 19.3 DNS pinning·전 Verb·proxy/redirect | `TestFix03HttpEgress` (5), `TestFix03Redirect` (1) |
| 19.4 절대경로·인자·Sandbox | `TestFix03ProcessIsolation` (8) |
| 19.5 통합 Omni | `TestFix03OmniTools` (6), `TestFix03OmniDispatch` (2), `TestFix03NaturalLanguageEntry` (2) |
| 19.6 HOTFIX-08B 계약 | `TestFix03Hotfix08bContract` (3) |
| 19.12 R2.1 Ready | `TestFix03R21Readiness` (2) |

## 19.12 R2.1 (AGPilot0006 `98113bc`) API 계약 동기화 및 연결 준비 사항

`r3-capability/v1` 매니페스트(`AGPilot0006 app/r3_capabilities.py`, `docs/r3/AGTOOLS_R3_CAPABILITY_CONTRACT.md`)와
R3 Adapter 계약을 대조한 결과와, 실 연결 시 필요한 조치:

| 항목 | R2.1 실태(98113bc) | R3 Adapter | 연결 시 조치 |
|---|---|---|---|
| `workspace.rag.search` | `document.search` — **단일 문서** `POST /api/v1/documents/{id}/search` (`doc_id` 경로, body `query/limit`) | 기본 `POST /api/v1/search` (워크스페이스 단위, 사전 통합 계약) | `RuntimeOfficeAdapter(endpoint_overrides=AGTOOLS_ENDPOINT_OVERRIDES)`로 `/api/v1/documents/{doc_id}/search` 지정, 호출 파라미터에 `doc_id` 전달. 경로 파라미터 누락 시 `missing_parameter`. |
| `office.docx.compare` / `xlsx.analyze` / `pptx.generate` / `workspace.file.write` | `not_provided` (매니페스트 §4) | `availability()`가 `capability_unavailable`로 명시 | Mock은 선행개발 전용, 프로덕션 금지. 실 제공은 R2.1 후속 과제. |
| 인증 | 서비스 토큰 `Authorization: Bearer` 또는 `X-Service-Token`, `document_scoped`는 소유권 검사. `X-Access-Scope: admin`은 R3가 스스로 보내면 안 됨 | `AdapterCallScope.headers()`가 `X-HD2Lab-Tenant/User/Service/Workspace/Conversation` + `Authorization` 전달 | R2.1이 `X-HD2Lab-*`를 무시해도 무해. 서비스 토큰은 `token_provider`로 주입(로그·repr 비노출). |
| Workspace 귀속 | AGTools에는 "관리 Workspace" 개념이 없음(문서 단위) | FIX-02: 읽기/쓰기 모두 인증·귀속·플래그·liveness 검증, 실 Adapter 기본 fail-closed | R2.1이 관리 Workspace를 도입하기 전까지 `workspace_verifier`는 R2 WorkspaceManager(AGCore) 기준으로 주입. 문서 단위 호출은 `doc_id`로 매핑. |
| Evidence/partial | `4e12f7a`에서 소스 증거·partial 도입 | §19.6: 선언 소스는 미커버로 정직 보고(`complete=false`) | R2.1 `source_evidence` 계약을 Workflow step 결과에 연결하는 후속 작업 필요. |

준비 상태: **계약·코드 수준 정렬 완료**(엔드포인트 오버라이드·경로 파라미터·인증 헤더·fail-closed 스코프),
실 라우트 개통과 `doc_id` 매핑은 R2.1 배포 환경에서 확인 필요(§19.11-4).

## 19.11 남은 항목 (본 WO 범위 밖)

1. **R3 Evidence Coverage 실수집** — `source_refs` 본문 증거 수집·부분 실패 판정은 R2.1 evidence 엔진 연결 후.
   현재는 `partial`/미커버로 정직하게 보고한다.
2. **Sandbox 실환경 검증** — bwrap/firejail이 설치된 Linux 호스트에서 `--unshare-net` stdio 실행 실측 필요.
   이 컨테이너에서는 프로빙이 "불가"로 판정되어 fail-closed 경로만 검증했다.
3. **MCP `list_changed` SSE 구독** — GET 경로는 egress 정책에 포함했으나 알림 스트림 소비는 미구현.
4. **R2.1 실제 Adapter 엔드포인트** — `RuntimeOfficeAdapter.ENDPOINTS`는 AGPilot0006 `98113bc` 계약 기준이며
   실제 라우트 개통 시 재확인 필요.
5. HD2AI Workflow UI 통합(AGPilot0011) — §18.9-2 유지.

## 20. WO-R3-PREDEV-FIX-04 — Final Handoff Gate (2026-11-28)

FIX-01~05 백엔드 계약 정합과 R2.1 최신 Knowledge 계약(`feat/r21-document-knowledge-engine`
`60a163f`) 확인 결과를 확정한다. 이 WO는 신규 기능을 만들지 않는다: 이미 선언된 계약을 실제
실행 경로에서 집행하고, HD2AI(`AGPilot0011`)가 요청한 두 엔드포인트를 맞춘다.

### 20.0 신규/변경 파일

| 구분 | 파일 | 내용 |
|---|---|---|
| 신규 | `app/workflow/capability_scope.py` | FIX-04 `ScopedCapabilityIndex` — REST/Planner/Omni 공용 스코프 필터 |
| 신규 | `app/workflow/events_journal.py` | FIX-05 `EventJournal` — run별 `seq`/`event_id` 이벤트 저널(재연결 재생) |
| 신규 | `app/workflow/evidence.py` | R2.1 `EvidenceCoverage` 연결 — 실제 검색 결과 기반 소스 증거 |
| 변경 | `app/workflow/omni_tools.py` | FIX-01 공통 실행 승인 게이트, FIX-03 레거시 도구 공통 규칙/훅/예산 |
| 변경 | `app/tools/dispatcher.py` | FIX-03 레거시 경로에 Rules·Hooks·Budget 집행 |
| 변경 | `app/workflow/omni.py` | FIX-01 Approval Authority 주입, FIX-04 공용 카탈로그 스코프 필터 |
| 변경 | `app/workflow/isolation.py` | FIX-02 최소 노출 샌드박스·보호 경로·production unsandboxed 거부 |
| 변경 | `app/workflow/transport.py` | FIX-02 read 격리 필수 판정, 선언된 resource root만 노출 |
| 변경 | `app/workflow/mcp.py` | `resource_roots`, `accessible_servers()`, production opt-in 거부 |
| 변경 | `app/workflow/runtime.py` | FIX-05 이벤트 저널 발행·`reject()`, R2.1 증거 커버리지 기록 |
| 변경 | `app/api/workflow.py` | FIX-04 `/tools`·`/plan`·`/runs` 스코프 필터, FIX-05 `/events`·`/reject` |
| 변경 | `app/workflow/office_adapter.py` | R2.1 `dk/v1` federated search 계약(엔드포인트·body·응답 매핑) |
| 테스트 | `tests/test_r3_fix04_gate.py` | 신규 36건 |
| 테스트 | `tests/test_r3_engines.py`, `tests/test_r3_fix01_hardening.py` | R2.1 계약에 맞춘 3건 조정 + AGTools override 회귀 1건 추가 |

### 20.1 FIX-01 (P0) Common Tool Approval

- `OmniToolRuntime.policy_for()`가 도구의 **spec**에서 permission/side effect를 확정하고,
  `side_effect ∈ {write, external, destructive}` 또는 `approval_required` 또는
  `RuleEnforcer.needs_approval()`이면 승인 필요로 판정한다. 모델이 준 인자로 정책을 바꾸지 않는다.
- `check_tool(name, arguments)`가 **실행 직전** 승인을 검증한다.
  - 승인 토큰이 없으면 `approval_required`로 차단하고 `context.delegation="workflow"`로
    기존 Workflow 승인 경로를 가리킨다(채팅에는 승인 채널이 없으므로 fail-closed).
  - 토큰이 있으면 `ApprovalAuthority.verify_user_approval()`로 검증한다. `capability`와
    `args_hash`(정확한 인자)에 결속되므로 `a.md` 승인이 `b.md`를 열지 못한다.
    검증기(`approvals`)가 없으면 `approval_unverifiable`로 거부한다.
- MCP 호출은 검증된 승인이 있을 때만 `user_approved=True`다(이전에는 승인 불필요 도구에
  `user_approved=True`를 보내는 역전된 표현이 있었다).
- `ToolDispatcher`는 이 거부를 도구 오류(`approval_required`)로 변환해 모델/클라이언트에 전달한다.
- 모델 정의(`definitions()`)에는 승인 필요 도구에 `[requires human approval: use a workflow
  run for this tool]`이 붙어, 모델이 반복 시도하지 않는다.
- 증빙: `TestFix04CommonToolApproval` (9).

### 20.2 FIX-02 (P0) MCP Sandbox Confidentiality

- `build_sandboxed_argv()`의 bwrap 인자에서 **`--ro-bind / /`를 제거**했다. 자식은 다음만 본다.
  - 실행 파일 디렉터리, `/usr/lib*`, `/usr/local/lib`, `/usr/share/zoneinfo`
  - 최소 설정 **파일**: `/etc/ld.so.cache`, `/etc/ld.so.conf(.d)`, `/etc/passwd`, `/etc/group`,
    `/etc/nsswitch.conf`, `/etc/localtime`, `/etc/ssl/certs`, `/etc/resolv.conf`, `/etc/hosts`
  - 선언된 `resource_roots`(있을 때), 그리고 자신의 0700 작업 디렉터리(rw)
- `protected_paths()`는 저장소 `data/`(체크포인트·원장·`*.db`), 관리 Workspace 루트,
  `~/.ssh`·`~/.aws`·`~/.gnupg`·`~/.config`·`~/.netrc`·`~/.docker`·`~/.kube`,
  `/etc/shadow`·`/etc/gshadow`·`/etc/sudoers`를 포함한다. `sandbox_read_paths()`는 이 경로를
  허용 목록에서 제외하고, `resource_roots`가 보호 경로로 해석되면
  `mcp_resource_path_forbidden`으로 **거부**한다(조용히 포함하지 않는다).
- **읽기 격리를 보장하지 못하면 stdio를 켜지 않는다**: `SandboxCapability.confines_reads`가
  참일 때만 샌드박스 실행으로 간주한다. `unshare`(네트워크만 분리)와 `firejail`(운영자 검토
  프로필 필요)은 `confines_reads=False`로 보고되어 stdio가 차단된다.
- **production에서 unsandboxed opt-in 금지**: `unsandboxed_stdio_forbidden_in_production()`
  (`production`/`prod`/`live`)이면 `allow_unsandboxed_stdio` 선언은 등록 단계에서
  `mcp_unsandboxed_stdio_forbidden`으로 거부되고, 실행 단계에서도
  `MCPTransportError("mcp_unsandboxed_stdio_forbidden")`로 프로세스를 만들지 않는다.
  환경변수 `AGCORE_MCP_STDIO_ALLOW_UNSANDBOXED`도 production에서는 효력이 없다.
- macOS `sandbox-exec` 프로필도 무제한 `(allow file-read*)`를 제거하고 노출 경로별
  `(subpath ...)`/`(literal ...)`만 허용한다.
- 증빙: `TestFix04SandboxConfidentiality` (6).

### 20.3 FIX-03 (P1) Unified Execution Policy

- `ToolDispatcher`의 레거시 경로가 실행 전에 `OmniToolRuntime.check_legacy_tool()`을 호출한다.
  - 공통 `RuleEnforcer`의 `tools.deny`/`tools.allow`/`tools.approval_required`/`limits.max_tool_calls`
  - 공통 도구 예산(`note_tool_call()`) — 레거시/통합 도구가 **하나의 카운터**를 공유한다
  - 규칙이 승인을 강제한 레거시 도구는 R2의 서버측 실행 승인(`AgentRunRequest.approvals` /
    `current_run_approvals` contextvar)이 있을 때만 실행된다. 모델이 준 `confirm` 플래그는
    여전히 승인으로 인정하지 않는다(R2-INT-FIX-03-BE 유지).
- 공통 `before_tool_call`/`after_tool_call` 훅이 레거시 도구 앞뒤에서 발화하고, FAIL_CLOSED 훅이
  막으면 핸들러에 도달하지 않는다.
- 기존 R2 인증·Workspace Binding(`app/core/auth.py`, `app/workspace/binding.py`)은 변경하지 않는다.
- 증빙: `TestFix04UnifiedExecutionPolicy` (4).

### 20.4 FIX-04 (P1) Scoped Capability Discovery

- `ScopedCapabilityIndex`가 단일 필터다. 입력은 **검증된** `ExecutionContext`와 MCP 서버 ACL이며,
  요청 body로 넓힐 수 없다. 검증된 스코프가 없으면 카탈로그는 **빈 목록**이다(와일드카드 아님).
- REST `GET /agent/workflows/tools`: 이 호출자가 볼 수 있는 도구/카파빌리티/서버 수만 반환한다.
  `registry.describe()`(전역 네임스페이스 이름 포함)는 더 이상 그대로 노출하지 않고
  `registry_summary()`(스코프 내 집계)로 대체했다. 스코프 해석 실패는 `403
  execution_scope_unavailable`이다.
- `POST /agent/workflows/plan`·`POST /agent/workflows/runs`: 요청한 `capabilities`를 스코프 허용
  집합과 교집합하고, 허용되지 않은 카파빌리티가 있으면 **조용히 버리지 않고** `403
  capability_not_permitted`(`context.refused`)로 거부한다. Planner 프롬프트는 그 결과만 본다.
- Omni 프롬프트: `shared_services`의 `capabilities`/`mcp.servers`/`mcp.tools`가 같은 필터를 통과하고,
  `workflow_request()`의 `capabilities`도 실행 전에 필터링된다(`403 capability_not_permitted`).
- 관리자 역할은 **같은 tenant 안에서 owner 차원만** 넓힌다(`accessible_servers(admin_owner=True)`).
  tenant·service 경계는 넓히지 않는다.
- 증빙: `TestFix04ScopedCapabilityDiscovery` (7).

### 20.5 FIX-05 API 계약 정합 (HD2AI `r3-wf/v1`)

HD2AI(`AGPilot0011`, `docs/r3/HD2AI_R3_WORKFLOW_CONTRACT.md` §4·§5·§11)가 요청한 두 가지:

| 요구 | AGCore 구현 | 의미 |
|---|---|---|
| `GET {workflows}/runs/{run_id}/events` + `Last-Event-ID` (410 `event_replay_expired`) | `GET /agent/workflows/runs/{run_id}/events` (`Last-Event-ID` 헤더 또는 `?after=`) | 저널에서 그 이후 이벤트를 `id:`+`seq`로 재생하고, 실행 중이면 하트비트로 계속 따라간다. 서로 다른 tenant/owner의 run은 404(존재하지 않는 run과 동일). |
| 승인 거절 전용 의미 | `POST /agent/workflows/runs/{run_id}/reject` | `202 {approval_id, accepted: true, status}`. **cancel과 분리**: 대기 중 단계를 `approval_rejected`로 실패 기록하고(부작용 없음) 게이트를 지우며 run을 `failed`로 종료한다. 승인과 동일하게 사람 principal만 가능하다. |

- `EventJournal`은 run별 단조 증가 `seq`와 `evt_{run_id}_{seq}` id를 부여하고, 스트림 프레임도 같은
  `id:`/`seq`를 싣는다. 재생 불가(프로세스 재시작·보존 창 초과·알 수 없는 id)는 `410
  event_replay_expired`(+ `snapshot` 경로)이며, 클라이언트는 스냅샷 폴백으로 간다.
- 저널 보존: run당 2,000건, 프로세스당 512 run(초과 시 오래된 run부터 evict → 재생 시 410).
  영속 저장이 아니라는 사실을 숨기지 않는다(`GET /runs/{run_id}` 스냅샷이 정본).
- `/approvals/{approval_id}`(choice=`reject`) 표기는 채택하지 않았다. HD2AI의 기본 전략은
  `/approve`+`/resume`(승인)과 `/reject`(거절)이며, 프론트의 `approval-endpoint` 전략은 여전히
  feature flag 뒤에 있다. `edit_plan`도 미구현이다.
- 증빙: `TestFix04EventReplay` (4), `TestFix04ApprovalReject` (3).

### 20.6 R2.1 최신 Knowledge 계약 (AGPilot0006 `60a163f`) — 확인과 연결

`origin/feat/r21-document-knowledge-engine`의 실제 tip은 `60a163f`(이전 `98113bc` 매니페스트가
아니다)이며, `1363cad`(dk/v1 동결) → `59676b2`(wire smoke) → `60a163f`(통합 참조·증거 커버리지)다.

| 항목 | R2.1 실제 계약 (`60a163f`) | R3 Adapter 처리 |
|---|---|---|
| 라우트 | `POST /api/v1/knowledge/search` (prefix `/api/v1/knowledge`; `capabilities`/`read`/`context`/`artifacts*`/`vision/analyze`도 같은 라우터) | `RuntimeOfficeAdapter.ENDPOINTS["workspace.rag.search"] = "/api/v1/knowledge/search"` |
| 요청 | `FederatedSearchRequest`: `query`, `mode(keyword\|vector\|hybrid)`, `top_k(1..50)`, `filters`, `document_ids[]`, `workspace_id`, `conversation_id`, `sources[workspace\|session_attachment]`, `file_ids[]`, `allow_degraded`, `rerank` | `_knowledge_search_body()`가 R3의 `query/limit/filters/workspace_id/doc_id`를 이 body로 매핑한다(스코프의 `conversation_id` 자동 첨부). `{capability, params}` 봉투는 보내지 않는다. |
| 응답 | `SearchResponse`: `results[SearchHit{hit_id, document{namespace,document_id,name,revision,...}, locator, excerpt, score, matched_by, citation{citation_id}, chunk_id}]`, `total_matches`, `mode_effective`, `degraded`, `degradation_reason`, `warnings` | `_unwrap_knowledge_search()`가 기존 워크플로가 읽는 `hits[]`/`hit_count`/`truncated`/`contract_version`으로 매핑한다(`hits`는 planner 바인딩 `$outputs.research.hit_count` 호환 유지). |
| 인증·게이트 | `resolve_caller_scope` + `AGCORE_KNOWLEDGE_ENABLED` + `AGCORE_KNOWLEDGE_ALLOWED_SERVICES` | 기존 `AdapterCallScope` 헤더(`X-HD2Lab-*`, `Authorization`)를 그대로 보낸다. `X-Access-Scope: admin`은 보내지 않는다(§19.12 유지). |
| 하위호환 | AGTools 문서 단위 `POST /api/v1/documents/{doc_id}/search` | `endpoint_overrides=RuntimeOfficeAdapter.AGTOOLS_ENDPOINT_OVERRIDES`로 봉투 계약 유지(회귀 테스트 `test_agtools_document_scoped_override_keeps_the_envelope_contract`). |
| Evidence Coverage | `app/knowledge/references.py`: `EvidenceCoverage(status not_requested\|covered\|partial\|missing, requested/covered/missing/failed, entries[EvidenceEntry{reference: DocumentReference, status covered\|missing\|failed, reads, search_calls, chunks, citation_refs, missing_reason, last_error_code}])`, `DocumentReference.citation_ref = "<source>:<document_id>@<revision>"` | `app/workflow/evidence.py:WorkflowEvidenceTracker`가 실제 `workspace.rag.search` step 결과의 hit를 선언 소스(id/name/citation_ref)와 대조해 항목별 커버리지를 기록한다. R2.1 타입이 import 가능하면(통합 브랜치) `EvidenceCoverage/EvidenceEntry/DocumentReference`로 검증·직렬화하고, R3 단독 브랜치에서는 같은 JSON 형태를 직접 만든다(`contract_source`로 구분). |

증거 커버리지 결과는 `WorkflowRunResult.evidence_coverage`와 `trajectory.metadata.evidence_coverage`에
실린다. `complete=false`면 `app/api/agent.py`가 run 상태를 `partial`로 매핑한다(§19.6 계약 유지).
소스 본문을 실제로 읽지 않은 run은 여전히 `missing`/`partial`로 **정직하게** 보고하며, 완료로
위장하지 않는다.

### 20.7 검증 증빙 (2026-11-28)

```
$ /workspace/.venv-r2canvas/bin/python -m pytest \
    tests/test_r3_engines.py tests/test_r3_workflow_acceptance.py \
    tests/test_r3_fix01_hardening.py tests/test_r3_fix02_closure.py \
    tests/test_r3_fix03_hardening.py tests/test_r3_fix04_gate.py -q
323 passed

$ /workspace/.venv-r2canvas/bin/python -m pytest -q
1 failed, 747 passed
# 유일한 실패: test_r1_2_final_addendum.py::test_add_02_...
#  bootstrap.py:41 `_DummyNoop.create` — 5dbe010 이전부터 있던 선행 결함(R3 범위 밖)
```

시나리오 ↔ 테스트:

| FIX-04 항목 | 테스트 |
|---|---|
| 20.1 공통 승인 | `TestFix04CommonToolApproval` (9) |
| 20.2 샌드박스 기밀성 | `TestFix04SandboxConfidentiality` (6) |
| 20.3 통합 실행 정책 | `TestFix04UnifiedExecutionPolicy` (4) |
| 20.4 스코프 카파빌리티 | `TestFix04ScopedCapabilityDiscovery` (7) |
| 20.5 이벤트 재생/거절 | `TestFix04EventReplay` (4), `TestFix04ApprovalReject` (3) |
| 20.6 R2.1 계약·증거 | `TestFix04R21KnowledgeContract` (3) + `test_r3_engines` AGTools override |

### 20.8 남은 항목 (정직한 미완)

1. **통합 브랜치 실측** — `integration/r3-handoff-candidate`에서 R2.1 `app/knowledge/*`가 실제로
   import되는 경로(`evidence.py`의 R2.1 검증)를 실행해 확인해야 한다. R3 단독 브랜치에서는
   fallback JSON만 검증했다.
2. **저널 영속성** — `EventJournal`은 프로세스 메모리다. 재시작 후 재연결은 `410`이며 클라이언트는
   `GET /runs/{id}` 스냅샷으로 복구한다. 영속 저널은 후속 과제다.
3. **`/approvals/{approval_id}`·`edit_plan`** — HD2AI `approval-endpoint` 전략은 미채택(feature
   flag). 거절은 `/reject`가 정본이다.
4. **Sandbox 실환경** — bwrap가 설치된 Linux 호스트에서 최소 노출 목록으로 stdio 서버가 실제
   기동하는지(파이썬 인터프리터 의존 경로 포함) 실측 필요. 이 컨테이너는 `confines_reads=false`라
   fail-closed 경로만 검증했다.
5. **R2.1 운영 라우트 개통** — `/api/v1/knowledge/search`가 `AGCORE_KNOWLEDGE_ALLOWED_SERVICES`에
   AGCore 서비스를 포함해야 실제 호출이 통과한다(배포 설정 확인 필요).
6. HD2AI Workflow UI 통합(AGPilot0011) — §18.9-2 유지.

### 20.9 통합 후보 실측 (integration/r3-handoff-candidate)

`feat/r3-workflow-extensibility`(`b344d85`)에서 분기한 임시 worktree에서 두 상류를 순서대로 병합했다
(원본 `worktrees/r3/AGPilot0005`·`main`은 건드리지 않았다).

| 단계 | 병합 대상 | 충돌 | 해결 |
|---|---|---|---|
| 1 | `origin/codex/r2-hotfix08b` (`4e12f7a`) | `app/runtime/graph.py`, `app/runtime/runner.py` | §19.7 규칙 그대로: 공용 스택 정의 블록 유지 + `first_document_step = not state.sources and …`, import 2개 모두 유지 |
| 2 | `origin/feat/r21-document-knowledge-engine` (`60a163f`) | `CHANGELOG.md`, `app/api/agent.py`, `app/runtime/graph.py`, `langgraph_r1.py`, `runner.py`, `docs/R2_SESSION_ATTACHMENT_CONTRACT.md` | R2.1이 08B의 중간 evidence 엔진을 대체하므로 런타임 파일은 R2.1 의미를 기준으로 두고 R3 전용 배선을 재적용 |

2단계 해결 상세:

- `graph.py`: R2.1 + R3 공용 스택 도구 정의. 공용 카탈로그는 `ToolDefinition`으로 변환해 전달한다
  (dict를 그대로 섞으면 `ToolNameCodec`이 `tool.function.name`에서 깨진다 — 기존 R3 코드의 잠재 결함 교정).
- `runner.py`: R2.1 + `AgentRunSession.shared_services`, `create_run(shared_services=…)`, 공용
  context/guidance 메시지, `state.shared_context/shared_runtime`, `_dispatch_shared_hook`,
  `allowed_tool_set` 확장, `session_end`/`on_error` 훅. 명시 문서 선택 run을 위한
  `SOURCE_RUN_PREFIX`(08B)도 유지.
- `langgraph_r1.py`: R2.1 그대로(evidence.coverage·bounded enrichment·partial). 08B의 source recovery
  경로는 R2.1 enrichment로 대체됨.
- `state.py`: 합집합에서 08B 전용 dead 필드(`source_sections`/`source_evidence`/`source_recovery`/
  `source_finalizing`)를 제거하고, 08B 응답 호환용 `sources`만 유지.
- `app/api/agent.py`: R3 버전(워크플로 진입·공용 서비스·`_workflow_run_response`) + R2.1 응답 필드
  (`requested_refs`/`available_refs`/`unresolved_refs`/`missing_references`/`partial_reasons`/
  `evidence_coverage`/`synthesis_budget`) + 워크스페이스 파일 admit + `source_refs → context_refs`
  브리지(08B 클라이언트가 같은 통합 참조 해석 경로에 도달) + `sources[]`를 `requested_refs`에서 투영.
- `app/runtime/source_evidence.py` 삭제: 병합 후 importer가 없고, 두 evidence 계약이 공존하면 drift한다.
- `tests/test_r2_integration_cp05.py`: 08B source-recovery 2건은 R2.1 계약과 양립하지 않아
  `xfail(strict)`로 표시했다(이유: R2.1은 대화에 바인딩되지 않은 첨부를 `unresolved`로 거부하고,
  partial 사유를 `evidence_coverage`/`partial_reasons`로 낸다). 통합 동작은
  `tests/test_r21_unified_references.py`가 검증한다.

실측 결과 (2026-11-28, `/workspace/.venv-r2canvas` + PDF fixture용 `pymupdf` 설치):

```
R3 (engines/acceptance/fix01/fix02/fix03/fix04_gate)   323 passed, 1 skipped
CP05                                                   17 passed, 2 xfailed
R2.1 (unified refs / knowledge federation / conformance) 30 passed, 1 skipped
full suite                                             777 passed, 1 skipped, 2 xfailed, 1 failed
# 유일한 실패 = 선행 결함 test_r1_2_final_addendum::test_add_02 (bootstrap.py:41 _DummyNoop.create)
```

R2.1 `EvidenceCoverage` 검증 경로도 통합 브랜치에서 실제로 실행됨을 확인했다(§20.6): 선언 소스 2건 중
1건 hit → `status=partial, requested=2, covered=1, missing=1`, `contract_version=dk/v1`,
`entries[0].reference.citation_ref=workspace_file:wf_1@1`. 이 검증은 R2.1 패키지가 없는 R3 단독
브랜치에서는 skip된다.

## 21. WO-R3-PREDEV-FIX-05 — Integration Closure (2026-11-29)

`integration/r3-handoff-candidate`(base `470e17b`)에서 잔존 통합 항목 5건만 종결했다. 신규 기능은
없고, R2.1 브랜치 직접 수정·`main` 병합·운영 배포는 하지 않았다(임시 worktree
`worktrees/r3/agcore-fix05`, 원본 `worktrees/r3/AGPilot0005`는 무수정).

### 21.0 신규/변경 파일

| 파일 | 변경 |
|---|---|
| `app/workflow/isolation.py` | `protected_overlap`/`assert_not_protected`/`validate_resource_root` 추가. `sandbox_read_paths`가 선언 경로의 **상위·하위·동일·symlink** 겹침을 모두 거부. `validate_workdir`·`create_sandbox_workdir`에 동일 검사 |
| `app/workflow/transport.py` | `validate_workdir(protected=…)`, `create_sandbox_workdir(protected=…)`로 보호 경로 전달 |
| `app/workflow/mcp.py` | `MCPServerConfig.working_dir` 필드 추가(선언된 작업 디렉터리). 등록 시 `resource_roots`·`workdir_root`·`working_dir` 검증, `default_client_factory`가 `cwd=working_dir` 전달, `public_view().sandbox.working_dir` 노출 |
| `app/workflow/evidence.py` | 항목별 커버리지를 **정확한 identity + source_type + revision + 실제 본문**으로 판정(아래 21.2) |
| `app/workflow/runtime.py` | `WorkflowRunResult.partial/partial_reasons/missing_references`, `_RunContext.partial_state()`, 체크포인트 metadata에 투영 저장, `get()`·`_stored_result()`·`workflow.completed`가 같은 투영 사용 |
| `app/workflow/checkpoint.py` | `public_view()`가 `sources`/`evidence_coverage`/`partial`/`partial_reasons`/`missing_references` 복원 |
| `app/api/agent.py` | `_workflow_run_response`가 REST에서 `sources`/`evidence_coverage`/`partial_reasons`/`missing_references` 반환, `_create_workflow_run` 응답에 `partial` 추가, `_sources_from_references`의 `requested`→`requested_refs` 오기 교정, `_declared_source_view` 추가 |
| `app/api/workflow.py` | `MCPServerBody.working_dir` → `MCPServerConfig` 전달 |
| `tests/test_r3_fix05_closure.py` | 신규 22건(아래 21.7) |
| `tests/test_r2_integration_cp05.py` | `xfail(strict)` 2건 제거(대체 계약 테스트로 이동) |
| `tests/test_r3_fix04_gate.py` | `test_r21_validation_derives_the_coverage_counters`의 hit에 본문(`excerpt`) 추가 — 21.2의 본문 검증에 맞춘 픽스처 보강(검증 의도 불변) |

### 21.1 FIX-05-1 Sandbox 보호 경로 상위·하위·symlink 검증

기존 구현은 `_under_dirs(실경로, 보호목록)`만 봤다. 즉 **선언 경로가 보호 경로 안에 있을 때**만
거부했고, 저장소 루트·`/`·홈 상위 디렉터리처럼 보호 경로를 **포함하는 상위 디렉터리**를
`--ro-bind`하면 `data/*.db`·자격증명·타 워크스페이스가 그대로 노출됐다. 이제 모든 선언 경로는
`realpath`로 symlink를 해소한 뒤 양방향으로 비교한다.

| 판정 | 의미 | 결과 |
|---|---|---|
| `protected` | 경로가 보호 경로 그 자체 | `mcp_resource_path_forbidden` |
| `descendant` | 보호 경로 내부 | `mcp_resource_path_forbidden` |
| `ancestor` | 경로 내부에 보호 경로가 존재(상위 마운트) | `mcp_resource_path_forbidden` |
| `None` | 무관 | 노출 허용 |

- `resource_roots`: 샌드박스 argv 생성 시(`sandbox_read_paths`)와 **등록 시**(`MCPServerConfig`) 모두
  검사한다. 등록 시에는 디렉터리 존재를 요구하지 않고(생성 전 선언 허용), 시작 시 존재를 재검증한다.
- `working_dir`: 실제 자식 프로세스 cwd이며 샌드박스에 read-write로 바인딩되므로 같은 3방향 검사를
  등록 시(`MCPServerConfig.working_dir`)·시작 시(`validate_workdir`) 두 번 한다. 상대 경로는
  `mcp_workdir_relative_forbidden`으로 거부한다.
- `workdir_root`: 개인 작업 디렉터리를 만드는 부모 경로이므로 **자기 자신이 보호 경로이거나 그
  내부**일 때만 거부한다(그 안에 새 디렉터리를 만드는 것뿐 상위 마운트가 아니다 — 근거를 여기 남긴다).
- symlink: 예) `share -> <repo>` 선언은 `realpath` 후 `ancestor`로 판정되어 거부된다.
- 실제 샌드박스 자식은 여전히 최소 노출 목록(인터프리터 디렉터리, `/usr/lib*`, `/etc`의 짧은 파일
  목록, 선언된 `resource_roots`, 개인 workdir)만 본다.

### 21.2 FIX-05-2 Evidence Coverage — 정확한 Document ID / Source Type / Revision / 본문

`WorkflowEvidenceTracker`가 hit를 선언 소스에 귀속시킬 때 다음 4가지를 모두 만족해야 `covered`다.
(부분 일치는 채택하지 않는다 — `policy-2024-draft`가 `policy-2024` 선언을 채우지 않는다.)

| 검사 | 규칙 | 불일치 시 |
|---|---|---|
| Document ID | hit의 `document_id`/`doc_id`/`file_id`/`path`/`name`/`document.*`와 선언의 `id`/`file_id`/`document_id`/`title`/`name`/`path` 중 **완전 일치**(substring 금지, `hit_id`/`chunk_id`는 신원이 아님) | `missing` |
| Source Type | hit의 `namespace`/`source_type`/`kind`가 있으면 선언 `kind`와 일치해야 함. 정규화: `workspace`≡`workspace_file`, `attachment`≡`session_attachment`, `agtools`→`workspace_file` | `failed` + `source_type_mismatch` |
| Revision | 양쪽에 revision이 있으면 동일해야 함 | `failed` + `revision_mismatch` |
| 본문 근거 | `excerpt`/`snippet`/`text`/`content`/`quote` 중 비어있지 않거나 `citation_ref`/`citation_id` 존재 **(§22.3에서 강화: `citation_ref` 단독은 근거가 아니다)** | `failed` + `evidence_body_missing` |

- 보존: `entries[].reference`는 `source_type`/`document_id`/`name`/**`revision`**/`citation_ref`를 그대로
  담고, 선언에 revision이 없으면 실제로 읽은 hit의 revision을 채택한다. `citation_ref`는
  `<source_type>:<document_id>@<revision>`(R2.1 규약), `citation_refs`에 hit의 citation id를 모은다.
- 보고: `missing_references`/`reasons`의 키도 같은 citation_ref 형태로 통일했다(REST 의 `partial_reasons`
  키와 SSE·체크포인트가 같은 문자열을 쓴다).
- `app/knowledge/references.py`의 `EvidenceCoverage`/`compute_coverage`/`DocumentReference`로 직렬화할 때
  revision을 전달하므로, 계약 타입 경로에서도 revision 이 보존된다(문서 ID 형태가 R2.1 패턴과 맞지 않는
  경로형 ID는 기존대로 fallback JSON — 동작 불변).
- AGPilot0006 `dk/v1` `SearchResponse`(`document{namespace,document_id,revision}` + `excerpt` +
  `citation.citation_id`)를 `RuntimeOfficeAdapter._unwrap_knowledge_search`가
  `document_id/namespace/revision/snippet/citation_ref`로 매핑하므로 위 4검사가 그대로 성립한다(21.6에서 실측).

### 21.3 FIX-05-3 Partial 상태 일관성 (REST / SSE / Checkpoint / UI)

REST `POST /agent/workflows/runs`, `GET /agent/workflows/runs/{id}`, SSE `workflow.completed`,
`GET /agent/runs/{id}`, 체크포인트 (`metadata` + `public_view()`)가 **같은 5개 키**를 같은 값으로 싣는다.

| 키 | 값의 원천 |
|---|---|
| `partial` | `evidence_coverage.complete is False` 이고 요청 소스가 1건 이상이며 run이 `completed`일 때만 `true` |
| `partial_reasons` | `evidence_coverage.reasons` (citation_ref → 사유) |
| `missing_references` | `evidence_coverage.missing_references` |
| `evidence_coverage` | R2.1 `EvidenceCoverage.for_report()` (또는 fallback JSON) |
| `sources` | 선언된 `context.sources` (클라이언트가 보낸 그대로) |

- 상태 어휘만 다르다: 워크플로 체크포인트는 `completed`(고정), SSE 터미널 프레임은
  `status=completed` + `terminal_status=partial|completed`, 에이전트 뷰는 `status=partial`. 같은 run이
  두 어휘로 다르게 보이지 않도록 `partial`/`partial_reasons`를 항상 함께 싣는다.
- 저장: `_build_checkpoint`가 `partial_state()`를 `metadata`에 기록하고 `public_view()`가 그대로 복원한다.
  다른 store 인스턴스(파일 백엔드)로 다시 읽어도, 완료된 run의 `/resume`(`_stored_result`)도 같은 값을 낸다.
- 이전 누락 교정: `_workflow_run_response`는 `sources`/`evidence_coverage`/`partial_reasons`를 아예 싣지
  않았고, `_stored_result`는 `sources`/`evidence_coverage`를 빈 값으로 되돌렸다. 둘 다 위 투영으로 통일.

### 21.4 FIX-05-4 HOTFIX-08B XFAIL 2건 대체

`tests/test_r2_integration_cp05.py`의 `xfail(strict)` 1개(파라미터 2케이스)를 제거하고, 동등한 **PASS**
계약 테스트 2건을 `tests/test_r3_fix05_closure.py`에 두었다. `xfail` 잔존 0건.

| 대체 테스트 | 보존/대체 내용 |
|---|---|
| `test_source_refs_bind_a_real_upload_and_cover_both_documents` | 실제로 업로드한 첨부를 `source_refs`(08B 클라이언트 필드)로 지정하면 conversation 바인딩을 통과해 두 문서가 모두 읽히고, `evidence_coverage`(covered=2, complete=true, `partial=false`, `missing_references=[]`)와 `sources`가 응답에 실린다(08B `sources` 기능 보존) |
| `test_source_refs_keep_partial_reasons_and_refuse_an_unbound_attachment` | 근거를 못 찾은 선언 소스는 `partial` + `partial_reasons`(citation_ref 키)로 정직하게 보고되고 답변은 그대로 전달되며, 업로드되지 않은 첨부 id는 R2.1 규칙대로 422로 거부된다(08B의 무바인딩 수용 대체) |

이 과정에서 `_sources_from_references`가 R2.1 필드명(`requested_refs`)이 아니라 존재하지 않는
`requested`를 읽어 **08B `sources`가 항상 빈 배열**로 나가던 통합 회귀를 발견해 교정했다(21.0 표).

### 21.5 FIX-05-5 R2.1 실제 Office/RAG Capability 연결 확인

| 확인 항목 | 결과 |
|---|---|
| AGPilot0006 `98113bc` → `1dd46f2` | `1dd46f2`는 `docs/r21/MIGRATION_ROLLBACK.md`에 cross-service wire smoke(12/12) 증빙을 추가한 **문서 커밋**. `dk/v1` 라우트·스키마·`r3-capability/v1` 매니페스트 변경 없음 |
| AGPilot0010 `0fde95d` → `e317130` | `e317130`은 `docs/R21_CAPABILITIES.md`에 snapshot baseline 상태를 기록한 **문서 커밋**. `r3-gateway/v1` 계약 변경 없음 |
| `office_adapter.py` | `ENDPOINTS["workspace.rag.search"]="/api/v1/knowledge/search"`, `KNOWLEDGE_CONTRACT="dk/v1"`, `AGTOOLS_ENDPOINT_OVERRIDES`(문서 단위 `/{doc_id}/search`, 봉투 유지) 그대로 유효 |
| `dk/v1` 요청 | `_knowledge_search_body()`가 만든 body가 `FederatedSearchRequest`로 **검증 통과**(query/mode/top_k/filters/workspace_id/conversation_id/sources, `capability` 봉투 없음) — 테스트로 고정 |
| `dk/v1` 응답 | 실제 `SearchResponse.model_dump()`를 `_unwrap_knowledge_search`→`WorkflowEvidenceTracker`로 통과시켜 `document_id`·`revision`·`excerpt`·`citation_id`가 정확히 커버리지에 반영됨을 확인 |
| `capability_scope.py` | `ScopedCapabilityIndex.office_capabilities()`가 어댑터가 실제 제공하는 capability만 노출(`workspace.rag.search` O, `office.xlsx.analyze` X → `capability_not_provided_by_runtime`) |

### 21.6 필수 통합 시나리오

`test_a_real_office_workflow_cites_evidence_and_gates_the_write` 1건이 아래를 연속으로 증명한다.

1. 실제 `RuntimeOfficeAdapter`(dk/v1, mock transport)로 `workspace.rag.search` 실행 → `covered=1`,
   `citation_ref=workspace_file:clm_001@2`, `partial=false`.
2. `workspace.file.write` 단계가 `approval_required`로 `awaiting_approval`(202)에 멈추고 **호출은
   발생하지 않음**(`/api/v1/workspace/files` 미호출).
3. `/approve`(사람 principal) → 토큰으로 `/resume` → `completed`, 쓰기 1회 발생, 완료 후에도 같은
   evidence 유지.
4. 권한 격리: 다른 tenant/owner는 `authorize_run` 404, `runtime.get` `ScopeViolation`.

### 21.7 검증 증빙 (2026-11-29, integration/r3-handoff-candidate)

```
$ /workspace/.venv-r2canvas/bin/python -m pytest \
    tests/test_r3_engines.py tests/test_r3_workflow_acceptance.py \
    tests/test_r3_fix01_hardening.py tests/test_r3_fix02_closure.py \
    tests/test_r3_fix03_hardening.py tests/test_r3_fix04_gate.py \
    tests/test_r3_fix05_closure.py -q
346 passed

$ /workspace/.venv-r2canvas/bin/python -m pytest \
    tests/test_r2_integration_cp05.py tests/test_r21_unified_references.py \
    tests/test_r21_knowledge_federation.py tests/test_r21_contract_conformance.py -q
47 passed, 1 skipped        # CP05 17 passed, xfail 0

$ /workspace/.venv-r2canvas/bin/python -m pytest -q
800 passed, 1 skipped, 1 failed, 0 xfailed
# 유일한 실패 = 선행 결함 test_r1_2_final_addendum::test_add_02 (bootstrap.py:41 _DummyNoop.create,
#   5dbe010 이전부터 존재, R3 범위 밖 — §20.7과 동일)
```

FIX-05 항목 ↔ 테스트 (`tests/test_r3_fix05_closure.py`, 22건):

| 항목 | 테스트 |
|---|---|
| 21.1 Sandbox 상위/하위/symlink | `TestFix05SandboxProtectedPaths` (7) — 상위 디렉터리·보호경로 자체·symlink·작업 디렉터리(2경로)·등록 시 resource_root·등록 시 working_dir(상대경로 포함)·정상 root 노출·transport cwd 거부 |
| 21.2 Evidence 정확성 | `TestFix05EvidenceIdentity` (5) — exact identity·source_type·revision(불일치/일치 시 citation_ref)·본문 없음·citation_ref만 있는 경우 |
| 21.3 Partial 일관성 | `TestFix05PartialConsistency` (3) — 5키 전 표면 일치(SSE 터미널 포함)·체크포인트 복원/`_stored_result`·완전 커버 시 partial=false |
| 21.4 XFAIL 대체 | `test_source_refs_bind_…` (1), `test_source_refs_keep_partial_…` (1) |
| 21.5 Office/RAG 연결 | `TestFix05OfficeRagIntegration` (4) — dk/v1 요청 검증·실제 응답→커버리지·capability 스코프·통합 시나리오 |

### 21.8 남은 항목 (정직한 미완)

1. **bwrap 실기동** — 이 컨테이너는 `confines_reads=false`라 read-confining 샌드박스 경로는 여전히
   fail-closed 페인만 실측했다(§20.8-4 유지). 다만 선언 경로 검증(21.1)은 샌드박스 유무와 무관하게 실행된다.
2. **저널 영속성** — `EventJournal`은 프로세스 메모리(§20.8-2 유지). 재시작 후 재연결은 410 → 스냅샷 폴백.
3. **R2.1 운영 라우트 개통** — `/api/v1/knowledge/search`가 `AGCORE_KNOWLEDGE_ALLOWED_SERVICES`에
   AGCore 서비스를 포함해야 실제 호출이 통과한다(배포 설정, §20.8-5 유지). 이번 실측은 계약·어댑터 경로까지다.
4. **HD2AI Workflow UI(AGPilot0011)** — `partial`/`partial_reasons` 5키를 화면에 매핑하는 작업은 HD2AI
   범위다(§18.9-2 유지). AGCore는 값만 계약대로 노출한다.
5. **`agtools` namespace 해석** — 관리 업로드 문서(`namespace=agtools`)는 `workspace_file` 선언으로
   커버한다고 정규화했다. 배포가 `agtools` 문서를 `session_attachment`로 선언하는 경우는 miss로
   보고된다(fail-closed, 필요 시 후속 조정).

## 22. WO-INT-01 — Unified Engine Final Integration (2026-11-29)

`integration/r3-handoff-candidate`(base `333cc6b`)에서 AGCore(`AGPilot0005`) 쪽 통합 6개
필수 항목을 종결했다. 신규 기능 개발·`main` 병합·운영 배포는 하지 않았고, 임시 worktree
`worktrees/r3/agcore-int01`에서만 작업했다(원본 `worktrees/r3/AGPilot0005`는 무수정).

### 22.0 신규/변경 파일

| 파일 | 변경 |
|---|---|
| `app/workflow/office_adapter.py` | `service_roots`(이중 루트) 추가, `CAPABILITY_SERVICE`/`SERVICE_PROVIDED_CAPABILITIES`/`CAPABILITY_MANIFEST_PATH` 신설, `root_for()`·`service_root_report()`·`discover_capabilities()`·`refresh_capabilities()` 추가, `availability()`가 소유 서비스 루트 유무를 구분, `health()`가 서비스별 확인. `base_url` 단일 루트는 FIX-08 동작 그대로 보존 |
| `app/api/workflow.py` | `_office_service_roots()`(env `AGCORE_R3_OFFICE_AGCORE_URL`·`AGCORE_R3_OFFICE_AGTOOLS_URL`) → `get_office_adapter(service_roots=…)` |
| `app/workflow/evidence.py` | hit 본문(`excerpt`/`snippet`/`text`/`content`/`quote`)이 없으면 `evidence_body_missing`으로 **항상** 차단. `citation_ref` 단독으로는 `covered`가 될 수 없음 |
| `app/workflow/isolation.py` | `validate_allowed_root()` 신설, `validate_exec_arguments()`가 `script_roots` 자체와 **인자 경로**(`/x/y`, `--key=/x/y`)를 `protected_overlap`으로 검사, `validate_command(protected=…)`, `sandbox_read_paths()` 최종 허용목록을 양방향 필터 |
| `app/workflow/mcp.py` | 등록 시 `script_roots`·`trusted_bin_dirs`도 `validate_allowed_root`로 검증 |
| `app/workflow/transport.py` | 시작 시 선언된 `trusted_bin_dirs` 검증, `validate_exec_arguments(protected=…)` 전달 |
| `tests/test_r3_int01_office_integration.py` | 신규 10건 — 실 FastAPI 라우트 + 이중 루트 라우팅/매니페스트 discovery/승인 게이트/근거 인용/partial/권한 격리/장애 |
| `tests/test_r3_int01_sandbox_paths.py` | 신규 29건 — 허용 경로 전수(허용목록 7종 × 보호경로 3방향) |
| `tests/test_r21_gateway_contract.py` | 신규 8건 — AGPilot0010 `f1d3b12` 계약 대조 |
| `tests/fixtures/gateway_knowledge_payload.json` | AGPilot0010 `capabilities.build_snapshot()`+`knowledge_payload()`를 **실행**해 생성한 페이로드(교차 저장소 계약 고정) |
| `tests/test_r3_fix05_closure.py` | `test_a_citation_reference_alone_counts_as_a_body` → `…_is_never_evidence`(22.3 규칙으로 교체) |

### 22.1 Mandatory #1 — 최신 R2.1 교정본 통합

`origin/feat/r21-document-knowledge-engine`(`8fbc0fd`)을 `integration/r3-handoff-candidate`에
`--no-ff`로 병합(merge `6f43f48`). **충돌 0건**, 자동 병합(`ort`)으로 R3/FIX-05 구현과 공존.

| 항목 | 결과 |
|---|---|
| 신규 파일 | `app/knowledge/r3_bridge.py`(AGCORE `POST /api/v1/workspace/files`, `GET /api/v1/r3/office/capabilities`), `docs/r21/FIX01_FIX04_FIX06_AGCore.md`, R2.1 테스트 3종 |
| 변경 파일 | `app/workspace/embedding.py`(실 Gateway 임베딩), `app/knowledge/{providers,service}.py`, `app/main.py`(라우터 1줄), `app/workspace/{config,indexer}.py` |
| R3 회귀 | 병합 직후 전체 스위트 `822 passed, 1 skipped, 1 failed` — 실패 1건은 `333cc6b`에서도 동일하게 실패하는 선행 결함(`test_r1_2_final_addendum::test_add_02`, §20.7/§21.7과 동일) |
| 이전 병합 대비 | `e27daf9`에서 병합했던 `60a163f` 이후 R2.1 커밋 1건(`8fbc0fd`)만 추가되었고, 그 커밋이 `r3_bridge`·`embedding`·`indexer`를 추가/수정한다 |

### 22.2 Mandatory #2·#6 — 이중 서비스 라우팅과 실 연동 통합 테스트

한 개의 HTTP 루트로는 두 서비스를 섬길 수 없다(상태·신원 규칙이 다르다). 어댑터는 역량별
**소유 서비스**로 라우팅한다.

| Capability | 소유 | 실제 라우트 | 계약 |
|---|---|---|---|
| `workspace.rag.search` | AGCore | `POST /api/v1/knowledge/search` | `dk/v1` |
| `workspace.file.write` | AGCore | `POST /api/v1/workspace/files` | `r3-office/v1` |
| `office.xlsx.analyze` | AGTools | `POST /api/v1/xlsx/analyze` | `r3-office/v1` |
| `office.docx.compare` | AGTools | `POST /api/v1/docx/compare` | `r3-office/v1` |
| `office.pptx.generate` | AGTools | `POST /api/v1/pptx/generate` | `r3-office/v1` |

- **신원**: 모든 요청에 `AdapterCallScope.headers()`의 `X-HD2Lab-User`/`X-HD2Lab-Tenant`
  (+ `-Service`/`-Workspace`/`-Conversation`, 선택적 `Authorization`)가 실린다. 스텝 본문에서
  파생되지 않는다. AGCore `/api/v1/workspace/files`·`/api/v1/knowledge/search`는
  `resolve_caller_scope()`가 같은 헤더를 읽고, AGTools `caller_context()`의 `X-HD2Lab-*`
  별칭도 같은 이름이다.
- **교차 라우팅 금지**: 소유 서비스 루트가 설정되지 않으면 다른 루트로 보내지 않고
  `available=false` + `detail="service_root_not_configured:<service>"`, 호출 시
  `OfficeAdapterUnavailable("capability_unavailable")`. 단일 `base_url`만 준 (구)배포는
  FIX-08 동작(`AGTOOLS_PROVIDED_CAPABILITIES`)을 그대로 유지한다.
- **매니페스트 확인**: `discover_capabilities(call_scope=…)`가 각 루트의
  `GET /api/v1/r3/office/capabilities`를 읽어 `provided`/`elsewhere`를 대조한다. 소유권이
  다른 역량을 광고하는 루트는 `ignored`로 버리고, `refresh_capabilities()`는 확인된 교집합만
  채택한다(fail-closed). 인증이 필요한 매니페스트이므로 호출자 scope를 함께 넘긴다.
- **워크스페이스 검증**: `workspace.*` 호출은 여전히 AGCore `WorkspaceManager.ensure_open()`으로
  소유·테넌트·서비스 격리를 확인한 뒤에만 나간다(`service_isolation` 포함).

통합 테스트(10건)는 AGCore 쪽을 **실제 FastAPI 라우트**(`app.knowledge.api` + `app.knowledge.r3_bridge`)로
`httpx.ASGITransport`를 통해 호출하고, 실제 `WorkspaceRuntime`/인덱서를 쓴다. AGTools 쪽은
`AGPilot0006 ec158fe app/api/v1/r3_office.py`의 경로·`{"capability","params"}` 봉투·capability echo·
신원 헤더 별칭·신원 기반 소유권을 그대로 재현한 와이어 더블로 검증한다(구현측 증빙은 AGTools
저장소 자체 스위트가 소유).

| 증명 | 테스트 |
|---|---|
| 역량별 소유 루트/엔드포인트 | `test_every_capability_is_routed_to_the_service_that_owns_it` |
| 소유 루트 없음 → 우회 없이 unavailable | `test_a_missing_owner_root_is_unavailable_and_never_cross_routed` |
| 매니페스트 사칭 무시 / 실매니페스트 대조 | `test_a_service_may_not_claim_the_other_service_capability`, `test_discovery_confirms_the_real_manifests` |
| 실 AGCore 라우트에 쓰기(리비전·409·실 저장) | `test_workspace_write_lands_in_a_real_workspace_revision` |
| 실 `dk/v1` 검색 hit의 본문/리비전/인용 | `test_search_returns_the_real_dk_v1_hit_with_a_body` |
| 워크스페이스 귀속 거부(어댑터+라우트) | `test_a_foreign_workspace_is_refused_by_the_adapter_and_by_the_route` |
| 5단계 Office 워크플로: 승인 게이트 2회·근거 인용·partial=false·권한 격리 | `test_the_workflow_is_gated_cited_and_isolated` |
| 미확보 선언 소스 → partial (REST/agent 뷰 동일) | `test_a_declared_source_without_evidence_makes_the_run_partial` |
| AGTools 503 → `upstream_unavailable`로 단계 실패(가짜 결과 없음) | `test_a_service_outage_fails_the_step_instead_of_inventing_a_result` |

### 22.3 Mandatory #3 — 본문 근거 없는 Evidence Coverage 차단

`WorkflowEvidenceTracker._match()`의 마지막 판정을 **본문 필수**로 바꿨다.

```
before: if not hit["body"] and not hit["citation_ref"]:  → evidence_body_missing
after:  if not hit["body"]:                              → evidence_body_missing   (항상)
```

- `citation_ref`/`citation_id`는 **주소**일 뿐 근거가 아니다. 주소만 있는 hit는 이제
  `failed` + `evidence_body_missing`이며 `complete=false`, `partial=true`,
  `missing_references=[<source_type>:<id>@<rev>]`, `reasons[key]="evidence_body_missing"`로 보고된다.
- 신원(document_id)은 맞고 본문만 없는 경우도 동일하다. 즉 `covered`를 만들려면 신원·타입·
  리비전·**본문** 네 조건을 모두 만족해야 한다.
- 동작 변경에 따라 FIX-05의 완화 테스트 1건을 `test_a_citation_reference_alone_is_never_evidence`
  로 교체했다(같은 hit에 `excerpt`가 있으면 `covered` + `citation_refs` 보존도 함께 고정).

### 22.4 Mandatory #4 — 샌드박스 허용 경로 전수 점검

FIX-05가 `resource_roots`/`working_dir`/`workdir_root`를 닫았지만, MCP 선언이 자식 프로세스에
넘기는 허용 경로는 그 셋이 전부가 아니었다. 다음을 전부 `protected_overlap()`(자기 자신·
내부·**상위**, symlink 해소 후 양방향)으로 검사한다.

| 허용 경로 | 적용 지점 | 위반 코드 |
|---|---|---|
| `resource_roots` | 등록 시 `MCPServerConfig`, 샌드박스 생성 시 `sandbox_read_paths` | `mcp_resource_path_forbidden` |
| `working_dir` | 등록 시 + 시작 시 `validate_workdir` | `mcp_resource_path_forbidden` |
| `workdir_root` | 등록 시(`protected`/`descendant`만 거부 — 새 하위 디렉터리만 바인딩), `create_sandbox_workdir` | `mcp_resource_path_forbidden` |
| **`script_roots`** (신규) | `validate_allowed_root(role="script_roots")` — 등록 시 `MCPServerConfig`, 매 시작 `validate_exec_arguments` | `mcp_resource_path_forbidden` / `mcp_allowed_path_relative_forbidden` |
| **`trusted_bin_dirs`** (신규) | `validate_allowed_root(role="trusted_bin_dirs")` — 등록 시, `StdioMCPClient` 시작 시 | 동일 |
| **MCP args 경로 인자** (신규) | `validate_exec_arguments` — 절대경로 인자 및 `--key=/abs/path` | `mcp_command_path_forbidden` |
| **`sandbox_read_paths` 최종 목록** (신규) | 후보(실행기 디렉터리·시스템 목록·선언 root) 전부 양방향 필터 | 해당 후보 제외(선언 root는 위에서 거부) |

`working_dir`은 read-write 바인딩이므로 상위까지 거부하고, `workdir_root`는 그 안에 새
디렉터리를 만드는 것뿐이므로 자기 자신/내부만 거부한다는 근거는 §21.1과 동일하게 유지한다.
전용 테스트 `tests/test_r3_int01_sandbox_paths.py` 29건이 허용목록별로 보호경로 3방향
(`protected`/`descendant`/`ancestor`)과 symlink, 상대경로, 정상 경로를 각각 확인한다.

### 22.5 Mandatory #5 — Gateway 인증·Embedding/Vision 계약 확인

AGPilot0010(`f1d3b12`, `a763ffb`)과 AGCore R2.1 클라이언트를 코드 수준에서 대조하고, Gateway의
`capabilities.py`를 **실제 실행**해 만든 페이로드를 픽스처로 고정했다.

| 계약 | Gateway (`AGPilot0010`) | AGCore (`app/workspace/embedding.py`) | 일치 |
|---|---|---|---|
| 모델 결정 | `knowledge_payload()["embedding_models"] = snapshot["embedding"]["models"]`(모델 id 문자열 목록) | `select_embedding_model()`이 첫 항목 채택, 하드코딩 없음 | O |
| 인증 | `caller(request, route)`: `Authorization: Bearer <route token>` (hmac 비교) | `embedding_gateway_token` → `Bearer` | O |
| 라우트 | `POST /internal/{route}/embeddings` | `{base}/internal/{route}/embeddings` | O |
| 요청 | `{"input":[…], "model": <선택>}` | `{"model": model_id, "input": […]}` | O |
| 배치 상한 | `MAX_TEXTS = 64` | `GATEWAY_MAX_BATCH = 64` | O |
| 응답 | `{"embeddings":[[…]], "dimensions": n, "usage":…}` | `_vectors_from_payload()`가 `embeddings`/`data[]` 모두 처리, `dimensions`가 index key 결정 | O |
| 실패 | 422/429/403 (EngineError) | `gateway_rate_limited`(429) / `gateway_http_<n>`, **재시도 없음**, 하이브리드는 keyword로 degrade + 사유 노출 | O |
| chat/status/limits | `/internal/{route}/chat/completions`·`/status`·`/limits` | `app/gateway/client.py` 동일 경로·Bearer | O |
| Vision | Gateway가 vision 모델(`payload["model"]`, `vision` capability)을 정하고 AGTools가 호출 | AGCore는 vision 클라이언트를 두지 않음(위임) — 모델명을 만들어내지 않음 | O(위임) |

`tests/test_r21_gateway_contract.py` 8건이 위 표의 AGCore 쪽을 고정하고,
`tests/fixtures/gateway_knowledge_payload.json`의 `_source`/`_how`에 출처(커밋·함수)를 남겼다.

### 22.6 Mandatory #7 — 기존 R2/R3 기능 보존 및 검증 증빙

```
$ /workspace/.venv-r2canvas/bin/python -m pytest -q tests/test_r3_int01_office_integration.py \
    tests/test_r3_int01_sandbox_paths.py tests/test_r21_gateway_contract.py
47 passed

$ /workspace/.venv-r2canvas/bin/python -m pytest -q \
    tests/test_r3_engines.py tests/test_r3_workflow_acceptance.py tests/test_r3_fix01_hardening.py \
    tests/test_r3_fix02_closure.py tests/test_r3_fix03_hardening.py tests/test_r3_fix04_gate.py \
    tests/test_r3_fix05_closure.py
346 passed

$ /workspace/.venv-r2canvas/bin/python -m pytest -q \
    tests/test_r2_integration_cp05.py tests/test_r21_unified_references.py \
    tests/test_r21_knowledge_federation.py tests/test_r21_contract_conformance.py \
    tests/test_r21_embedding_hybrid.py tests/test_r21_knowledge_isolation.py \
    tests/test_r21_r3_office_bridge.py
69 passed, 1 skipped

$ /workspace/.venv-r2canvas/bin/python -m pytest -q          # 전체
869 passed, 1 skipped, 1 failed, 0 xfailed
# 유일한 실패 = 선행 결함 test_r1_2_final_addendum::test_add_02 (bootstrap.py:41 _DummyNoop.create,
#   333cc6b 에서도 동일하게 실패 — R3 범위 밖, §20.7/§21.7과 동일). xfail 0건 유지.
```

### 22.7 남은 항목 (정직한 미완)

1. **AGTools 실프로세스 미기동** — 이 컨테이너의 Python 환경(`.venv-r2canvas`)에
   `python-docx`/`openpyxl`/`python-pptx`가 없어 AGTools 앱을 띄울 수 없다. AGTools 쪽은
   `ec158fe`의 라우트/봉투/헤더/소유권을 재현한 와이어 더블로 검증했고, **구현측 실측은
   AGTools 저장소의 자체 스위트 소유**다. 실서비스 간 스모크는 두 서비스를 함께 띄울 수 있는
   배포 환경에서 재확인이 필요하다.
2. **배포 설정** — 실호출에는 `AGCORE_R3_OFFICE_ADAPTER=runtime`,
   `AGCORE_R3_OFFICE_AGCORE_URL`, `AGCORE_R3_OFFICE_AGTOOLS_URL`(또는 구 단일 루트
   `AGCORE_AGTOOLS_BASE_URL`), 그리고 AGCore의 `AGCORE_KNOWLEDGE_ALLOWED_SERVICES`/
   `AGCORE_WORKSPACE_ALLOWED_SERVICES`에 호출 서비스 포함이 필요하다(§20.8-5 유지).
3. **bwrap 실기동** — 이 컨테이너는 read-confining 샌드박스 경로를 실측할 수 없어(§20.8-4),
   경로 검증 로직만 실행 검증했다.
4. **저널 영속성** — `EventJournal`은 여전히 프로세스 메모리(§20.8-2 유지).
5. **HD2AI Workflow UI(AGPilot0011)** — `partial`/`partial_reasons` 5키 화면 매핑은 HD2AI 범위.
6. **`app/workflow/rules.py`의 `workspace_root`** — 요청 `context.workspace_root`로 규칙 파일을
   읽는 경로가 남아 있다(이번 WO 지정 범위 `isolation.py`/`transport.py`/`mcp.py` 밖). 샌드박스/
   MCP 경로가 아니므로 손대지 않았고, 후속 WO에서 `protected_overlap` 적용 여부를 결정해야 한다.

---

# 21. WO-INT-02 WP-02~04 실프로세스 자격 검증 반영 (2026-11-29)

> 전체 결과·증빙·잔존 결함은 **`docs/r3/qualification/WP02_04_LIVE_QUALIFICATION.md`**에 있다.
> 아래는 본 계약 문서를 바꾸는 AGCore 측 변경만 정리한다(3-프로세스 Gateway+AGTools+AGCore 실 HTTP 검증에서 발견).

| # | 계약 영향 | 변경 |
|---|---|---|
| 21.1 | §17.6 승인 응답 | `WorkflowRunResult.pending_approval`에 `target`, `args_hash`, `reason`을 포함한다(이전에는 체크포인트에만 기록되고 응답에서 누락). Office 쓰기 단계는 `title`을 승인 대상으로 노출한다. |
| 21.2 | §10.1 artifacts | `store_artifacts`가 `artifact_id`뿐 아니라 **Office가 실제 생성한 `document_id`**(`checksum`, `name`)도 artifact로 수집한다. `kind`는 capability 두 번째 세그먼트(예: `pptx`). |
| 21.3 | R2.1 federation 정합 | `AgtoolsProvider`는 `FederatedSearchRequest` 전체가 아니라 **`dk/v1` `SearchRequest` 공통 필드만** 전송한다(AGTools `_Strict` 422 방지). |
| 21.4 | 신원 전파 | AGCore→AGTools 호출은 `X-Tenant-Id`와 함께 **검증된 `X-Owner-Id`**를 보낸다. 테넌트만 보내면 AGTools가 `default_user`로 판정해 호출자 문서를 조용히 놓친다. |

검증: `tests/test_wo_int_02_wp02_04_qualification.py` · `tests/test_wo_int_02_wp03_document_engines.py` ·
`tests/test_wo_int_02_wp04_workflows.py` (83건) + 전체 회귀 `977 passed, 1 skipped, 2 xfailed`.

---

# 22. WO-INT-02 WP-05~07 확장성·보안·안정성 자격 검증 반영 (2026-11-29)

> 전체 결과·실측 수치·미검증 항목은 **`docs/r3/qualification/WP05_07_SECURITY_STABILITY_REPORT.md`**,
> 실행 로그는 `docs/r3/qualification/pytest_wp05_07.txt`, 실측 원본은 `docs/r3/qualification/wp0507_metrics.json`에 있다.
> 기준 형상: AGCore `09b70be` · AGTools `11cd1e6` · Gateway `97e248b` (Gateway+AGTools+AGCore 실프로세스, provider만 stand-in).

## 22.1 계약 확인(변경 없음) — 이번 라운드에서 실측으로 확정된 조항

| 조항 | 확정 내용 |
|---|---|
| §7 Skills | discovery는 summary만(본문·참조 미로드), `load_skill` 1회 로드 후 캐시. skill grant는 호출자 보유 능력의 부분집합이며 grant 밖 tool은 `capability_not_in_skill_grant`. 참조 문서는 스킬 디렉터리 밖으로 나갈 수 없다. |
| §8 Rules | 4계층(System>Product>Workspace>Session) 해석, 보호 카테고리(auth/security/approval/data_isolation)는 하향 불가·차단 기록(`rule_conflicts_blocked`). deny>allow, 규칙 강제 승인은 `awaiting_approval`로 실제 실행을 멈춘다. DAG 예산은 `max_tool_calls_exceeded`, 규칙 예산은 Omni tool 루프에서 `rule_tool_budget_exceeded`. |
| §9 Hooks | 11개 이벤트, fail_closed는 이벤트·단계를 중단하고 fail_open은 실패를 기록하고 계속한다. shell/command 훅은 등록 단계에서 거부. event_id dedupe·재귀 차단·훅별 timeout 유효. |
| §11 MCP | 세션 수립(`Mcp-Session-Id`)·SSE 응답·`DELETE` 종료·재연결, allowlist 밖 tool 차단, 미승인 파괴적 tool은 승인 요구, 서버 스코프(tenant/owner/service)는 호출·조회 모두에 적용. 자격증명은 `credential_ref`로만 참조되고 자식 프로세스 환경에 서비스 비밀이 없다. DNS는 검증된 IP로 고정되고 3xx는 이탈 시도로 거부된다. |
| §12 Sandbox | **샌드박스가 없는 호스트에서는 stdio MCP를 실행하지 않는다**(프로세스 생성 전 `mcp_sandbox_unavailable`). production은 선언·전송 2중으로 unsandboxed opt-in을 거부한다. |
| §13 Data Integrity | Workspace 쓰기는 tmp→fsync→replace로 원자적이며, 리비전/콘텐츠 해시 불일치는 `revision_conflict`/`content_conflict`로 거부하고 원본 리비전을 보존한다. |
| §17 Gateway | Chat/SSE/Tool/Embedding/Vision/라우팅/한도/타임아웃/페이오버/인증 실패/중간 절단/컨텍스트·출력 한도/토큰 계측이 계약대로 동작함을 실프로세스로 측정(p50 26.4 ms 비스트림 / 22.1 ms 스트림, n=15, 로컬 stand-in). |

## 22.2 계약 위반 상태로 확인된 결함 (수정은 소유 저장소 후속 WO)

| ID | 계약 영향 | 현상 |
|---|---|---|
| QP-11 | §11 관리자 경계 | 비운영 배포에서 reverse proxy 인증 일반 사용자(role=user)가 MCP 서버 등록/삭제 가능(`auth_source=dev_local` 라벨 → `require_mcp_admin` 통과). production은 403. |
| QP-12 | §11 테넌트 격리 | MCP 서버 삭제가 owner/tenant 스코프를 무시(타 owner admin이 200으로 삭제). 목록/호출은 스코프 적용. |
| QP-13 | §10.1/§16 신뢰 경계 | 워크스페이스 문서 본문이 프롬프트·컨텍스트로 갈 때 untrusted 표식이 없다(MCP 결과에만 guard 적용). |
| QP-14 | §13 원자성·오류 계약 | 동시 업로드 경합의 패자가 typed `revision_conflict` 대신 **HTTP 500**(`IntegrityError`). 데이터 손상은 없음(유니크 제약). |
| QP-15 | §14 RAG | 세션 첨부가 파싱만 되고 knowledge 인덱스에 없어 `sources=["session_attachment"]` 검색이 자기 대화에서도 0건. |
| QP-16 | §13/§22.1 원자성 | 같은 신규 폴더를 동시에 만드는 병렬 쓰기가 `create_folder` check-then-insert 경합으로 500(`uq_file_name`). |
| QP-17 | §17.6/§13 오류 계약 | 손상 체크포인트 조회가 `{detail:{code}}` 형식이 아닌 bare 500. |
| QP-18 | §17 장애 표면화 | 개발 기본값 `AGCORE_ALLOW_MOCK_FALLBACK=true`에서 Gateway 오류가 고정 인사말로 대체되어 `completed`로 보고됨(production 강제 차단). 본 자격 스택은 `false`로 측정. |

## 22.3 판정

| 게이트 | 판정 |
|---|---|
| WP-05 Unified Extensibility | **PASS** (QP-11·QP-12는 MCP 관리 표면 한정 CONDITIONAL) |
| WP-06 Security & Data Integrity | **CONDITIONAL** (QP-13 P1, QP-14/15/17 P2) |
| WP-07 Gateway & Runtime Stability | **PASS** (실측: p50/p95·RSS·CPU·동시성·재시작·취소) |

검증: `tests/test_wo_int_02_wp05_extensibility.py` · `tests/test_wo_int_02_wp06_security_integrity.py` ·
`tests/test_wo_int_02_wp07_stability.py` (139 passed, 6 xfailed, 1 xpassed) + 전체 회귀 `1116 passed, 1 skipped, 8 xfailed`.

---

# 23. WO-INT-02 WP-10 — 최종 회귀·잔존 결함 종결·릴리스 게이트 (2026-11-29)

> 상세: **`docs/r3/qualification/WP10_CODEX_HANDOFF_AND_RELEASE_GATE.md`**,
> 릴리스 형상: `docs/r3/R3_RELEASE_MANIFEST.{json,md}`, 실행 로그: `docs/r3/qualification/pytest_wp10_final.txt`,
> 실측 원본: `docs/r3/qualification/wp10_metrics.json`.
> 기준 형상: AGCore `37c9c26` + WP-10 커밋 `9b74080` · AGTools `fd12642` · Gateway `97e248b` · HD2AI `1624ca8`.

## 23.1 계약 변경 (additive)

| 조항 | 변경 | 근거 |
|---|---|---|
| §11 MCP 관리 표면 | **reverse proxy 경유 호출자는 운영·비운영 모두 `auth_source="trusted_proxy"`** — `dev_local`은 in-process ASGI TestClient 전용. 관리 게이트 위반은 `403 mcp_admin_required` 봉투로 응답(이전에는 `ScopeViolation`이 500으로 샜다). 서버 **삭제**도 등록과 같은 스코프 검사(tenant+owner+service/shared)를 통과해야 하며, 범위 밖은 존재 여부를 숨기는 `404 mcp_server_not_found` | QP-11·QP-12 |
| §10.1/§16 신뢰 경계 | 워크스페이스 `/context` 응답의 각 문서 블록은 `<<<UNTRUSTED_DATA source="workspace:<file>" trust="untrusted">>>` … `<<<END_UNTRUSTED_DATA>>>` 경계 안에 들어가고, 응답에 `excerpts[]`(블록별 `untrusted=true`, `trust`, `injection_suspected`, `injection_matches`)와 `untrusted_data=true`가 추가된다. knowledge federated context도 같은 경계를 쓴다(와이어 필드 추가 없음) | QP-13 |
| §13 원자성·오류 계약 | 워크스페이스 파일 쓰기의 **리비전 조회→blob→메타데이터**가 워크스페이스 임계구역 하나에서 일어나고, 유니크 제약으로 판명되는 경합은 `409 revision_conflict`(expected/current) / `409 file_exists`(동시 생성)로 변환된다. HTTP 500은 없다 | QP-14·QP-16 |
| §17.6/§13 오류 계약 | 손상 체크포인트 payload는 **`422 {detail:{code:"checkpoint_corrupted", retryable:false, context:{run_id, recovery:"restore_from_backup_or_abandon_run"}}}`**. 원본 바이트는 수정하지 않는다(운영자 조사용). `exists()`는 "행은 존재"로 True 유지 | QP-17 |
| §11 오류표 | `403 mcp_admin_required`, `404 mcp_server_not_found`(스코프 밖), `422 checkpoint_corrupted`, `409 revision_conflict`/`file_exists`(동시 쓰기)를 계약 코드로 명시 | — |

## 23.2 결함 종결 상태 (WP-10 시점)

| ID | 심각도 | 상태 | 확인 |
|---|---|---|---|
| QP-06 | P1 | **CLOSED** (AGTools `fd12642`) | xfail → PASS |
| QP-07 | P2 | **CLOSED** (AGTools `fd12642`) | xfail → PASS |
| QP-11 | P1 | **CLOSED** | 등록 403, production/비production 동일 |
| QP-12 | P2 | **CLOSED** | 타 owner admin 삭제 404 |
| QP-13 | P1 | **CLOSED** | `UNTRUSTED_DATA` 경계 + `excerpts[].untrusted` |
| QP-14 | P2 | **CLOSED** | 8동시×3라운드 전원 < 500 |
| QP-16 | P2 | **CLOSED** (QP-14 임계구역의 부수 효과) | 8동시 폴더 생성 200 |
| QP-17 | P2 | **CLOSED** | 422 구조화 봉투 |
| QP-15 | P2 | **OPEN** — AGTools 세션 첨부 knowledge 인제스트 필요 | strict xfail 1건 |
| QP-18 | P2(개발) | **OPEN** — mock 폴백 기본값 정책 결정 필요 | 운영은 코드 강제 차단 |

## 23.3 WP-10 판정

| 게이트 | 판정 |
|---|---|
| WP-05 Unified Extensibility | **PASS** (QP-11·QP-12 종결로 CONDITIONAL 해제) |
| WP-06 Security & Data Integrity | **PASS** (QP-13·14·17 종결, 기능 결함 QP-15만 잔존) |
| WP-07 Gateway & Runtime Stability | **PASS (실측)** (QP-14·QP-16 종결) |
| G7 실브라우저 E2E · G8 운영 형상 | **NOT TESTED** (환경 제약, 인수 문서 §7.1) |

**Release Readiness: CONDITIONAL** — 코드·계약·회귀는 통과. 실브라우저 390px E2E, 실 외부 모델,
`bwrap` 실샌드박스, ARM64/Windows는 이 컨테이너에서 실행할 수 없어 미검증으로 남긴다.

검증: AGCore 전체 `1125 passed, 1 xfailed, 0 skipped` (204.57s) · AGTools `147 passed` ·
Gateway `83 passed, 2 skipped` · HD2AI admin `187/187`·beta `18/18`(둘 다 `tsc -b`/`vite build` exit 0).
교차 대조: `tests/test_r21_contract_conformance.py` `13 passed` (`dk/v1` AGCore↔AGTools, `QUAL_AGTOOLS_ROOT`
해석으로 이번 라운드부터 실제 실행). 하네스: 삭제된 `qual-live-*`/`qual-gw-07` 경로 의존 제거 —
env 미설정 시 `FileNotFoundError`가 아니라 필요한 리비전과 생성 명령을 담은 skip.
