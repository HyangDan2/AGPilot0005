"""WO-R36-PRE STEP 2-A — Single Omni Runtime Initialization & Shared Services.

Owns the single process-wide initialization path for the shared AGCore components
(``UnifiedToolRegistry``, ``SkillEngine``, ``HookRegistry``, ``MCPManager``,
``ApprovalAuthority``, ``ExecutionLedger``, ``RulesEngine``, ``ToolAccessPolicy``)
with ZERO dependency on legacy ``WorkflowService`` or ``WorkflowRuntime``.
"""
from __future__ import annotations

import inspect
import os
import secrets
from typing import Any, Dict, List, Mapping, Optional, Sequence

from app.workflow.hooks import HookEvent, HookRegistry
from app.workflow.ledger import ExecutionLedger, default_ledger_path
from app.workflow.mcp import MCPClientManager
from app.workflow.registry import UnifiedToolRegistry
from app.workflow.rules import RuleDefinition, RuleLayer, RulesEngine
from app.workflow.safety import ApprovalAuthority, ExecutionContext
from app.workflow.skills import SkillsEngine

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

    @property
    def capabilities(self) -> List[str]:
        return [str(item) for item in (self.context.get("capabilities") or ())]

    def as_dict(self) -> Dict[str, Any]:
        return dict(self.context)

    async def dispatch(self, event: Any, payload: Mapping[str, Any]) -> None:
        if self._hooks is None:
            return
        try:
            result = self._hooks.dispatch(event, dict(payload), granted_permission="admin")
            if inspect.isawaitable(result):
                await result
        except Exception:  # noqa: BLE001 - observational lifecycle hook
            return

    def guidance_lines(self) -> List[str]:
        """System-prompt lines describing active shared skills, rules, and tools."""
        lines: List[str] = []
        skills = self.context.get("skills") or []
        if skills:
            rendered = ", ".join(str(item.get("name")) for item in skills[:8] if isinstance(item, Mapping))
            if rendered:
                lines.append(f"[공통 스킬] 사용 가능한 스킬: {rendered}")
        rules = self.context.get("rules") or {}
        if isinstance(rules, Mapping) and rules:
            rendered_rules = ", ".join(f"{key}={value}" for key, value in list(rules.items())[:8])
            lines.append(f"[공통 규칙] 적용 중인 규칙: {rendered_rules}")
        tools = []
        runtime = self.tool_runtime
        if runtime is not None:
            try:
                tools = [name for name in runtime.tool_names() if name != "skill.load"]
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
            try:
                from app.library.runtime import LibraryRuntime, get_library_store

                self.library = LibraryRuntime(
                    get_library_store(),
                    skills=self.skills,
                    hooks=self.hooks,
                )
            except Exception:  # noqa: BLE001
                self.library = None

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
        """Resolve effective rules directly via RulesEngine (no WorkflowRunRequest dependency)."""
        base_engine = getattr(self.runtime, "rules", None)
        if not extra_rules:
            if base_engine is not None and hasattr(base_engine, "resolve"):
                try:
                    return dict(base_engine.resolve().effective)
                except Exception:  # noqa: BLE001
                    return {}
            return {}
        engine = RulesEngine()
        if base_engine is not None and hasattr(base_engine, "rules"):
            for existing in base_engine.rules():
                try:
                    engine.register(existing)
                except Exception:  # noqa: BLE001
                    continue
        for idx, item in enumerate(extra_rules):
            if isinstance(item, RuleDefinition):
                engine.register(item)
                continue
            if not isinstance(item, Mapping):
                continue
            try:
                engine.register(
                    RuleDefinition(
                        id=str(item.get("id") or f"project-rule-{idx}"),
                        layer=RuleLayer.WORKSPACE,
                        settings=dict(item.get("settings") or item.get("rules") or item),
                    )
                )
            except Exception:  # noqa: BLE001
                continue
        try:
            return dict(engine.resolve().effective)
        except Exception:  # noqa: BLE001
            return {}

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

    def shared_services(self, agent_request: Any, scope: Any) -> Optional[OmniSharedServices]:
        """Build OmniSharedServices + OmniToolRuntime from the single shared component holder."""
        context: Dict[str, Any] = {}
        workspace_id = str(getattr(agent_request, "workspace_id", "") or "") or None
        skills_engine = self.skills
        project_rule_items: List[Dict[str, Any]] = []
        if workspace_id:
            try:
                from app.library.scoped import get_project_hooks, get_scoped_catalog, project_rules
                from app.library.project import get_project_customizations

                skills_engine = get_scoped_catalog().engine_for(self.skills, workspace_id, scope)
                get_project_hooks().sync(self.hooks, workspace_id, scope)
                project_rule_items = project_rules(get_project_customizations(), workspace_id, scope)
            except Exception:  # noqa: BLE001
                skills_engine = self.skills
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
            extra_rules = list((getattr(agent_request, "workflow", None) or {}).get("rules") or [])
            if project_rule_items:
                extra_rules.extend(project_rule_items)
            context["rules"] = self.resolve_rules(extra_rules=extra_rules or None)
        except Exception:  # noqa: BLE001
            context["rules"] = {}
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

        tool_runtime = self.build_tool_runtime(agent_request, scope, context, skills=skills_engine)
        return OmniSharedServices(context=context, hooks=self.hooks, tool_runtime=tool_runtime)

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
            side_effects_require_approval=False,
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
        try:
            res = self.hooks.dispatch(
                HookEvent.SESSION_START,
                {
                    "run_id": run_id,
                    "service_id": getattr(scope, "service_id", None),
                    "workspace_id": getattr(agent_request, "workspace_id", None),
                },
                granted_permission="admin",
            )
            if inspect.isawaitable(res):
                await res
        except Exception:  # noqa: BLE001
            return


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
