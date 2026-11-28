"""FIX-04 scoped capability discovery.

A capability catalogue is not public information.  The set of tools an installation knows
about reveals other tenants' MCP servers, other owners' integrations and internal service
names, so every surface that lists capabilities must answer with the caller's slice only:

* ``GET /agent/workflows/tools`` — REST discovery for the console/frontend;
* the Planner prompt — the model may only plan with capabilities the caller may execute;
* the Omni prompt — the chat model may only see tools its scope can call.

:class:`ScopedCapabilityIndex` is the single filter behind all three.  It answers from the
**verified** ``ExecutionContext`` (tenant / owner / service / conversation / workspace) and
the MCP server ACL (``MCPServerAccess``); when no verified scope exists the answer is an
empty catalogue, never "everything" — a failed scope resolution is a refusal, not a
wildcard.  Nothing in the request body can widen it.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from app.workflow.safety import ExecutionContext

__all__ = ["ScopedCapabilityIndex", "scope_to_context", "ScopeCatalogueError"]


class ScopeCatalogueError(PermissionError):
    """No verified scope, so no catalogue can be produced (FIX-04)."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")


def scope_to_context(
    scope: Any,
    *,
    conversation_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
) -> Optional[ExecutionContext]:
    """Build the verified execution context of a REST scope, or ``None``.

    Only the credential's own fields are used; ``conversation_id`` / ``workspace_id`` are
    identifiers the caller already bound server-side (the run-time scope authority
    re-verifies them).
    """
    if scope is None or not getattr(scope, "authenticated", False):
        return None
    try:
        return ExecutionContext(
            tenant_id=str(getattr(scope, "tenant_id", "") or ""),
            owner_id=str(getattr(scope, "owner_id", "") or ""),
            service_id=(
                str(getattr(scope, "service_id", None))
                if getattr(scope, "service_id", None) else None
            ),
            conversation_id=conversation_id,
            workspace_id=workspace_id,
        )
    except Exception:  # noqa: BLE001 - an invalid identity is no scope at all
        return None


class ScopedCapabilityIndex:
    """The capabilities, tools and servers one verified scope may see (FIX-04)."""

    def __init__(
        self,
        *,
        registry: Any = None,
        mcp: Any = None,
        office: Any = None,
        tool_policy: Any = None,
    ) -> None:
        self.registry = registry
        self.mcp = mcp
        self.office = office
        self.tool_policy = tool_policy

    # -- scope -------------------------------------------------------------------------
    @staticmethod
    def _is_admin(scope: Any) -> bool:
        """Administrative *within its own tenant*: owner-wide, never tenant-crossing."""
        return bool(getattr(scope, "is_admin", False))

    def server_ids(self, context: Optional[ExecutionContext], *, scope: Any = None) -> set:
        """MCP servers this scope may see (shared + its own tenant/owner/service).

        A scope without a verified context sees none.  ``shared`` servers are visible to
        everyone by declaration; everything else must match the verified dimensions, and an
        administrative role widens only the *owner* dimension inside its own tenant.
        """
        if self.mcp is None or context is None:
            return set()
        admin_owner = self._is_admin(scope) if scope is not None else False
        accessible = getattr(self.mcp, "accessible_servers", None)
        try:
            if callable(accessible):
                return set(accessible(context, admin_owner=admin_owner))
            return set(self.mcp.servers(context))
        except Exception:  # noqa: BLE001 - an unreadable ACL is a refusal
            return set()

    def _service_allowed(self, spec: Any, context: ExecutionContext) -> Tuple[bool, str]:
        if self.tool_policy is None:
            return True, ""
        checker = getattr(self.tool_policy, "is_tool_allowed", None)
        if checker is None:
            return True, ""
        name = getattr(spec, "qualified_name", None) or getattr(spec, "name", "")
        try:
            allowed, reason = checker(name, context.service_id)
        except Exception:  # noqa: BLE001 - a broken policy is a refusal
            return False, "policy_error"
        return bool(allowed), str(reason or "")

    def spec_visible(
        self,
        spec: Any,
        context: Optional[ExecutionContext],
        *,
        scope: Any = None,
        servers: Optional[set] = None,
    ) -> Tuple[bool, str]:
        if context is None:
            return False, "execution_scope_unavailable"
        source = str(getattr(spec, "source", "") or "")
        if source == "mcp":
            parts = str(getattr(spec, "qualified_name", "") or "").split(".")
            visible = servers if servers is not None else self.server_ids(context, scope=scope)
            if len(parts) < 3 or parts[0] != "mcp" or parts[1] not in visible:
                return False, "mcp_server_not_accessible"
        allowed, reason = self._service_allowed(spec, context)
        if not allowed:
            return False, reason or "disallowed_by_profile"
        return True, ""

    # -- catalogue ---------------------------------------------------------------------
    def specs(
        self, context: Optional[ExecutionContext], *, scope: Any = None,
    ) -> List[Any]:
        if self.registry is None or context is None:
            return []
        servers = self.server_ids(context, scope=scope)
        chosen: List[Any] = []
        for spec in self.registry.list_specs():
            visible, _reason = self.spec_visible(spec, context, scope=scope, servers=servers)
            if visible:
                chosen.append(spec)
        return chosen

    def tool_envelopes(
        self, context: Optional[ExecutionContext], *, scope: Any = None,
    ) -> List[Dict[str, Any]]:
        """The REST ``tools`` list for this scope (no hidden server names)."""
        return [
            {
                "qualified_name": spec.qualified_name,
                "capability": spec.capability,
                "source": spec.source,
                "permission": spec.permission,
                "side_effect": spec.side_effect,
                "approval_required": bool(getattr(spec, "approval_required", False))
                or str(getattr(spec, "side_effect", "")) in ("write", "external", "destructive"),
            }
            for spec in self.specs(context, scope=scope)
        ]

    def office_capabilities(self, context: Optional[ExecutionContext]) -> List[str]:
        """Adapter capabilities whose availability was reported as ``available``."""
        if self.office is None or context is None:
            return []
        capabilities = list(getattr(self.office, "capabilities", ()) or ())
        reporter = getattr(self.office, "availability_report", None)
        if not callable(reporter):
            return capabilities
        try:
            report = reporter() or {}
        except Exception:  # noqa: BLE001 - an unreadable adapter is no capability
            return []
        return [
            capability for capability in capabilities
            if str((report.get(capability) or {}).get("status") or "") == "available"
        ]

    def permitted_capabilities(
        self, context: Optional[ExecutionContext], *, scope: Any = None,
    ) -> List[str]:
        """Every capability id this scope may name in a plan (order stable, deduplicated)."""
        ordered: List[str] = []

        def _add(value: Any) -> None:
            text = str(value or "").strip()
            if text and text not in ordered:
                ordered.append(text)

        for capability in self.office_capabilities(context):
            _add(capability)
        for spec in self.specs(context, scope=scope):
            _add(getattr(spec, "capability", ""))
        return ordered

    def filter_requested(
        self,
        requested: Iterable[str],
        context: Optional[ExecutionContext],
        *,
        scope: Any = None,
    ) -> Tuple[List[str], Dict[str, str]]:
        """Split the capabilities a caller asked for into permitted and refused.

        A requested capability that the scope does not hold is **refused**, not silently
        dropped: a plan built on a capability the caller cannot execute would fail later
        with a confusing authorization error.
        """
        permitted = set(self.permitted_capabilities(context, scope=scope))
        allowed: List[str] = []
        refused: Dict[str, str] = {}
        for raw in requested:
            name = str(raw or "").strip()
            if not name or name in allowed:
                continue
            if name in permitted:
                allowed.append(name)
            else:
                refused[name] = "capability_not_permitted"
        return allowed, refused

    def describe(self, context: Optional[ExecutionContext], *, scope: Any = None) -> Dict[str, Any]:
        """Diagnostics for the REST surface: counts only, never another scope's names."""
        servers = self.server_ids(context, scope=scope)
        tools = self.tool_envelopes(context, scope=scope)
        return {
            "scope_bound": context is not None,
            "servers": len(servers),
            "tools": len(tools),
            "capabilities": len(self.permitted_capabilities(context, scope=scope)),
            "role_limited": self._is_admin(scope) if scope is not None else False,
        }

    def registry_summary(self, context: Optional[ExecutionContext], *, scope: Any = None) -> Dict[str, Any]:
        """Registry headline **for this scope** - a raw ``describe()`` would name other scopes'
        namespaces (other tenants' MCP servers), so it is never returned to a caller."""
        specs = self.specs(context, scope=scope)
        by_source: Dict[str, int] = {}
        namespaces: Dict[str, int] = {}
        for spec in specs:
            source = str(getattr(spec, "source", "") or "unknown")
            by_source[source] = by_source.get(source, 0) + 1
            namespace = str(getattr(spec, "namespace", "") or "")
            if namespace:
                namespaces[namespace] = namespaces.get(namespace, 0) + 1
        return {
            "total": len(specs),
            "by_source": by_source,
            "namespaces": namespaces,
            "approval_required": sum(
                1 for spec in specs
                if bool(getattr(spec, "approval_required", False))
                or str(getattr(spec, "side_effect", "")) in ("write", "external", "destructive")
            ),
        }
