"""FIX-01 capability authorization and FIX-05 runtime rule enforcement.

Two gaps are closed in one place so the planner path, the explicit ``plan_steps`` path and
the ordinary Omni path cannot drift apart:

**Capability / tool binding (FIX-01)**
    A step declares a ``capability`` (what the caller granted) and may name a ``tool_name``
    (what actually runs).  Before this module the runtime trusted the named tool: a plan
    granted ``workspace.rag.search`` could set ``tool_name="workspace.file.write"`` and run
    the write.  :meth:`ToolAuthorizationPolicy.authorize` refuses a tool whose declared
    capability differs from the granted capability, and every later decision (permission,
    side effect, approval gate, ledger claim) is taken from that *actual tool's* spec.

**Rule enforcement (FIX-05)**
    :class:`RuleEnforcer` turns the effective rules a run resolved into an executable
    policy: tool deny/allow lists, forced approval, and a tool-call ceiling.  Both the
    workflow runtime and the Omni tool dispatcher call :meth:`RuleEnforcer.check_tool`
    before a handler runs, so "rules are context" becomes "rules are enforced".
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "AuthorizationError",
    "ToolAuthorization",
    "ToolAuthorizationPolicy",
    "RuleEnforcer",
    "RuleViolation",
    "STEP_PERMISSION_HINTS",
    "STEP_SIDE_EFFECT_HINTS",
]

#: Permission floor a capability implies when no registry spec exists (adapter-delegated
#: capabilities, mainly).  The registry spec always wins when one is registered.
STEP_PERMISSION_HINTS: Tuple[Tuple[str, str], ...] = (
    ("workspace.rag.search", "read"),
    ("office.xlsx.analyze", "read"),
    ("office.docx.compare", "read"),
    ("office.pptx.generate", "write"),
    ("workspace.file.write", "write"),
)

STEP_SIDE_EFFECT_HINTS: Tuple[Tuple[str, str], ...] = (
    ("workspace.rag.search", "read"),
    ("office.xlsx.analyze", "read"),
    ("office.docx.compare", "read"),
    ("office.pptx.generate", "write"),
    ("workspace.file.write", "write"),
)

_PERMISSION_RANK = {"read": 0, "write": 1, "admin": 2}


class AuthorizationError(RuntimeError):
    """A step may not run the tool it names (FIX-01)."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")


class RuleViolation(RuntimeError):
    """An effective rule refuses this tool call (FIX-05)."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")


@dataclass(frozen=True)
class ToolAuthorization:
    """The settled execution identity of one step."""

    step_id: str
    capability: str
    tool_name: str
    spec: Any = None
    permission: str = "read"
    side_effect: str = "read"
    approval_required: bool = False
    source: str = "capability"

    def as_dict(self) -> dict:
        return {
            "step_id": self.step_id,
            "capability": self.capability,
            "tool_name": self.tool_name,
            "permission": self.permission,
            "side_effect": self.side_effect,
            "approval_required": self.approval_required,
            "source": self.source,
        }


class ToolAuthorizationPolicy:
    """Bind a step's granted capability to the tool it actually executes (FIX-01)."""

    def __init__(self, registry: Any = None) -> None:
        self.registry = registry
        self.decisions: List[ToolAuthorization] = []

    # -- helpers -----------------------------------------------------------------------
    @staticmethod
    def _hint(table: Sequence[Tuple[str, str]], capability: str, default: str) -> str:
        for prefix, value in table:
            if capability == prefix or capability.startswith(prefix + "."):
                return value
        return default

    def _resolve_spec(self, step: Any) -> Any:
        registry = self.registry
        capability = str(getattr(step, "capability", "") or "")
        tool_name = getattr(step, "tool_name", None)
        if tool_name:
            spec = registry.get(tool_name) if registry is not None else None
            if spec is None:
                raise AuthorizationError("unknown_tool", str(tool_name))
            declared = str(getattr(spec, "capability", "") or "")
            if declared != capability:
                # The only execution authority a step carries is its granted capability.
                raise AuthorizationError(
                    "capability_tool_mismatch",
                    f"granted={capability} tool={getattr(spec, 'qualified_name', tool_name)} capability={declared}",
                )
            return spec
        if registry is None:
            return None
        candidates = [
            spec for spec in registry.by_capability(capability)
            if str(getattr(spec, "capability", "")) == capability
        ]
        if not candidates:
            # A capability that is not (yet) in the catalogue - MCP tools are registered
            # after discovery, adapter capabilities never are - keeps the implied policy.
            return None
        exact = [spec for spec in candidates if getattr(spec, "qualified_name", "") == capability]
        if exact:
            return exact[0]
        if len(candidates) > 1:
            raise AuthorizationError("ambiguous_capability", capability)
        return candidates[0]

    # -- policy ------------------------------------------------------------------------
    def authorize(self, step: Any, granted_capabilities: Iterable[str]) -> ToolAuthorization:
        capability = str(getattr(step, "capability", "") or "")
        granted = {str(item) for item in granted_capabilities}
        if capability not in granted:
            raise AuthorizationError("capability_not_granted", capability)
        spec = self._resolve_spec(step)
        if spec is not None:
            permission = str(getattr(spec, "permission", "read") or "read")
            side_effect = str(getattr(spec, "side_effect", "read") or "read")
            approval = bool(getattr(spec, "approval_required", False))
            source = str(getattr(spec, "source", "registry") or "registry")
            tool_name = str(getattr(spec, "qualified_name", capability))
        else:
            permission = self._hint(STEP_PERMISSION_HINTS, capability, "write")
            side_effect = self._hint(STEP_SIDE_EFFECT_HINTS, capability, "external" if capability.startswith("mcp.") else "write")
            approval = False
            source = "capability"
            tool_name = capability
        # A destructive tool always needs the human gate, whatever the plan says.
        if side_effect == "destructive":
            approval = True
        if getattr(step, "approval_required", False):
            approval = True
        decision = ToolAuthorization(
            step_id=str(getattr(step, "step_id", "")),
            capability=capability,
            tool_name=tool_name,
            spec=spec,
            permission=permission,
            side_effect=side_effect,
            approval_required=approval,
            source=source,
        )
        self.decisions.append(decision)
        return decision

    def authorize_plan(self, plan: Any, granted_capabilities: Iterable[str]) -> List[ToolAuthorization]:
        """Authorize every step of a plan before anything executes (both plan sources)."""
        granted = list(granted_capabilities)
        return [self.authorize(step, granted) for step in getattr(plan, "steps", ())]


def _matches(name: str, patterns: Iterable[str]) -> bool:
    candidate = str(name or "")
    for pattern in patterns:
        text = str(pattern or "").strip()
        if not text:
            continue
        if fnmatch.fnmatchcase(candidate, text):
            return True
        # A capability rule also matches the qualified tool name and vice versa.
        if fnmatch.fnmatchcase(candidate.split(".")[-1], text):
            return True
    return False


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, Mapping):
        return [str(key) for key, enabled in value.items() if enabled]
    if isinstance(value, (list, tuple, set, frozenset)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


class RuleEnforcer:
    """Executable projection of the effective rules a run resolved (FIX-05).

    Recognised keys (all optional, any layer may set them):

    ``tools.deny`` / ``deny_tools`` / ``tool_denylist``
        names or glob patterns (``mcp.*.purge``) that may never run.
    ``tools.allow`` / ``allow_tools``
        when present, only these may run.
    ``tools.approval_required`` / ``require_approval``
        tools that need the human approval gate even if the spec says otherwise.
    ``limits.max_tool_calls`` / ``max_tool_calls``
        a ceiling for one run / one chat session.

    Deny always wins over allow, and neither can be relaxed later: they are applied at call
    time on every path, not only while building a prompt.
    """

    def __init__(self, effective: Optional[Mapping[str, Any]] = None) -> None:
        rules = dict(effective or {})
        self.denied = (
            _as_list(rules.get("tools.deny"))
            + _as_list(rules.get("deny_tools"))
            + _as_list(rules.get("tool_denylist"))
        )
        self.allowed = (
            _as_list(rules.get("tools.allow"))
            + _as_list(rules.get("allow_tools"))
        )
        self.approval_required = (
            _as_list(rules.get("tools.approval_required"))
            + _as_list(rules.get("require_approval"))
        )
        limit = rules.get("limits.max_tool_calls", rules.get("max_tool_calls"))
        self.max_tool_calls: Optional[int]
        try:
            self.max_tool_calls = int(limit) if limit is not None else None
        except (TypeError, ValueError):
            self.max_tool_calls = None
        self.effective = rules

    @classmethod
    def from_resolution(cls, resolution: Any) -> "RuleEnforcer":
        effective = getattr(resolution, "effective", None)
        if effective is None and isinstance(resolution, Mapping):
            effective = resolution
        return cls(effective or {})

    def check_tool(self, *names: str) -> None:
        candidates = [str(name) for name in names if str(name or "").strip()]
        if not candidates:
            return
        for name in candidates:
            if _matches(name, self.denied):
                raise RuleViolation("rule_tool_denied", name)
        if self.allowed and not any(_matches(name, self.allowed) for name in candidates):
            raise RuleViolation("rule_tool_not_allowed", ",".join(candidates))

    def needs_approval(self, *names: str) -> bool:
        return any(_matches(name, self.approval_required) for name in names if str(name or "").strip())

    def check_budget(self, tool_calls: int) -> None:
        if self.max_tool_calls is not None and int(tool_calls) > self.max_tool_calls:
            raise RuleViolation("rule_tool_budget_exceeded", f"{tool_calls}>{self.max_tool_calls}")

    def as_dict(self) -> dict:
        return {
            "denied": list(self.denied),
            "allowed": list(self.allowed),
            "approval_required": list(self.approval_required),
            "max_tool_calls": self.max_tool_calls,
        }
