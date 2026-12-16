"""WO-R36-PRE STEP 2-A — Single Omni Runtime Initialization & Shared Services.

Owns the single process-wide initialization path for the shared AGCore components
(``UnifiedToolRegistry``, ``SkillEngine``, ``HookRegistry``, ``MCPManager``,
``ApprovalAuthority``, ``ExecutionLedger``, ``RulesEngine``, ``ToolAccessPolicy``)
with ZERO dependency on legacy ``WorkflowService`` or ``WorkflowRuntime``.
"""
from __future__ import annotations

import inspect
import logging
import os
import secrets
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from app.workflow.hooks import HookEvent, HookRegistry
from app.workflow.ledger import ExecutionLedger, default_ledger_path
from app.workflow.mcp import MCPClientManager
from app.workflow.registry import UnifiedToolRegistry
from app.workflow.rules import RuleDefinition, RuleLayer, RulesEngine
from app.workflow.safety import ApprovalAuthority, ExecutionContext
from app.workflow.skills import SkillsEngine

logger = logging.getLogger(__name__)

__all__ = [
    "OmniRuntimeBridge",
    "OmniSharedServices",
    "get_omni_bridge",
    "reset_omni_bridge",
    "AGENT_STATUS_MAP",
]

#: Unified run status vocabulary (R1.3 / R3.6 contract).
AGENT_STATUS_MAP: Dict[str, str] = {
    "pending": "queued",
    "running": "running",
    "awaiting_approval": "awaiting_approval",
    "recovery_required": "needs_input",
    "completed": "completed",
    "partial": "partial",
    "failed": "failed",
    "cancelled": "cancelled",
    "direct_chat": "completed",
}


class OmniSharedServices:
    """Shared context, hooks, and single ``OmniToolRuntime`` handed to ``AgentRunner``."""

    def __init__(self, *, context: Mapping[str, Any], hooks: Any = None, tool_runtime: Any = None) -> None:
        self.context: Dict[str, Any] = dict(context or {})
        self._hooks = hooks
        self.tool_runtime = tool_runtime
        self.workflow_guidance = ""
        self.workflow_selection: Optional[Tuple[Mapping[str, Any], Optional[str], Any]] = None

    @property
    def runtime_available(self) -> bool:
        return self.tool_runtime is not None and bool(getattr(self.tool_runtime, "tool_names", lambda: [])())

    async def prepare(self) -> None:
        """Discover AGTools manifest and accessible MCP servers into UnifiedToolRegistry."""
        if self.tool_runtime is None:
            return
        ensure = getattr(self.tool_runtime, "ensure_catalogue", None)
        if ensure is None:
            return
        try:
            await ensure()
        except Exception:  # noqa: BLE001 - fail-closed in registry
            return
        finally:
            if self.workflow_selection is not None:
                selection, workspace_id, scope = self.workflow_selection
                self.apply_workflow(selection, workspace_id, scope, adaptive=True)

    def apply_workflow(self, selection: Mapping[str, Any], workspace_id: Optional[str], scope: Any,
                       *, adaptive: bool) -> None:
        from app.api.workflows_library import workflow_guidance
        from app.library.workflows import WorkflowInputError
        from app.workflow.authorization import RuleEnforcer, _as_list

        try:
            guidance, reference, approvals = workflow_guidance(
                selection, workspace_id, scope, runtime=self.tool_runtime if adaptive else None,
            )
        except WorkflowInputError as exc:
            if not adaptive:
                raise
            self.workflow_guidance = ""
            self.context.pop("workflow_ref", None)
            self.context["workflow_status"] = {"status": "rejected", "reason": exc.code, "guidance_reused": False}
            return
        self.workflow_guidance = guidance
        self.context["workflow_ref"] = reference
        if adaptive:
            self.context["workflow_status"] = {"status": "applied", "guidance_reused": True, **reference}
        if approvals:
            key = "tools.approval_required"
            rules = self.context["rules"]
            if key in rules:
                rules[key] = list(dict.fromkeys([*_as_list(rules[key]), *approvals]))
            else:
                rules[key] = approvals
            self.tool_runtime.rules = RuleEnforcer(dict(rules))

    @property
    def capabilities(self) -> List[str]:
        return [str(item) for item in (self.context.get("capabilities") or ())]

    def as_dict(self) -> Dict[str, Any]:
        return dict(self.context)

    async def dispatch(self, event: Any, payload: Mapping[str, Any]) -> Any:
        if self._hooks is None:
            return
        try:
            hook_payload = {**payload, "workspace_id": getattr(self.tool_runtime, "workspace_id", None)}
            result = self._hooks.dispatch(
                event, hook_payload,
                granted_permission=getattr(self.tool_runtime, "caller_permission", "read"),
            )
            if inspect.isawaitable(result):
                return await result
            return result
        except Exception:  # noqa: BLE001 - observational lifecycle hook
            logger.warning("lifecycle hook dispatch failed for %s", event)
            return None

    def guidance_lines(self) -> List[str]:
        """System-prompt lines describing active shared skills, rules, and tools."""
        lines: List[str] = []
        skills = self.context.get("skills") or []
        if skills:
            rendered = ", ".join(str(item.get("name")) for item in skills[:8] if isinstance(item, Mapping))
            if rendered:
                lines.append(f"[공통 스킬] 사용 가능한 스킬: {rendered}")
        # CLOSE-03 A2 (U02): a bounded manifest of the whole catalogue, independent of the user's wording.
        manifest = self.context.get("skill_manifest") or {}
        if manifest:
            names = ", ".join(f"{item['name']}({item['scope']})" for item in manifest.get("items", []))
            total = int(manifest.get("total") or 0)
            more = f" 외 {total - len(manifest.get('items', []))}개" if total > len(manifest.get("items", [])) else ""
            lines.append(f"[스킬 카탈로그] 사용 가능한 스킬 {total}개: {names or '없음'}{more}. "
                         "전체 목록·워크플로·사용할 수 없는 항목은 skill.list로 확인하세요.")
            if manifest.get("degraded"):
                lines.append("[스킬 카탈로그] 이 Workspace의 스킬 목록을 읽지 못했습니다. Workspace 스킬이 없다고 답하지 말고 "
                             "읽지 못했다고 알리세요.")
        coverage = self.context.get("workspace_coverage") or {}
        if coverage:
            why = ", ".join(f"{k} {v}" for k, v in sorted((coverage.get("reasons") or {}).items()))
            lines.append(f"[Workspace 범위] 폴더에서 발견된 파일 {coverage.get('discovered')}개 중 {coverage['excluded']}개는 "
                         f"등록되지 않아({why}) 목록·검색·읽기 대상이 아닙니다. 찾는 파일이 없으면 '존재하지 않는다'고 하지 말고 "
                         "'현재 등록·색인 범위에서 확인되지 않았다'고 답하세요.")
        rules = self.context.get("rules") or {}
        if isinstance(rules, Mapping) and rules:
            rendered_rules = ", ".join(f"{key}={value}" for key, value in list(rules.items())[:8])
            lines.append(f"[공통 규칙] 적용 중인 규칙: {rendered_rules}")
        tools = []
        runtime = self.tool_runtime
        if runtime is not None:
            try:
                model_tool_names = getattr(runtime, "model_tool_names", runtime.tool_names)
                tools = [name for name in model_tool_names() if name != "skill.load"]
            except Exception:  # noqa: BLE001
                tools = []
        if tools:
            lines.append(
                "[공용 도구] 직접 호출 가능한 도구: "
                + ", ".join(tools[:24])
                + " (스킬 본문은 skill.load(name)로 필요할 때만 읽으세요.)"
            )
        return lines


class _SharedComponentHolder:
    """Single process-level owner of shared AGCore components (no WorkflowRuntime/WorkflowService)."""

    def __init__(self) -> None:
        from app.workflow.scope import ToolAccessPolicy
        from app.workflow.registry import canvas_tools_enabled, register_native_builtins
        from app.api.verification import register_artifact_verify

        self.registry = UnifiedToolRegistry()
        register_native_builtins(self.registry)
        try:
            from app.workspace.tools import install_workspace_tools

            install_workspace_tools(self.registry)
        except Exception:  # noqa: BLE001
            pass
        if canvas_tools_enabled():
            try:
                from app.canvas.tools import install_canvas_tools

                install_canvas_tools(self.registry)
            except Exception:  # noqa: BLE001
                pass
        try:
            register_artifact_verify(self.registry)
        except Exception:  # noqa: BLE001
            pass
        self.skills = SkillsEngine()
        self.hooks = HookRegistry()
        self.mcp = MCPClientManager(self.registry)
        secret_raw = (os.environ.get("AGCORE_APPROVAL_SECRET") or "").encode("utf-8")
        self.approvals = ApprovalAuthority(secret=secret_raw or secrets.token_bytes(32))
        ledger_backend = (os.environ.get("AGCORE_R3_LEDGER_BACKEND") or "sqlite").strip().lower()
        self.execution_ledger = ExecutionLedger(
            path=default_ledger_path() if ledger_backend == "sqlite" else None,
            backend="memory" if ledger_backend == "memory" else "sqlite",
        )
        self.rules = RulesEngine()
        self.tool_policy = ToolAccessPolicy()
        self.library: Any = None
        if os.environ.get("AGCORE_LIBRARY_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off"):
            from app.library.runtime import LibraryRuntime, get_library_store

            store = get_library_store()
            if store.manifest.get("error"):
                raise RuntimeError("library_manifest_unavailable")
            self.library = LibraryRuntime(store, skills=self.skills, hooks=self.hooks)

    @property
    def runtime(self) -> "_SharedComponentHolder":
        return self


class OmniRuntimeBridge:
    """Single shared initialization & OmniToolRuntime factory for AgentRunner."""

    def __init__(self, service: Any = None) -> None:
        self.service = service if service is not None else _SharedComponentHolder()

    @property
    def runtime(self) -> Any:
        return getattr(self.service, "runtime", self.service)

    @property
    def registry(self) -> Any:
        return getattr(self.runtime, "registry", None)

    @property
    def skills(self) -> Any:
        return getattr(self.runtime, "skills", None)

    @property
    def hooks(self) -> Any:
        return getattr(self.runtime, "hooks", None)

    @property
    def mcp(self) -> Any:
        return getattr(self.runtime, "mcp", None)

    @property
    def approvals(self) -> Any:
        return getattr(self.runtime, "approvals", None)

    @property
    def execution_ledger(self) -> Any:
        return getattr(self.runtime, "execution_ledger", None)

    @property
    def library(self) -> Any:
        return getattr(self.service, "library", None)

    def resolve_rules(self, *, extra_rules: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
        """Resolve the current Library and workspace rules through the same engine."""
        base_engine = getattr(self.runtime, "rules", None)
        engine = RulesEngine()
        if isinstance(base_engine, RulesEngine):
            engine = RulesEngine(base_engine.rules())
        elif base_engine is not None:
            for key, value in base_engine.effective.items():
                engine.add(RuleLayer.SYSTEM, key, value)
        if self.library is not None:
            if any(item["kind"] == "rules" for item in self.library.rejected):
                raise RuntimeError("library_rules_unavailable")
            self.library.add_rules_to(engine)
        for item in extra_rules or ():
            if isinstance(item, RuleDefinition):
                rule = item
            else:
                rule = RuleDefinition.model_validate({**item, "layer": RuleLayer.WORKSPACE})
            engine.register(rule)
        return dict(engine.resolve().effective)

    def describe(self) -> Dict[str, Any]:
        return {
            "shared": {
                "skills": len(self.skills.discover_skills()) if self.skills is not None else 0,
                "hooks": len(self.hooks.describe().get("events", {})) if self.hooks is not None else 0,
                "rules": self.resolve_rules(),
                "mcp_servers": len(self.mcp.servers()) if self.mcp is not None else 0,
                "registry": self.registry.describe() if self.registry is not None else {},
            },
        }

    @staticmethod
    def _match_skills(skills: Any, message: str) -> List[Any]:
        needle = (message or "").strip()
        if not needle:
            return []
        matched = skills.discover_skills(query=needle)
        if matched:
            return matched
        for token in [item for item in needle.split() if len(item) >= 3][:6]:
            matched = skills.discover_skills(query=token)
            if matched:
                return matched
        return []

    def available_capabilities(self, scope: Any = None) -> List[str]:
        capabilities: List[str] = []
        policy = getattr(self.service, "tool_policy", None)
        service_id = getattr(scope, "service_id", None) if scope is not None else None
        accessible_servers: Optional[set] = None
        if self.mcp is not None and scope is not None:
            try:
                context = ExecutionContext(
                    tenant_id=str(getattr(scope, "tenant_id", "") or ""),
                    owner_id=str(getattr(scope, "owner_id", "") or ""),
                    service_id=(str(getattr(scope, "service_id", None)) if getattr(scope, "service_id", None) else None),
                )
                accessible_servers = set(self.mcp.servers(context))
            except Exception:  # noqa: BLE001
                accessible_servers = set()
        if self.registry is not None:
            for spec in self.registry.list_specs():
                if spec.capability in capabilities:
                    continue
                if spec.source == "mcp":
                    parts = spec.qualified_name.split(".")
                    if accessible_servers is None and scope is not None:
                        continue
                    if accessible_servers is not None and (
                        len(parts) < 3 or parts[1] not in accessible_servers
                    ):
                        continue
                    if scope is None and len(parts) >= 3:
                        continue
                if policy is not None and service_id:
                    try:
                        allowed, _reason = policy.is_tool_allowed(spec.qualified_name, service_id)
                    except Exception:  # noqa: BLE001
                        allowed = False
                    if not allowed:
                        continue
                capabilities.append(spec.capability)
        return capabilities

    def shared_services(self, agent_request: Any, scope: Any, *,
                        allow_unstored_workspace: bool = False) -> Optional[OmniSharedServices]:
        """Build OmniSharedServices + OmniToolRuntime from the single shared component holder."""
        # CLOSE-03 ADDENDUM 01 F04: one initialization pass reads the .agcore listing once.
        from app.library.project import control_plane_pass

        with control_plane_pass():
            return self._shared_services(agent_request, scope, allow_unstored_workspace=allow_unstored_workspace)

    def _shared_services(self, agent_request: Any, scope: Any, *,
                         allow_unstored_workspace: bool = False) -> Optional[OmniSharedServices]:
        context: Dict[str, Any] = {}
        workspace_id = str(getattr(agent_request, "workspace_id", "") or "") or None
        skills_engine = self.skills
        project_rule_items: List[Dict[str, Any]] = []
        if workspace_id:
            from app.library.scoped import get_project_hooks, get_scoped_catalog, project_rules
            from app.library.project import get_project_customizations
            from app.workspace.contracts import WorkspaceErrorCode
            from app.workspace.manager import WorkspaceFailure

            project = get_project_customizations()
            try:
                project.access(workspace_id, scope)
            except WorkspaceFailure as exc:
                # Only the internal facade can deliberately supply an injected backing
                # store without a persisted Workspace. HTTP product entry uses the default.
                if not allow_unstored_workspace or exc.error.code != WorkspaceErrorCode.WORKSPACE_NOT_FOUND:
                    raise
            else:
                skills_engine = get_scoped_catalog().engine_for(self.skills, workspace_id, scope)
                get_project_hooks().sync(self.hooks, workspace_id, scope)
                project_rule_items = project_rules(project, workspace_id, scope)
        try:
            context["capabilities"] = self.available_capabilities(scope)
        except Exception:  # noqa: BLE001
            context["capabilities"] = []
        try:
            if skills_engine is not None:
                summaries = self._match_skills(skills_engine, getattr(agent_request, "message", None) or "")
                context["skills"] = [
                    {"name": item.name, "description": getattr(item, "description", "")}
                    for item in summaries
                ]
        except Exception:  # noqa: BLE001
            context["skills"] = []
        try:
            if skills_engine is not None:
                every = sorted(skills_engine.discover_skills(),
                               key=lambda s: (getattr(s, "scope", "") != "workspace", s.name))
                context["skill_manifest"] = {
                    "total": len(every),
                    "items": [{"name": s.name, "scope": getattr(s, "scope", None) or "global"} for s in every[:20]],
                    "degraded": bool(getattr(skills_engine, "catalogue_degraded", None)),
                }
        except Exception:  # noqa: BLE001
            context["skill_manifest"] = {"total": 0, "items": [], "degraded": True}
        # CLOSE-03 ADDENDUM 01 F01: files found in the folder but not registered (quota, unreadable) are
        # stated up front so a missing name is not answered as "does not exist". Counts only.
        if workspace_id:
            try:
                from app.workspace.runtime import get_runtime as _ws_runtime

                scan = _ws_runtime().manager.scan_status(workspace_id)
                if scan.get("state") == "ready" and int(scan.get("excluded") or 0) > 0:
                    context["workspace_coverage"] = {"discovered": scan.get("discovered"),
                                                     "excluded": int(scan["excluded"]),
                                                     "reasons": dict(scan.get("excluded_reasons") or {})}
            except Exception:  # noqa: BLE001 - advisory only
                logger.debug("workspace coverage unavailable", exc_info=True)
        # Workflow input is model guidance and cannot supply execution policy.
        context["rules"] = self.resolve_rules(extra_rules=project_rule_items)
        try:
            mcp_tools = [
                spec.qualified_name for spec in self.registry.list_specs(source="mcp")
            ] if self.registry is not None else []
        except Exception:  # noqa: BLE001
            mcp_tools = []
        try:
            context["mcp"] = {"servers": [], "tools": []}
            execution_context = self._execution_context(agent_request, scope)
            if self.mcp is not None and execution_context is not None:
                accessible = set(self.mcp.servers(execution_context))
                context["mcp"]["servers"] = sorted(accessible)
                context["mcp"]["tools"] = [
                    name for name in mcp_tools if name.split(".")[1] in accessible
                ]
        except Exception:  # noqa: BLE001
            context["mcp"] = {"servers": [], "tools": []}
        try:
            context["registry"] = self.registry.describe() if self.registry is not None else {}
        except Exception:  # noqa: BLE001
            context["registry"] = {}
        try:
            context["hooks"] = len((self.hooks.describe() if self.hooks is not None else {}).get("events", {}))
        except Exception:  # noqa: BLE001
            context["hooks"] = 0

        from app.runtime.delegation import enabled

        workflow = getattr(agent_request, "workflow", None)
        tool_runtime = self.build_tool_runtime(agent_request, scope, context, skills=skills_engine)
        services = OmniSharedServices(context=context, hooks=self.hooks, tool_runtime=tool_runtime)
        if workflow and "definition_id" in workflow:
            if enabled():
                services.workflow_selection = (workflow, workspace_id, scope)
                try:
                    services.apply_workflow(workflow, workspace_id, scope, adaptive=False)
                except Exception:  # noqa: BLE001 - deferred adaptive re-check runs in prepare()
                    pass
            else:
                services.apply_workflow(workflow, workspace_id, scope, adaptive=False)
        return services

    def build_tool_runtime(
        self,
        agent_request: Any,
        scope: Any,
        shared_context: Mapping[str, Any],
        *,
        skills: Any = None,
    ) -> Any:
        """Single authoritative OmniToolRuntime factory for all Product runs."""
        from app.workflow.authorization import RuleEnforcer
        from app.workflow.omni_tools import OmniToolRuntime

        execution_context = self._execution_context(agent_request, scope)
        return OmniToolRuntime(
            registry=self.registry,
            mcp=self.mcp,
            hooks=self.hooks,
            skills=skills if skills is not None else self.skills,
            rules=RuleEnforcer(dict(shared_context.get("rules") or {})),
            context=execution_context,
            service_id=getattr(scope, "service_id", None),
            workspace_id=(str(getattr(agent_request, "workspace_id", "") or "") or None),
            tool_policy=getattr(self.service, "tool_policy", None),
            approvals=self.approvals,
            approval_grants={},
            execution_ledger=self.execution_ledger,
            caller_permission=("admin" if getattr(scope, "is_admin", False) else "write"),
            exclusive_definitions=True,
            pause_on_missing_approval=True,
            side_effects_require_approval=True,
            # FIX-09: Direct Exposure by default; AGCORE_TOOL_EXPOSURE=discovery keeps the old mode.
            progressive_discovery=os.environ.get("AGCORE_TOOL_EXPOSURE", "").strip().lower() == "discovery",
            discovery_auto_fallback=os.environ.get("AGCORE_TOOL_EXPOSURE", "").strip().lower() != "discovery",
            require_declared_mcp_effects=True,
        )

    @staticmethod
    def _execution_context(agent_request: Any, scope: Any) -> Any:
        if scope is None:
            return None
        try:
            return ExecutionContext(
                tenant_id=str(getattr(scope, "tenant_id", "") or ""),
                owner_id=str(getattr(scope, "owner_id", "") or ""),
                service_id=(
                    str(getattr(scope, "service_id", None))
                    if getattr(scope, "service_id", None)
                    else None
                ),
                conversation_id=(str(getattr(agent_request, "conversation_id", "") or "") or None),
                workspace_id=(str(getattr(agent_request, "workspace_id", "") or "") or None),
            )
        except Exception:  # noqa: BLE001
            return None

    async def dispatch_session_start(self, agent_request: Any, scope: Any, *, run_id: str = "") -> None:
        if self.hooks is None:
            return
        result = self.hooks.dispatch(
            HookEvent.SESSION_START,
            {
                "run_id": run_id,
                "service_id": getattr(scope, "service_id", None),
                "workspace_id": getattr(agent_request, "workspace_id", None),
            },
            granted_permission="admin" if getattr(scope, "is_admin", False) else "write",
        )
        if inspect.isawaitable(result):
            result = await result
        if getattr(result, "blocked", False):
            raise RuntimeError("session_start_hook_blocked")


_OMNI_BRIDGE: Optional[OmniRuntimeBridge] = None


def get_omni_bridge(create: bool = True) -> Optional[OmniRuntimeBridge]:
    """Return the single process-wide OmniRuntimeBridge (zero WorkflowService dependency)."""
    global _OMNI_BRIDGE
    if _OMNI_BRIDGE is None and create:
        _OMNI_BRIDGE = OmniRuntimeBridge()
    return _OMNI_BRIDGE


def reset_omni_bridge() -> None:
    """Test helper to reset the singleton bridge."""
    global _OMNI_BRIDGE
    _OMNI_BRIDGE = None
