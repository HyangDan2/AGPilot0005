"""FIX-04 Omni runtime integration.

R3 must not become a second, competing runtime.  The Omni agent path (``/agent/runs`` →
``app/runtime/runner.py`` → ``langgraph_r1``) stays the default for chat and workspace
answers; the R3 graph is *one capability* of that same runtime:

* :attr:`OmniRuntimeBridge.workflow_capability` describes the workflow graph as a capability
  (``workflow.run``) so the planner/callers see it in the same catalogue as tools.
* :meth:`OmniRuntimeBridge.start_from_agent_request` turns an ``AgentRunRequest`` with
  ``execution_mode="workflow"`` into an R3 ``WorkflowRunRequest`` executing on the shared
  stack (one registry, one skill engine, one rules engine, one hook registry, one MCP
  manager) - no new graph, no copied policy.
* :meth:`OmniRuntimeBridge.shared_services` exposes that same stack to an **ordinary** Omni
  run (FIX-02 P1): the shared Tool Registry / MCP tool catalogue, the matching Skills and
  the effective Rules are handed to ``AgentRunner.create_run`` as context (so a chat run
  knows the same skills/rules/tools exist), and the common Hooks fire on the chat path too
  (``session_start`` / ``session_end`` / ``on_error``).  Nothing is constructed when R3 is
  not wired, so the plain chat fast path stays call-free.
* :meth:`OmniRuntimeBridge.dispatch_session_start` runs the *common* lifecycle hooks on the
  ordinary Omni path too, so an installation that adds a hook (audit, redaction, kill
  switch) gets it on chat as well as on workflows.

The bridge never creates the workflow stack on its own: ``app.api.workflow.get_workflow_service``
owns that lifecycle, and :func:`get_omni_bridge` returns ``None`` while R3 is not wired, so a
plain chat request behaves exactly as before.
"""
from __future__ import annotations

import inspect
import re
from typing import Any, Dict, List, Mapping, Optional

from app.tools.registry import registry
from app.workflow.hooks import HookEvent
from app.workflow.runtime import WorkflowRunRequest, WorkflowRunResult, WorkflowRuntimeError
from app.workflow.safety import ExecutionContext

__all__ = [
    "WORKFLOW_CAPABILITY_ID",
    "OmniRuntimeBridge",
    "OmniSharedServices",
    "get_omni_bridge",
    "AGENT_STATUS_MAP",
]

WORKFLOW_CAPABILITY_ID = "workflow.run"

#: Conservative natural-language trigger for entering the workflow graph (FIX-05).  It is a
#: text match only: deciding the route must never cost an extra model call, and a plain
#: chat stays on the direct path.
WORKFLOW_INTENT_PATTERN = re.compile(
    r"(워크플로|워크플로우|workflow|단계별|멀티스텝|multi[- ]?step|step[- ]by[- ]step)",
    re.IGNORECASE,
)

#: R3 run status -> the ``AgentRunResponse.status`` vocabulary (R1.3 contract).
AGENT_STATUS_MAP: Dict[str, str] = {
    "pending": "queued",
    "running": "running",
    "awaiting_approval": "paused",
    "recovery_required": "needs_input",
    "completed": "completed",
    # HOTFIX-08B (4e12f7a): the agent vocabulary gained ``partial`` for uncovered sources.
    "partial": "partial",
    "failed": "failed",
    "cancelled": "cancelled",
    "direct_chat": "completed",
}


class OmniSharedServices:
    """The common R3 services an ordinary Omni run may read and must honour (FIX-02 P1).

    ``context`` is a plain dict (``capabilities`` / ``skills`` / ``rules`` / ``mcp`` /
    ``registry`` / ``hooks``) so the agent runner can turn it into system guidance without
    importing the workflow package; ``dispatch`` forwards lifecycle hooks (fail-open, a chat
    never fails because a hook did).
    """

    def __init__(self, *, context: Mapping[str, Any], hooks: Any = None, tool_runtime: Any = None) -> None:
        self.context: Dict[str, Any] = dict(context or {})
        self._hooks = hooks
        #: FIX-05: executable MCP / unified tools, rules, hooks and lazy skills for a chat.
        self.tool_runtime = tool_runtime

    @property
    def runtime_available(self) -> bool:
        return self.tool_runtime is not None and bool(getattr(self.tool_runtime, "tool_names", lambda: [])())

    async def prepare(self) -> None:
        """Discover registered MCP servers so their tools can be exposed to the model."""
        if self.tool_runtime is None:
            return
        ensure = getattr(self.tool_runtime, "ensure_catalogue", None)
        if ensure is None:
            return
        try:
            await ensure()
        except Exception:  # noqa: BLE001 - an unavailable MCP server exposes nothing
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
        except Exception:  # noqa: BLE001 - observational hook on the chat path: fail open
            return

    def guidance_lines(self) -> List[str]:
        """System-prompt lines describing what the shared stack offers (empty if nothing)."""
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
                "[공용 도구] 직접 호출 가능한 MCP/통합 도구: "
                + ", ".join(tools[:16])
                + " (스킬 본문은 skill.load(name)로 필요할 때만 읽으세요.)"
            )
        capabilities = self.capabilities
        if capabilities:
            lines.append(
                "[공통 도구 카탈로그] 워크플로 실행에서 사용 가능한 capability: "
                + ", ".join(capabilities[:24])
                + " (필요하면 execution_mode=workflow 로 위임하세요.)"
            )
        return lines


class OmniRuntimeBridge:
    """Adapter between the Omni agent contract and the R3 workflow runtime."""

    def __init__(self, service: Any) -> None:
        self.service = service

    # -- catalogue ----------------------------------------------------------------------
    @property
    def runtime(self) -> Any:
        return self.service.runtime

    @property
    def workflow_capability(self) -> Dict[str, Any]:
        return {
            "id": WORKFLOW_CAPABILITY_ID,
            "source": "downstream",
            "description": "Run a multi-step R3 workflow (plan → DAG → hooks → approval)",
            "execution_mode": "workflow",
            "requires": ["capabilities"],
            "entrypoint": "POST /api/v1/agent/workflows/runs",
        }

    def describe(self) -> Dict[str, Any]:
        runtime = self.runtime
        skills = runtime.skills
        hooks = runtime.hooks
        rules = runtime.rules
        mcp = runtime.mcp
        return {
            "workflow_capability": self.workflow_capability,
            "shared": {
                "skills": len(skills.discover_skills()) if skills is not None else 0,
                "hooks": len(hooks.describe().get("events", {})) if hooks is not None else 0,
                "rules": rules.describe() if hasattr(rules, "describe") else {},
                "mcp_servers": len(mcp.servers()) if mcp is not None else 0,
                "registry": runtime.registry.describe() if runtime.registry is not None else {},
                "office_availability": self.service.office_availability(),
            },
        }

    @staticmethod
    def _match_skills(skills: Any, message: str) -> List[Any]:
        """Skills relevant to a chat message (whole message first, then its words)."""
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
        runtime = self.runtime
        capabilities: List[str] = []
        if runtime.office is not None:
            capabilities.extend(runtime.office.capabilities)
        policy = getattr(self.service, "tool_policy", None)
        service_id = getattr(scope, "service_id", None) if scope is not None else None
        # FIX-04: an MCP capability is only visible when the caller may use that server.
        accessible_servers: Optional[set] = None
        if runtime.mcp is not None and scope is not None:
            try:
                context = ExecutionContext(
                    tenant_id=str(getattr(scope, "tenant_id", "") or ""),
                    owner_id=str(getattr(scope, "owner_id", "") or ""),
                    service_id=(str(getattr(scope, "service_id", None)) if getattr(scope, "service_id", None) else None),
                )
                accessible_servers = set(runtime.mcp.servers(context))
            except Exception:  # noqa: BLE001 - an unreadable ACL shows nothing
                accessible_servers = set()
        if runtime.registry is not None:
            for spec in runtime.registry.list_specs():
                if spec.capability in capabilities:
                    continue
                if spec.source == "mcp":
                    parts = spec.qualified_name.split(".")
                    if accessible_servers is None and scope is not None:
                        continue  # no verified scope -> no remote tool
                    if accessible_servers is not None and (
                        len(parts) < 3 or parts[1] not in accessible_servers
                    ):
                        continue
                    if scope is None and len(parts) >= 3:
                        continue
                if policy is not None and service_id:
                    try:
                        allowed, _reason = policy.is_tool_allowed(spec.qualified_name, service_id)
                    except Exception:  # noqa: BLE001 - a broken policy is a refusal
                        allowed = False
                    if not allowed:
                        continue
                capabilities.append(spec.capability)
        return capabilities

    def detect_workflow_intent(self, agent_request: Any) -> bool:
        """A plain chat that clearly asks for a multi-step workflow (FIX-05).

        Text-only and conservative: an explicit ``execution_mode`` always wins, attachments
        and document analysis keep their own routes, and nothing here calls a model.
        """
        if getattr(agent_request, "execution_mode", None):
            return False
        if getattr(agent_request, "context_refs", None) or getattr(agent_request, "analysis_refs", None):
            return False
        if getattr(agent_request, "workspace_id", None) or getattr(agent_request, "bind_workspace", False):
            return False
        message = str(getattr(agent_request, "message", "") or "")
        return bool(WORKFLOW_INTENT_PATTERN.search(message))

    # -- requests -----------------------------------------------------------------------
    def workflow_request(self, agent_request: Any, *, scope: Any) -> WorkflowRunRequest:
        """Translate an agent run request into an R3 workflow request.

        Only fields the caller actually controls (message, capabilities, context, budget)
        are forwarded; tenant/owner/service never come from the body - the service resolves
        them from the credential when the run context is built (FIX-01).
        """
        explicit = list(getattr(agent_request, "capabilities", None) or ())
        if not explicit:
            raise WorkflowRuntimeError(
                "workflow_capabilities_required",
                "execution_mode=workflow needs an explicit capability list",
                http_status=422,
            )
        # FIX-04: the capability list the planner sees is the caller's slice, not the body's.
        from app.workflow.capability_scope import ScopedCapabilityIndex, scope_to_context

        index = ScopedCapabilityIndex(
            registry=getattr(self.runtime, "registry", None),
            mcp=getattr(self.runtime, "mcp", None),
            office=getattr(self.runtime, "office", None),
            tool_policy=getattr(self.service, "tool_policy", None),
        )
        scoped = scope_to_context(
            scope,
            conversation_id=getattr(agent_request, "conversation_id", None),
            workspace_id=(str(getattr(agent_request, "workspace_id", "") or "") or None),
        )
        explicit, refused = index.filter_requested(explicit, scoped, scope=scope)
        if refused:
            raise WorkflowRuntimeError(
                "capability_not_permitted",
                ", ".join(sorted(refused)),
                http_status=403,
            )
        workflow_context = dict(getattr(agent_request, "workflow", None) or {})
        if getattr(agent_request, "conversation_id", None):
            workflow_context.setdefault("conversation_id", agent_request.conversation_id)
        if getattr(agent_request, "workspace_id", None):
            workflow_context.setdefault("workspace_id", agent_request.workspace_id)
        if getattr(agent_request, "session_id", None):
            workflow_context.setdefault("session_id", agent_request.session_id)
        budget = dict(workflow_context.pop("budget", {}) or {})
        options = getattr(agent_request, "options", None)
        if options is not None and getattr(options, "max_steps", None):
            budget.setdefault("max_steps", int(options.max_steps))
        if options is not None and getattr(options, "max_tool_calls", None):
            budget.setdefault("max_tool_calls", int(options.max_tool_calls))
        if options is not None and getattr(options, 'reasoning_effort', None):
            budget['reasoning_effort'] = options.reasoning_effort
        plan_steps = workflow_context.pop("plan_steps", None)
        # HOTFIX-08B (4e12f7a) contract: explicit Omni sources travel with the run so the
        # workflow can report their (currently uncovered) evidence coverage.
        declared_sources = [
            ref.model_dump() if hasattr(ref, "model_dump") else dict(ref)
            for ref in (getattr(agent_request, "source_refs", None) or ())
        ]
        if declared_sources:
            workflow_context.setdefault("sources", declared_sources)
        return WorkflowRunRequest(
            query=getattr(agent_request, "message", "") or "",
            context=workflow_context,
            execution_mode="workflow",
            capabilities=explicit,
            budget=budget,
            plan_steps=plan_steps,
            replan_on_failure=workflow_context.get("replan_on_failure"),
        )

    async def start_from_agent_request(self, agent_request: Any, scope: Any) -> WorkflowRunResult:
        request = self.workflow_request(agent_request, scope=scope)
        context = self.service.execution_context(scope, request)
        return await self.runtime.start(request, context)

    # -- shared hooks -------------------------------------------------------------------
    def shared_services(self, agent_request: Any, scope: Any) -> Optional[OmniSharedServices]:
        """FIX-02 P1: expose the common registry / skills / rules / MCP to a chat run.

        Only *reading* the shared stack happens here (no model call, no tool execution), so a
        plain chat stays a single model turn.  Returns ``None`` when no shared stack exists.
        """
        runtime = getattr(self, "runtime", None)
        if runtime is None:
            return None
        context: Dict[str, Any] = {}
        # WO-R33: the workspace's own skills / hooks / rules (``.agcore``) layer on the shared
        # Library for this run only — never visible from another workspace.
        workspace_id = str(getattr(agent_request, "workspace_id", "") or "") or None
        skills_engine = runtime.skills
        project_rule_items: List[Dict[str, Any]] = []
        if workspace_id:
            try:
                from app.library.scoped import get_project_hooks, get_scoped_catalog, project_rules
                from app.library.project import get_project_customizations

                skills_engine = get_scoped_catalog().engine_for(runtime.skills, workspace_id, scope)
                get_project_hooks().sync(runtime.hooks, workspace_id, scope)
                project_rule_items = project_rules(get_project_customizations(), workspace_id, scope)
            except Exception:  # noqa: BLE001 - project customisation never breaks a chat
                skills_engine = runtime.skills
        try:
            context["capabilities"] = self.available_capabilities(scope)
        except Exception:  # noqa: BLE001 - a broken catalogue must not break chat
            context["capabilities"] = []
        try:
            skills = skills_engine
            if skills is not None:
                summaries = self._match_skills(skills, getattr(agent_request, "message", None) or "")
                context["skills"] = [
                    {"name": item.name, "description": getattr(item, "description", "")}
                    for item in summaries
                ]
        except Exception:  # noqa: BLE001
            context["skills"] = []
        try:
            rules_request = WorkflowRunRequest(
                query=getattr(agent_request, "message", "") or "",
                execution_mode="workflow",
                capabilities=tuple(getattr(agent_request, "capabilities", None) or ()),
                context={**dict(getattr(agent_request, "workflow", None) or {}),
                         **({"rules": [*list((getattr(agent_request, "workflow", None) or {}).get("rules") or []),
                                       *project_rule_items]} if project_rule_items else {})},
            )
            resolution = runtime.build_rules_engine(rules_request).resolve()
            context["rules"] = dict(resolution.effective)
        except Exception:  # noqa: BLE001 - rules are advisory on the chat path
            context["rules"] = {}
        try:
            mcp_tools = [
                spec.qualified_name for spec in runtime.registry.list_specs(source="mcp")
            ] if runtime.registry is not None else []
        except Exception:  # noqa: BLE001
            mcp_tools = []
        # FIX-04: the chat context only carries the servers/credentials this caller owns.
        try:
            context["mcp"] = {
                "servers": [],
                "tools": [],
            }
            execution_context = self._execution_context(agent_request, scope)
            if runtime.mcp is not None and execution_context is not None:
                accessible = set(runtime.mcp.servers(execution_context))
                context["mcp"]["servers"] = sorted(accessible)
                context["mcp"]["tools"] = [
                    name for name in mcp_tools
                    if name.split(".")[1] in accessible
                ]
        except Exception:  # noqa: BLE001 - an unreadable ACL exposes nothing
            context["mcp"] = {"servers": [], "tools": []}
        try:
            context["registry"] = runtime.registry.describe() if runtime.registry is not None else {}
        except Exception:  # noqa: BLE001
            context["registry"] = {}
        try:
            context["hooks"] = len((runtime.hooks.describe() if runtime.hooks is not None else {}).get("events", {}))
        except Exception:  # noqa: BLE001
            context["hooks"] = 0
        if not any(context.get(key) for key in ("capabilities", "skills", "rules", "mcp")):
            return None
        tool_runtime = self.build_tool_runtime(agent_request, scope, context, skills=skills_engine)
        return OmniSharedServices(context=context, hooks=runtime.hooks, tool_runtime=tool_runtime)

    def build_tool_runtime(self, agent_request: Any, scope: Any, shared_context: Mapping[str, Any],
                           *, skills: Any = None) -> Any:
        """FIX-05: the shared stack as an executable tool runtime for the Omni path."""
        from app.workflow.authorization import RuleEnforcer
        from app.workflow.omni_tools import OmniToolRuntime

        runtime = self.runtime
        try:
            legacy_names = {tool.name for tool in registry.list_tools(service=getattr(scope, "service_id", None))}
        except Exception:  # noqa: BLE001
            legacy_names = set()
        execution_context = self._execution_context(agent_request, scope)
        return OmniToolRuntime(
            registry=runtime.registry,
            mcp=runtime.mcp,
            hooks=runtime.hooks,
            skills=skills if skills is not None else runtime.skills,
            rules=RuleEnforcer(dict(shared_context.get("rules") or {})),
            context=execution_context,
            service_id=getattr(scope, "service_id", None),
            workspace_id=(str(getattr(agent_request, "workspace_id", "") or "") or None),
            legacy_names=legacy_names,
            tool_policy=getattr(self.service, "tool_policy", None),
            # FIX-01: the shared Approval Authority verifies any approval a caller holds.
            # A plain chat holds none, so a side-effecting tool fails closed with
            # ``approval_required`` and is deferred to the approval gate.
            approvals=getattr(runtime, "approvals", None),
            approval_grants={},
            execution_ledger=getattr(runtime, "execution_ledger", None),
            caller_permission=("admin" if getattr(scope, "is_admin", False) else "write"),
        )

    @staticmethod
    def _execution_context(agent_request: Any, scope: Any) -> Any:
        """The verified tenant/owner/service/conversation/workspace of this call, or ``None``.

        Nothing here comes from the request body except identifiers the server already bound
        (conversation/workspace), and an unusable identity yields no scope at all - which
        every catalogue filter treats as "no tools" (FIX-04, fail-closed).
        """
        from app.workflow.safety import ExecutionContext

        try:
            return ExecutionContext(
                tenant_id=str(getattr(scope, "tenant_id", "") or ""),
                owner_id=str(getattr(scope, "owner_id", "") or ""),
                service_id=(str(getattr(scope, "service_id", None)) if getattr(scope, "service_id", None) else None),
                conversation_id=getattr(agent_request, "conversation_id", None),
                workspace_id=(str(getattr(agent_request, "workspace_id", "") or "") or None),
            )
        except Exception:  # noqa: BLE001 - an invalid identity is no scope at all
            return None

    async def dispatch_session_start(self, agent_request: Any, scope: Any) -> None:
        """Run ``session_start`` on the common hook registry (fail-open for a plain chat)."""
        hooks = self.runtime.hooks
        if hooks is None:
            return
        try:
            await hooks.dispatch(
                HookEvent.SESSION_START,
                {
                    "run_id": None,
                    "executor": "omni",
                    "service_id": getattr(scope, "service_id", None),
                    "tenant_id": getattr(scope, "tenant_id", None),
                    "owner_id": getattr(scope, "owner_id", None),
                    "conversation_id": getattr(agent_request, "conversation_id", None),
                    "has_workspace": bool(getattr(agent_request, "workspace_id", None)),
                },
                granted_permission="admin",
            )
        except Exception:  # noqa: BLE001 - a chat must not fail because a hook did
            return


def get_omni_bridge(create: bool = False) -> Optional[OmniRuntimeBridge]:
    """Return the bridge for the process-wide workflow service, if it is wired."""
    from app.api.workflow import get_workflow_service, peek_workflow_service

    service = get_workflow_service() if create else peek_workflow_service()
    if service is None:
        return None
    return OmniRuntimeBridge(service)
