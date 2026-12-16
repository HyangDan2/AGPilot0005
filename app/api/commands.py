"""WO-R33 WP-07: the unified slash command registry (``GET /api/v1/commands``).

One registry for every client: each command has metadata (group, title, usage, arguments,
examples), a **real handler** (what the client must call — an agent run, a workflow-library run,
the verification API, the learning API, the customisation panel…) and an **availability** worked
out for *this* caller from the same policy the handler is subject to (tool profile, workspace
binding, renderer/vision capability).  An unavailable command is listed with its reason; nothing
here grants anything — the handler is still authorised when it runs.

Dynamic discovery: ``/workflow`` lists the workflow definitions this caller can run, ``/skill``
the skills of the Library plus the bound workspace, ``/mcp`` the servers this caller can see.
"""
from __future__ import annotations

import logging

from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Query

from app.core.auth import ExecutionScope, require_authenticated_caller

logger = logging.getLogger(__name__)
router = APIRouter(tags=["commands"])

COMMANDS: List[Dict[str, Any]] = [
    # -- execution ------------------------------------------------------------------------
    {"name": "web", "group": "execution", "title": "웹 검색", "usage": "/web <질문>",
     "description": "실시간 웹 검색으로 최신 정보를 찾아 출처와 함께 답합니다.",
     "handler": {"kind": "agent_run", "tools": ["web.search"]}, "requires": {"tools_any": ["web.search"]},
     "examples": ["/web 오늘 한국 증시 주요 뉴스"]},
    {"name": "fetch", "group": "execution", "title": "웹 페이지 읽기", "usage": "/fetch <URL> <요청>",
     "description": "지정한 URL의 본문을 읽어 요약·분석합니다.",
     "handler": {"kind": "agent_run", "tools": ["web.fetch"]}, "requires": {"tools_any": ["web.fetch"]},
     "examples": ["/fetch https://example.com 핵심 요약"]},
    {"name": "doc", "group": "execution", "title": "문서 분석", "usage": "/doc <질문>",
     "description": "첨부·Workspace 문서의 구조를 읽고 근거와 함께 답합니다.",
     "handler": {"kind": "agent_run", "tools": ["document.search", "workspace.retrieve"]},
     "requires": {"tools_any": ["document.search", "document.get_outline", "workspace.retrieve"]},
     "examples": ["/doc 이 보고서의 매출 추이 요약"]},
    {"name": "rag", "group": "execution", "title": "근거 검색", "usage": "/rag <주제>",
     "description": "첨부 문서와 Workspace에서 관련 문단을 검색합니다.",
     "handler": {"kind": "agent_run", "tools": ["workspace.retrieve", "document.search"]},
     "requires": {"tools_any": ["workspace.retrieve", "document.search"]}, "examples": ["/rag 계약 위약금 조항"]},
    {"name": "agent", "group": "execution", "title": "다단계 작업", "usage": "/agent <목표>",
     "description": "계획을 세우고 승인·체크포인트가 있는 워크플로로 실행합니다.",
     "handler": {"kind": "agent_run", "execution_mode": "workflow"}, "requires": {"workflow": True},
     "examples": ["/agent 자료를 비교 분석해 보고서로 저장"]},
    {"name": "workflow", "group": "execution", "title": "워크플로 실행", "usage": "/workflow <이름>",
     "description": "저장된 워크플로(기본 제공·프로젝트)를 입력값과 함께 실행합니다.",
     "handler": {"kind": "agent_run", "endpoint": "/api/v1/agent/runs", "workflow_reference": True},
     "requires": {"workflow": True}, "dynamic": "workflows", "examples": ["/workflow report-generation"]},
    {"name": "skill", "group": "execution", "title": "스킬 사용", "usage": "/skill <스킬> <요청>",
     "description": "Library·프로젝트 스킬의 절차를 적용해 요청을 수행합니다.",
     "handler": {"kind": "agent_run", "skill_argument": True}, "requires": {}, "dynamic": "skills",
     "examples": ["/skill report-generation 3분기 실적 보고서"]},
    # HF03 WP-B (U02): explicit pickers over the same selection state as the composer `+` menu.
    {"name": "skills", "group": "execution", "title": "스킬 선택", "usage": "/skills",
     "description": "사용 가능한 스킬(Global·Workspace)을 골라 이번 요청에 적용합니다.",
     "handler": {"kind": "selection", "target": "skills"}, "requires": {}, "dynamic": "skills", "examples": ["/skills"]},
    {"name": "workflows", "group": "execution", "title": "워크플로 선택", "usage": "/workflows",
     "description": "사용 가능한 워크플로(Global·Workspace)를 골라 입력값과 함께 실행합니다.",
     "handler": {"kind": "selection", "target": "workflows"}, "requires": {"workflow": True}, "dynamic": "workflows",
     "examples": ["/workflows"]},
    {"name": "canvas", "group": "execution", "title": "캔버스 문서", "usage": "/canvas <요청>",
     "description": "캔버스에 편집 가능한 문서를 만듭니다.",
     "handler": {"kind": "canvas"}, "requires": {"tools_any": ["canvas.create_artifact"]},
     "examples": ["/canvas 제품 소개 페이지 초안"]},
    {"name": "zip", "group": "execution", "title": "프로젝트 ZIP", "usage": "/zip <프로젝트명> <요구사항>",
     "description": "파일 구조를 보존한 프로젝트를 만들어 ZIP으로 내려받습니다.",
     "handler": {"kind": "agent_run", "post": "zip_bundle"}, "requires": {}, "examples": ["/zip todo-app React 할 일 관리"]},
    {"name": "verify", "group": "execution", "title": "결과물 검증", "usage": "/verify [요구사항]",
     "description": "결과물을 실제로 렌더링해 기준별로 GO/NO-GO를 판정하고 증거를 보여 줍니다.",
     "handler": {"kind": "verification", "endpoint": "/api/v1/verification/runs"},
     "requires": {"workspace": True, "verification": True}, "examples": ["/verify 표가 슬라이드 밖으로 넘치지 않을 것"]},
    # -- learning -------------------------------------------------------------------------
    {"name": "learn", "group": "learning", "title": "스킬로 학습", "usage": "/learn [설명]",
     "description": "방금 완료한 작업을 이 프로젝트의 스킬로 제안합니다(승인 후 저장).",
     "handler": {"kind": "learning", "endpoint": "/api/v1/learning/proposals"}, "requires": {"workspace_writable": True},
     "examples": ["/learn 회의록 작성 절차"]},
    {"name": "remember", "group": "learning", "title": "기억하기", "usage": "/remember <내용>",
     "description": "프로젝트 메모리(.agcore/MEMORY.md)나 이 대화에 기억할 내용을 저장합니다.",
     "handler": {"kind": "memory", "endpoint": "/api/v1/memory/remember"}, "requires": {},
     "examples": ["/remember 배포는 항상 Beta에서 먼저 검증"]},
    # -- management -----------------------------------------------------------------------
    {"name": "memory", "group": "management", "title": "메모리 관리", "usage": "/memory",
     "description": "프로젝트 메모리를 보고 편집합니다.", "handler": {"kind": "panel", "panel": "customizations", "category": "memory"},
     "requires": {}, "examples": ["/memory"]},
    {"name": "rules", "group": "management", "title": "규칙 관리", "usage": "/rules",
     "description": "Library·프로젝트 규칙과 적용 결과를 봅니다.", "handler": {"kind": "panel", "panel": "customizations", "category": "rules"},
     "requires": {}, "examples": ["/rules"]},
    {"name": "hooks", "group": "management", "title": "훅 관리", "usage": "/hooks",
     "description": "신뢰된 처리기로 동작하는 훅을 봅니다(코드 입력 불가).",
     "handler": {"kind": "panel", "panel": "customizations", "category": "hooks"}, "requires": {}, "examples": ["/hooks"]},
    {"name": "mcp", "group": "management", "title": "MCP 서버", "usage": "/mcp",
     "description": "사용 가능한 MCP 서버와 승인된 연결 정의를 봅니다.",
     "handler": {"kind": "panel", "panel": "customizations", "category": "mcp"}, "requires": {}, "dynamic": "mcp",
     "examples": ["/mcp"]},
    {"name": "tools", "group": "management", "title": "도구 목록", "usage": "/tools",
     "description": "이 대화에서 쓸 수 있는 도구와 capability를 봅니다.",
     "handler": {"kind": "panel", "panel": "customizations", "category": "tools"}, "requires": {}, "examples": ["/tools"]},
    {"name": "help", "group": "management", "title": "도움말", "usage": "/help [명령]",
     "description": "명령과 도구 사용법을 안내합니다.", "handler": {"kind": "help"}, "requires": {},
     "aliases": ["tool-guide"], "examples": ["/help", "/help verify"]},
]

GROUP_TITLES = {"execution": "실행", "learning": "학습", "management": "관리"}


_REASON_PRIORITY = ("workspace_context_required", "feature_disabled", "rule_denied", "not_permitted_for_scope", "not_registered")


def _availability(command: Dict[str, Any], *, allowed_tools: List[str], workspace_bound: bool,
                  workspace_writable: Optional[bool], workflow: bool, verification: bool,
                  tool_reasons: Optional[Dict[str, Tuple[str, str]]] = None,
                  catalogue_state: str = "ok") -> Dict[str, Any]:
    requires = command.get("requires") or {}
    tools_any = requires.get("tools_any")
    if tools_any and catalogue_state == "unavailable":
        return {"available": False, "reason": "도구 목록을 확인하지 못해 지금은 사용할 수 없습니다. 잠시 후 다시 시도해 주세요."}
    if tools_any and not any(tool in allowed_tools for tool in tools_any):
        # HF03 (H06): say why, from the same runtime catalogue (QA5 always said "tool policy")
        known = [(tool_reasons or {}).get(tool) for tool in tools_any]
        known = [item for item in known if item and item[1]]
        known.sort(key=lambda item: _REASON_PRIORITY.index(item[0]) if item[0] in _REASON_PRIORITY else len(_REASON_PRIORITY))
        return {"available": False, "reason": known[0][1] if known else "이 서비스의 도구 정책에서 허용되지 않았습니다."}
    if requires.get("workspace") and not workspace_bound:
        return {"available": False, "reason": "Workspace를 연결한 대화에서 사용할 수 있습니다."}
    if requires.get("workspace_writable") and not workspace_bound:
        return {"available": False, "reason": "Workspace를 연결한 대화에서 사용할 수 있습니다."}
    if requires.get("workspace_writable") and workspace_writable is False:
        return {"available": False, "reason": "읽기 전용 Workspace에는 저장할 수 없습니다."}
    if requires.get("workflow") and not workflow:
        return {"available": False, "reason": "이 서비스에서 워크플로가 켜져 있지 않습니다."}
    if requires.get("verification") and not verification:
        return {"available": False, "reason": "검증 기능이 꺼져 있습니다."}
    return {"available": True, "reason": ""}


@router.get("/commands")
async def list_commands(workspace_id: Optional[str] = Query(default=None),
                        scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    import os

    from app.tools.policy import tool_policy

    del tool_policy  # HF03 WP-A (H06): availability comes from the runtime catalogue, not the raw profile
    # The R3 workflow API is always served by AGCore; a client also applies its own release profile
    # (Public may hide workflow commands), which is why it is reported rather than assumed.
    workflow = os.environ.get("AGCORE_WORKFLOW_COMMANDS_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
    verification = os.environ.get("AGCORE_VERIFICATION_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
    # CLOSE-03 A1/A4 (U01/U04): the catalogue reads SQLite and the Workspace control plane; it runs in the
    # thread pool so a large Workspace never stalls the event loop (other requests, SSE heartbeats).
    from starlette.concurrency import run_in_threadpool

    return await run_in_threadpool(_list_commands_sync, workspace_id, scope, workflow, verification)


def _list_commands_sync(workspace_id: Optional[str], scope: ExecutionScope, workflow: bool,
                        verification: bool) -> Dict[str, Any]:
    # CLOSE-03 ADDENDUM 01 F05: one catalogue build lists the .agcore subtree once (access checked on that call).
    from app.library.project import control_plane_pass

    with control_plane_pass():
        return _list_commands_pass(workspace_id, scope, workflow, verification)


def _list_commands_pass(workspace_id: Optional[str], scope: ExecutionScope, workflow: bool,
                        verification: bool) -> Dict[str, Any]:
    writable: Optional[bool] = None
    if workspace_id:
        try:
            from app.library.project import get_project_customizations

            writable = bool(get_project_customizations().access(workspace_id, scope)["writable"])
        except Exception:  # noqa: BLE001 - an inaccessible workspace is "not bound" for availability
            workspace_id = None
    catalogue, catalogue_status = caller_catalogue_with_status(scope, workspace_id)
    allowed = [item["name"] for item in catalogue if item["available"]]
    reasons = {item["name"]: (item.get("reason_code") or "", item.get("reason") or "") for item in catalogue
               if not item["available"]}
    commands = []
    for command in COMMANDS:
        item = {key: value for key, value in command.items() if key != "requires"}
        item["command"] = "/" + command["name"]
        item["aliases"] = ["/" + alias for alias in command.get("aliases", [])]
        item.update(_availability(command, allowed_tools=allowed, workspace_bound=bool(workspace_id),
                                  workspace_writable=writable, workflow=workflow, verification=verification,
                                  tool_reasons=reasons, catalogue_state=catalogue_status["state"]))
        commands.append(item)
    dynamic = _dynamic(scope, workspace_id)
    return {"schema": "agcore.commands/2", "groups": GROUP_TITLES, "commands": commands, "dynamic": dynamic,
            "allowed_tools": allowed, "catalogue": catalogue, "catalogue_status": catalogue_status,
            "policy_notices": _policy_notices(scope),
            "catalogue_scope": {"service_id": scope.service_id, "workspace_bound": bool(workspace_id),
                                "basis": "runtime", "rules": "library+workspace",
                                # what a single model turn sees may be fewer: context budget / discovery
                                "per_turn_exposure": "may_differ"}}


_REASONS = {
    "workspace_context_required": "Workspace를 연결한 대화에서 사용할 수 있습니다.",
    "not_permitted_for_scope": "이 서비스의 도구 정책에서 허용되지 않았습니다.",
    "feature_disabled": "이 설치에서 해당 기능이 꺼져 있습니다.",
    "rule_denied": "Library 또는 이 Workspace의 규칙에서 허용되지 않았습니다.",
    "not_registered": "도구 제공 서비스가 이 도구를 등록하지 않았습니다(서비스 연결·동기화 상태를 확인하세요).",
}
_INTERNAL = {"system.echo", "system.task_plan_update"}


def caller_catalogue(scope: ExecutionScope, workspace_id: Optional[str]) -> List[Dict[str, Any]]:
    """HF03 WP-A (H06/U11): the caller's catalogue (entries only); see :func:`caller_catalogue_with_status`."""
    return caller_catalogue_with_status(scope, workspace_id)[0]


def _provider_sync_errors() -> List[str]:
    """Enabled HTTP tool providers whose last manifest sync failed (their tools may be missing)."""
    from app.tools.policy import tool_policy

    errors = []
    for provider_id, prov in sorted(((tool_policy.load().get("providers") or {}).items())):
        if prov.get("kind") == "http" and prov.get("enabled", True) and prov.get("last_sync_ok") is False:
            errors.append(f"provider_sync_failed:{provider_id}")
    return errors


def caller_catalogue_with_status(scope: ExecutionScope, workspace_id: Optional[str]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """HF03 WP-A (H06/U11): the caller's catalogue from the same runtime eligibility a run uses.

    One entry per registered tool plus every tool the service profile names but no provider registered;
    each says whether this caller can run it here and why not. No input schema is exposed.

    HF03 CLOSE-01 F06: the second value says whether the list is complete. ``ok`` (a real list, possibly
    empty), ``partial`` (listed, but a source failed: a provider sync or the service profile), or
    ``unavailable`` (the catalogue could not be built; nothing is offered). Only stable codes are
    returned; details go to the server log.
    """
    entries, errors = _caller_catalogue(scope, workspace_id)
    if errors and errors[0] in ("runtime_not_ready", "catalogue_unavailable"):
        return [], {"state": "unavailable", "errors": errors}
    return entries, {"state": "partial" if errors else "ok", "errors": errors}


def _caller_catalogue(scope: ExecutionScope, workspace_id: Optional[str]) -> Tuple[List[Dict[str, Any]], List[str]]:
    import types

    from app.core.auth import current_execution_scope
    from app.tools.policy import tool_policy
    from app.workflow.registry import canvas_tools_enabled
    from app.workflow.authorization import RuleViolation
    from app.workflow.omni import get_omni_bridge
    from app.workflow.omni_tools import _rule_names

    bridge = get_omni_bridge()
    if bridge.registry is None:
        return [], ["runtime_not_ready"]
    errors: List[str] = []
    token = current_execution_scope.set(scope)
    try:
        request = types.SimpleNamespace(workspace_id=workspace_id, agent_id="general-agent",
                                        conversation_id=None, session_id=None)
        # HF03 CLOSE-01 F02: the same Library + Workspace rules and scoped skills a run of this caller
        # resolves (OmniRuntimeBridge.shared_services), so rule-denied tools and rule-forced approvals
        # read the same here as at execution. Per-turn exposure (provider context budget, discovery)
        # is deliberately not modelled: it is a per-request choice, not eligibility.
        skills_engine = bridge.skills
        project_rule_items: List[Dict[str, Any]] = []
        if workspace_id:
            from app.library.project import get_project_customizations
            from app.library.scoped import get_scoped_catalog, project_rules

            project = get_project_customizations()
            project.access(workspace_id, scope)
            skills_engine = get_scoped_catalog().engine_for(bridge.skills, workspace_id, scope)
            project_rule_items = project_rules(project, workspace_id, scope)
        rules = bridge.resolve_rules(extra_rules=project_rule_items)
        runtime = bridge.build_tool_runtime(request, scope, {"rules": rules}, skills=skills_engine)
        eligible = {spec.qualified_name: spec for spec in runtime.exposed_specs()}
        denied = dict(runtime.denied)
        stale = getattr(bridge.registry, "tool_stale_reason", None)
        items: List[Dict[str, Any]] = []
        for spec in bridge.registry.list_specs():
            name = spec.qualified_name
            if name in _INTERNAL:
                continue
            reason_code = None if name in eligible else denied.get(name, "not_permitted_for_scope")
            if reason_code is None:
                try:
                    runtime.rules.check_tool(*_rule_names(name, spec))
                except RuleViolation:
                    reason_code = "rule_denied"
            stale_reason = stale(name) if callable(stale) and spec.source == "agtools" else None
            if reason_code is None and stale_reason:
                reason_code = "stale"
            items.append({
                "name": name, "capability": spec.capability, "description": spec.description,
                "version": spec.version, "source": spec.source, "permission": spec.permission,
                "side_effect": spec.side_effect,
                "approval_required": bool(runtime.policy_for(name, spec=spec).approval_required),
                "requires_workspace": bool(spec.requires_workspace_context),
                "available": reason_code is None, "reason_code": reason_code,
                "reason": "" if reason_code is None else _REASONS.get(reason_code, str(stale_reason or reason_code)),
            })
        registered = {item["name"] for item in items} | _INTERNAL
        try:
            profile = (tool_policy.load().get("profiles") or {}).get(
                (tool_policy.load().get("service_bindings") or {}).get(scope.service_id or "", ""), {})
            named = [str(n) for n in (profile.get("tools") or [])]
        except Exception:  # noqa: BLE001 - reported as a partial catalogue, not as "no tools"
            logger.warning("commands_catalogue_profile_failed", exc_info=True)
            errors.append("service_profile_unavailable")
            named = []
        try:
            errors.extend(_provider_sync_errors())
        except Exception:  # noqa: BLE001
            logger.warning("commands_catalogue_provider_status_failed", exc_info=True)
            errors.append("provider_status_unavailable")
        from app.runtime.truthfulness import _capability_name  # legacy workspace_<op> spelling

        spelled = {(_capability_name(n) if n.startswith("workspace.") else n) for n in registered}
        for name in named:
            canonical = "workspace." + name[len("workspace_"):] if name.startswith("workspace_") else name
            if canonical in registered or name in spelled:
                continue
            # only a tool family behind a known feature flag is "feature_disabled"; anything else has no provider
            code = "feature_disabled" if name.startswith("canvas.") and not canvas_tools_enabled() else "not_registered"
            items.append({"name": name, "capability": name, "description": "", "version": None, "source": None,
                          "permission": None, "side_effect": None, "approval_required": None,
                          "requires_workspace": None, "available": False, "reason_code": code,
                          "reason": _REASONS[code]})
        return sorted(items, key=lambda item: item["name"]), errors
    except Exception:  # noqa: BLE001 - fail closed: nothing offered, and the client is told it failed
        logger.warning("commands_catalogue_failed", exc_info=True)
        return [], ["catalogue_unavailable"]
    finally:
        current_execution_scope.reset(token)


def _policy_notices(scope: ExecutionScope) -> List[Dict[str, Any]]:
    """CLOSE-02 A1-c: a customised profile that never received the managed authoring tools is reported
    (never silently re-added: the administrator's profile is kept; they add the tools themselves)."""
    from app.library.managed_authoring import MANAGED_AUTHORING_TOOL_NAMES
    from app.tools.policy import tool_policy

    try:
        data = tool_policy.load()
        profile_id = (data.get("service_bindings") or {}).get(scope.service_id or "", "")
        profile = (data.get("profiles") or {}).get(profile_id) or {}
    except Exception:  # noqa: BLE001 - the catalogue status already reports an unreadable profile
        return []
    if not profile.get("custom"):
        return []
    listed = set(profile.get("tools") or [])
    disabled = set(profile.get("disabled_tools") or [])
    missing = [name for name in MANAGED_AUTHORING_TOOL_NAMES if name not in listed and name not in disabled]
    if not missing:
        return []
    return [{"code": "managed_tools_missing", "profile": profile_id, "tools": missing,
             "message": "이 서비스의 도구 프로필에 스킬·워크플로·메모리 저장 도구가 포함되어 있지 않습니다. "
                        "관리 콘솔의 도구 정책에서 추가할 수 있습니다."}]


def _dynamic(scope: ExecutionScope, workspace_id: Optional[str]) -> Dict[str, List[Dict[str, Any]]]:
    # HF03 WP-B (U05): a source that could not be listed is reported in ``errors`` so a client can tell
    # "nothing usable" from "could not load" (QA5 swallowed both into an empty list).
    out: Dict[str, Any] = {"workflows": [], "skills": [], "skill_conflicts": [], "mcp": [], "errors": {}}
    try:
        from app.api.workflows_library import _summary, library_workflows, project_workflows

        items = [*project_workflows(workspace_id, scope), *library_workflows()]
        keep = ("id", "source", "name", "description", "version", "inputs", "valid", "checksum", "errors")
        out["workflows"] = [{**{k: v for k, v in _summary(item).items() if k in keep},
                             "workspace_required": bool(item["definition"].get("workspace_required"))}
                            for item in items]
    except Exception:  # noqa: BLE001
        logger.warning("commands_dynamic_workflows_failed", exc_info=True)
        out["errors"]["workflows"] = "catalogue_unavailable"
    try:
        from app.workflow.omni import get_omni_bridge

        bridge = get_omni_bridge()
        if bridge.skills is not None:
            engine = bridge.skills
            if workspace_id:
                from app.library.scoped import get_scoped_catalog

                engine = get_scoped_catalog().engine_for(engine, workspace_id, scope)
            # HF03 CLOSE-01 F04: the package checksum the runtime already computes is the item identity a
            # client uses to notice a changed skill (QA1 clients made up "scope:version").
            out["skills"] = [{"name": s.name, "description": s.description, "scope": s.scope, "version": s.version,
                              "checksum": s.checksum}
                             for s in engine.discover_skills()]
            # A Workspace skill that is invalid or has a Library skill's name is not used; say so.
            out["skill_conflicts"] = [{"skill": str(c.get("skill", "")), "code": str(c.get("code", ""))}
                                      for c in (getattr(engine, "project_conflicts", None) or [])]
            degraded = getattr(engine, "catalogue_degraded", None)
            if degraded:  # CLOSE-03 A2: Global entries stay listed; the Workspace part is reported as unreadable
                out["errors"]["skills"] = "workspace_catalogue_degraded"
                out["degraded"] = [dict(degraded)]
            if bridge.mcp is not None:
                from app.workflow.safety import ExecutionContext

                context = ExecutionContext(tenant_id=str(scope.tenant_id or ""), owner_id=str(scope.owner_id or ""),
                                           service_id=str(scope.service_id) if scope.service_id else None)
                out["mcp"] = [{"server_id": name} for name in sorted(bridge.mcp.servers(context))]
    except Exception:  # noqa: BLE001
        logger.warning("commands_dynamic_skills_failed", exc_info=True)
        out["errors"]["skills"] = "catalogue_unavailable"
    return out
