"""FIX-05 unified Omni tool runtime.

The ordinary agent path (``/agent/runs`` → ``AgentRunner`` → ``langgraph_r1``) used only the
legacy ``app.tools.registry`` catalogue: an MCP server registered in the workflow stack was
invisible to a chat, rules were prose in a system prompt, and pre/post-tool hooks fired only
inside a workflow.  :class:`OmniToolRuntime` makes the same stack executable on that path:

* **Catalogue** — the unified registry's MCP tools plus every tool the legacy registry does
  not already expose, filtered by the caller's verified scope (tenant/owner/service and the
  MCP server ACL).  Only permitted capabilities reach the model.
* **Execution** — one dispatch boundary for MCP calls and unified-registry handlers, so a
  chat tool call goes through the same policy as a workflow step.
* **Rules** — :class:`~app.workflow.authorization.RuleEnforcer` checked before every call.
* **Hooks** — ``before_tool_call`` / ``after_tool_call`` from the shared registry, failing
  closed when a hook blocks.
* **Skills** — bodies and reference resources stay unloaded until ``skill.load`` asks for
  one (lazy/selective), and the model only receives the summaries.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from app.workflow.authorization import RuleEnforcer, RuleViolation
from app.workflow.hooks import HookEvent, HookValidationError
from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec

__all__ = ["OmniToolRuntime", "OmniToolError", "SKILL_LOAD_TOOL"]

SKILL_LOAD_TOOL = "skill.load"


class OmniToolError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")


class OmniToolRuntime:
    """The shared workflow stack, executable from an ordinary agent run."""

    def __init__(
        self,
        *,
        registry: Optional[UnifiedToolRegistry] = None,
        mcp: Any = None,
        hooks: Any = None,
        skills: Any = None,
        rules: Optional[RuleEnforcer | Mapping[str, Any]] = None,
        context: Any = None,
        service_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        legacy_names: Iterable[str] = (),
        tool_policy: Any = None,
        max_tool_calls: Optional[int] = None,
    ) -> None:
        self.registry = registry
        self.mcp = mcp
        self.hooks = hooks
        self.skills = skills
        self.rules = rules if isinstance(rules, RuleEnforcer) else RuleEnforcer(rules or {})
        self.context = context
        self.service_id = service_id
        self.workspace_id = workspace_id
        self.legacy_names = {str(name) for name in legacy_names}
        self.tool_policy = tool_policy
        self.tool_calls = 0
        self.max_tool_calls = max_tool_calls if max_tool_calls is not None else rules_max(rules)
        self.last_definitions: List[Dict[str, Any]] = []
        self.denied: Dict[str, str] = {}

    # -- catalogue ---------------------------------------------------------------------
    async def ensure_catalogue(self, *, timeout: float = 5.0) -> None:
        """Discover the MCP servers this caller may see, once per process lifetime.

        A registered server that was never discovered has no tools to expose, so a chat
        could not call it.  Discovery is bounded and best-effort: an unreachable server
        degrades to "no MCP tools" instead of failing the chat.
        """
        if self.mcp is None or self.registry is None:
            return
        servers = self._accessible_servers() or set()
        for server in sorted(servers):
            prefix = f"mcp.{server}."
            if any(spec.qualified_name.startswith(prefix) for spec in self.registry.list_specs()):
                continue
            try:
                await asyncio.wait_for(self.mcp.connect(server), timeout=timeout)
                await asyncio.wait_for(self.mcp.discover_tools(server), timeout=timeout)
            except Exception:  # noqa: BLE001 - an unavailable server exposes nothing
                continue

    # -- scope -------------------------------------------------------------------------
    def _server_of(self, spec: UnifiedToolSpec) -> Optional[str]:
        parts = spec.qualified_name.split(".")
        if spec.source == "mcp" and len(parts) >= 3 and parts[0] == "mcp":
            return parts[1]
        return None

    def _accessible_servers(self) -> Optional[set]:
        if self.mcp is None:
            return None
        try:
            return set(self.mcp.servers(self.context))
        except Exception:  # noqa: BLE001 - an unreadable ACL is fail-closed below
            return set()

    def _policy_allows(self, spec: UnifiedToolSpec) -> bool:
        if self.tool_policy is None:
            return True
        try:
            allowed, reason = self.tool_policy.is_tool_allowed(spec.qualified_name, self.service_id)
        except Exception:  # noqa: BLE001 - a broken policy is a refusal
            return False
        if allowed:
            return True
        # An MCP tool is governed by its server ACL, which was already checked; the legacy
        # service tool profile has no entry for a server the caller owns.
        if spec.source == "mcp" and str(reason or "").startswith("disallowed_by_profile"):
            return True
        return False

    def exposed_specs(self) -> List[UnifiedToolSpec]:
        """Tools this caller may see and run (capability/permission filtered)."""
        if self.registry is None:
            return []
        servers = self._accessible_servers()
        chosen: List[UnifiedToolSpec] = []
        for spec in self.registry.list_specs():
            if spec.qualified_name in self.legacy_names:
                continue  # already exposed natively by the legacy catalogue
            if spec.source == "mcp":
                server = self._server_of(spec)
                if server is None or (servers is not None and server not in servers):
                    continue
            if not self._policy_allows(spec):
                self.denied[spec.qualified_name] = "not_permitted_for_scope"
                continue
            chosen.append(spec)
        return chosen

    def tool_names(self) -> List[str]:
        names = [spec.qualified_name for spec in self.exposed_specs()]
        if self.skills is not None:
            try:
                if self.skills.discover_skills():
                    names.append(SKILL_LOAD_TOOL)
            except Exception:  # noqa: BLE001
                pass
        return names

    def definitions(self) -> List[Dict[str, Any]]:
        """OpenAI-compatible function schemas for the model (lazy: it gets names + schema)."""
        definitions = [spec.schema_payload() for spec in self.exposed_specs()]
        if self.skills is not None:
            try:
                summaries = self.skills.discover_skills()
            except Exception:  # noqa: BLE001
                summaries = []
            if summaries:
                definitions.append({
                    "type": "function",
                    "function": {
                        "name": SKILL_LOAD_TOOL,
                        "description": (
                            "Load one skill's body (and optional reference) on demand. "
                            "Available skills: " + ", ".join(item.name for item in summaries[:12])
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "reference": {"type": "string"},
                            },
                            "required": ["name"],
                        },
                    },
                })
        self.last_definitions = definitions
        return definitions

    def handles(self, name: str) -> bool:
        if name == SKILL_LOAD_TOOL:
            return self.skills is not None
        return any(spec.qualified_name == name for spec in self.exposed_specs())

    # -- policy ------------------------------------------------------------------------
    def check_tool(self, name: str) -> None:
        """Rules + capability filter, applied on every call."""
        try:
            self.rules.check_tool(name)
        except RuleViolation:
            raise
        spec = self._spec_for(name)
        if spec is None and name != SKILL_LOAD_TOOL:
            raise OmniToolError("tool_not_exposed", name)
        if spec is not None and not self._policy_allows(spec):
            raise OmniToolError("capability_not_permitted", name)
        if self.max_tool_calls is not None and self.tool_calls >= int(self.max_tool_calls):
            raise OmniToolError("tool_budget_exceeded", f"{self.tool_calls}/{self.max_tool_calls}")

    def _spec_for(self, name: str) -> Optional[UnifiedToolSpec]:
        if self.registry is None:
            return None
        return self.registry.get(name)

    async def _dispatch_hook(self, event: HookEvent, payload: Mapping[str, Any]) -> None:
        if self.hooks is None:
            return
        try:
            result = self.hooks.dispatch(event, dict(payload), granted_permission="admin")
            if hasattr(result, "__await__"):
                result = await result
        except HookValidationError:
            raise
        except Exception:  # noqa: BLE001 - an observational hook must not fail a chat
            return
        if getattr(result, "blocked", False):
            raise HookValidationError("hook_blocked_event", detail=str(getattr(event, "value", event)))

    # -- execution ---------------------------------------------------------------------
    async def execute(self, name: str, arguments: Optional[Mapping[str, Any]] = None, *, timeout: Optional[float] = None) -> Any:
        args = dict(arguments or {})
        self.check_tool(name)
        if name == SKILL_LOAD_TOOL:
            return self.load_skill(str(args.get("name") or ""), args.get("reference"))
        await self._dispatch_hook(
            HookEvent.BEFORE_TOOL_CALL,
            {"tool_name": name, "arguments": args, "executor": "omni", "service_id": self.service_id},
        )
        try:
            spec = self._spec_for(name)
            if spec is None:
                raise OmniToolError("tool_not_found", name)
            if spec.source == "mcp":
                value = await self._call_mcp(spec, args)
            else:
                value = await self._call_registry(spec, args)
        except (HookValidationError, RuleViolation, OmniToolError):
            raise
        except Exception as exc:  # noqa: BLE001 - classified by the dispatcher
            raise OmniToolError("tool_execution_failed", f"{name}: {type(exc).__name__}") from exc
        finally:
            self.tool_calls += 1
        await self._dispatch_hook(
            HookEvent.AFTER_TOOL_CALL,
            {"tool_name": name, "status": "ok", "executor": "omni", "service_id": self.service_id},
        )
        return value

    async def _call_mcp(self, spec: UnifiedToolSpec, args: Mapping[str, Any]) -> Any:
        server = self._server_of(spec)
        if server is None or self.mcp is None:
            raise OmniToolError("mcp_unavailable", spec.qualified_name)
        tool = spec.qualified_name.split(".", 2)[2]
        result = await self.mcp.call_tool(
            server, tool, dict(args), user_approved=not spec.approval_required, context=self.context,
        )
        # MCP output is untrusted data: tag it so the prompt-injection guard's work is kept.
        return {
            "untrusted": True,
            "source": f"mcp:{server}:{tool}",
            "suspicious": bool(getattr(result, "suspicious", False)),
            "content": getattr(result, "content", result),
        }

    async def _call_registry(self, spec: UnifiedToolSpec, args: Mapping[str, Any]) -> Any:
        if self.registry is None:
            raise OmniToolError("tool_not_found", spec.qualified_name)
        granted = "read" if getattr(spec, "is_read_only", False) else "write"
        return await self.registry.execute(
            spec.qualified_name, dict(args), context=self.context, granted_permission=granted,
        )

    # -- skills ------------------------------------------------------------------------
    def skill_catalog(self) -> List[Dict[str, Any]]:
        if self.skills is None:
            return []
        try:
            return [
                {"name": item.name, "description": getattr(item, "description", "")}
                for item in self.skills.discover_skills()
            ]
        except Exception:  # noqa: BLE001
            return []

    def load_skill(self, name: str, reference: Any = None) -> Dict[str, Any]:
        """Load a skill body (and one reference resource) only when it is asked for."""
        if self.skills is None:
            raise OmniToolError("skills_unavailable")
        if not name:
            raise OmniToolError("skill_name_required")
        try:
            loaded = self.skills.load_skill(name)
        except Exception as exc:  # noqa: BLE001 - unknown/format problems are a tool error
            raise OmniToolError("skill_not_found", f"{name}: {type(exc).__name__}") from exc
        body = getattr(loaded, "instructions", "") or ""
        payload: Dict[str, Any] = {
            "name": getattr(loaded, "name", name),
            "body": body,
        }
        if reference:
            references = getattr(loaded, "references", None) or {}
            key = str(reference)
            if key in references:
                payload["reference"] = {"name": key, "content": references[key]}
            else:
                payload["reference"] = {"name": key, "error": "reference_not_found"}
        return payload


def rules_max(rules: Any) -> Optional[int]:
    enforcer = rules if isinstance(rules, RuleEnforcer) else None
    return enforcer.max_tool_calls if enforcer is not None else None
