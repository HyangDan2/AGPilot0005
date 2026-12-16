"""FIX-05 unified Omni tool runtime.

The ordinary agent path (``/agent/runs`` → ``AgentRunner`` → ``langgraph_r1``) used only the
single ``UnifiedToolRegistry`` catalogue: all native, AGTools HTTP, and MCP tools share one boundary.
invisible to a chat, rules were prose in a system prompt, and pre/post-tool hooks fired only
inside a workflow.  :class:`OmniToolRuntime` makes the same stack executable on that path:

* **Catalogue** — the unified registry's MCP tools plus every tool the legacy registry does
  not already expose, filtered by the caller's verified scope (tenant/owner/service and the
  MCP server ACL).  Only permitted capabilities reach the model.
* **Execution** — one dispatch boundary for MCP calls and unified-registry handlers, so a
  chat tool call goes through the same policy as a workflow step.
* **Rules** — :class:`~app.workflow.authorization.RuleEnforcer` checked before every call,
  including the legacy tool path (FIX-03).
* **Approval (FIX-01)** — a tool that changes something (``write``/``external``/
  ``destructive``) or that a rule marks ``approval_required`` never runs on this path without
  a user approval verified by the shared :class:`~app.workflow.safety.ApprovalAuthority`.
  No approval channel exists for a plain chat call, so the call fails closed with
  ``approval_required`` and points at the workflow gate instead of executing.
* **Hooks** — ``before_tool_call`` / ``after_tool_call`` from the shared registry, failing
  closed when a hook blocks.
* **Skills** — bodies and reference resources stay unloaded until ``skill.load`` asks for
  one (lazy/selective), and the model only receives the summaries.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from app.tools.dispatcher import _validate_args_against_schema
from app.workflow.authorization import RuleEnforcer, RuleViolation
from app.workflow.hooks import HookEvent, HookValidationError
from app.workflow.ledger import ExecutionLedger, SIDE_EFFECT_STEPS
from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec
from app.workflow.safety import ApprovalBinding, ApprovalError, ScopeViolation, approval_args_hash

logger = logging.getLogger(__name__)

__all__ = [
    "OmniToolRuntime",
    "OmniToolError",
    "SKILL_LOAD_TOOL",
    "OmniToolPolicyDecision",
    "ApprovalPause",
    "extract_tool_failure",
]

SKILL_LOAD_TOOL = "skill.load"
#: CLOSE-03 A2 (U02): read-only, paginated discovery of the caller's complete Skill/Workflow catalogue.
SKILL_LIST_TOOL = "skill.list"
SKILL_LIST_PAGE = 30
CATALOG_DISCOVER_TOOL = "catalog.discover"
_CATALOG_PAGE_SIZE = 12
_CATALOG_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Optional words to match against tool names and descriptions."},
        "offset": {"type": "integer", "minimum": 0, "description": "Pagination offset returned by the previous page."},
        "name": {"type": "string", "description": "Exact qualified tool name to load its schemas."},
    },
    "additionalProperties": False,
}


def extract_written_artifact(value: Any, *, run_id: str = "") -> Optional[Dict[str, Any]]:
    """Normalize top-level or nested (`file`/`artifact`/`data`) write results into CT-02 contract."""
    if not isinstance(value, Mapping):
        return None
    sources: List[Mapping[str, Any]] = [value]
    for nested_key in ("file", "artifact", "data", "result"):
        nested = value.get(nested_key)
        if isinstance(nested, Mapping):
            sources.append(nested)
            for inner_key in ("file", "artifact", "data"):
                inner = nested.get(inner_key)
                if isinstance(inner, Mapping):
                    sources.append(inner)

    def _first(*keys: str) -> Any:
        for src in sources:
            for k in keys:
                val = src.get(k)
                if val not in (None, ""):
                    return val
        return None

    raw_rel = _first("relative_path", "path", "output_path")
    file_id = _first("file_id")
    artifact_id = _first("artifact_id")
    document_id = _first("document_id")
    if not (raw_rel or file_id or artifact_id or document_id):
        return None

    norm_path = str(raw_rel).strip().lstrip("/") if raw_rel else None
    raw_bytes = _first("bytes", "size_bytes", "size")
    raw_hash = _first("sha256", "content_hash", "checksum")
    norm_hash = str(raw_hash).strip().removeprefix("sha256:") if raw_hash else None
    raw_rev = _first("revision")
    raw_fmt = _first("format")
    if not raw_fmt and norm_path and "." in norm_path:
        raw_fmt = norm_path.rsplit(".", 1)[-1].lower()

    entry: Dict[str, Any] = {}
    if norm_path:
        entry["path"] = norm_path
    if file_id:
        entry["file_id"] = str(file_id)
    if artifact_id:
        entry["artifact_id"] = str(artifact_id)
    if document_id:
        entry["document_id"] = str(document_id)
    if raw_bytes is not None:
        try:
            entry["bytes"] = int(raw_bytes)
        except (TypeError, ValueError):
            pass
    if norm_hash:
        entry["sha256"] = norm_hash
    if raw_rev is not None:
        try:
            entry["revision"] = int(raw_rev)
        except (TypeError, ValueError):
            pass
    if raw_fmt:
        entry["format"] = str(raw_fmt).strip().lower().lstrip(".")
    effective_run_id = _first("run_id") or run_id
    if effective_run_id:
        entry["run_id"] = str(effective_run_id)
    return entry


def extract_tool_failure(value: Any) -> Optional[Tuple[str, str]]:
    """Detect structured failure payloads returned by native/adapter handlers (Result Integrity)."""
    if not isinstance(value, Mapping):
        return None
    status = value.get("status")
    err_obj = value.get("error")
    if status in ("error", "approval_required") and isinstance(err_obj, Mapping):
        ctx = err_obj.get("context") if isinstance(err_obj.get("context"), Mapping) else {}
        # WO-B01-S02 U2.5 (§7.2): the canonical code wins; a reason stays a reason (in context).
        code = str(err_obj.get("code") or ctx.get("reason") or status)
        msg = str(ctx.get("message") or err_obj.get("message") or code)[:500]
        return code, msg
    if value.get("error") is True:
        code = str(value.get("code") or "tool_error")
        msg = str(value.get("message") or code)[:500]
        return code, msg
    if value.get("ok") is False:
        code = str(value.get("code") or (err_obj.get("code") if isinstance(err_obj, Mapping) else "tool_error"))
        msg = str(value.get("message") or (err_obj.get("message") if isinstance(err_obj, Mapping) else err_obj) or code)[:500]
        return code, msg
    return None

#: The parameters an approval is bound to (same set the workflow gate records).
_APPROVAL_TARGET_PARAMS = ("path", "target_path", "id", "uri", "url", "name", "key", "recipient")


def _undeclared_arguments(spec: Any, args: Mapping[str, Any], bound_keys: Sequence[str] = (), *,
                          tool_name: str = "") -> List[str]:
    """Arguments a closed tool schema does not declare (U2.6-HF01 FIX-03).

    A schema is closed when it says so (``additionalProperties: false``) or when it is a ``document.*``
    schema with ``doc_id``: those are the schemas the runtime closes for the model (graph
    ``_attachment_tool_definitions``). Server-bound scope keys are never counted.
    """
    schema = getattr(spec, "input_schema", None) or {}
    props = schema.get("properties") or {}
    names = (tool_name, str(getattr(spec, "name", "")), str(getattr(spec, "capability", "") or ""),
             f"{getattr(spec, 'namespace', '')}.{getattr(spec, 'name', '')}")
    closed = schema.get("additionalProperties") is False or (
        any(n.startswith("document.") for n in names) and "doc_id" in props)
    if not closed or not props:
        return []
    return sorted(k for k in args if k not in props and k not in bound_keys)


class OmniToolError(RuntimeError):
    def __init__(
        self,
        code: str,
        detail: str = "",
        *,
        context: Optional[Mapping[str, Any]] = None,
        retryable: bool = False,
    ) -> None:
        self.code = code
        self.detail = detail
        self.context: Dict[str, Any] = dict(context or {})
        self.retryable = bool(retryable)
        super().__init__(code if not detail else f"{code}: {detail}")


@dataclass(frozen=True)
class OmniToolPolicyDecision:
    """What the common stack settled for one tool call (FIX-01)."""

    tool: str
    capability: Optional[str] = None
    permission: str = "read"
    side_effect: str = "none"
    approval_required: bool = False
    reason: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "tool": self.tool,
            "capability": self.capability,
            "permission": self.permission,
            "side_effect": self.side_effect,
            "approval_required": self.approval_required,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ApprovalPause:
    """Structured pause state emitted when human approval is required before a side effect."""

    approval_id: str
    run_id: str
    tool_name: str
    arguments: Dict[str, Any]
    args_hash: str
    reason: str = "approval_required"
    capability: Optional[str] = None
    contract_revision: Optional[str] = None
    target_file_id: Optional[str] = None
    target_revision: Optional[int] = None
    tool_contract: Optional[Dict[str, Any]] = None
    # CLOSE-04 F03: checksum of the full content shown on the approval card (activation approvals).
    content_checksum: Optional[str] = None


def _rule_names(name: str, spec: Optional[UnifiedToolSpec]) -> Tuple[str, ...]:
    """Names a rule is matched against: the called name, plus a builtin tool's capability."""
    capability = getattr(spec, "capability", None) if spec is not None else None
    if spec is not None and spec.source == "builtin" and capability and capability != name:
        return (name, str(capability))
    return (name,)


class OmniToolRuntime:
    """The single shared execution authority for ordinary agent runs and autonomous runs (A-06)."""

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
        tool_policy: Any = None,
        max_tool_calls: Optional[int] = None,
        approvals: Any = None,
        approval_grants: Optional[Mapping[str, Any]] = None,
        execution_id: str = "",
        allowed_capabilities: Optional[Sequence[str]] = None,
        execution_ledger: Optional[ExecutionLedger] = None,
        approval_required_tools: Sequence[str] = (),
        caller_permission: str = "write",
        is_cancelled: Optional[Callable[[], bool]] = None,
        exclusive_definitions: bool = False,
        pause_on_missing_approval: bool = True,
        side_effects_require_approval: bool = True,
        progressive_discovery: bool = False,
        require_declared_mcp_effects: bool = False,
        discovery_auto_fallback: bool = False,
    ) -> None:
        self.registry = registry
        self.mcp = mcp
        self.hooks = hooks
        self.skills = skills
        self.rules = rules if isinstance(rules, RuleEnforcer) else RuleEnforcer(rules or {})
        self.context = context
        self.service_id = service_id
        self.workspace_id = workspace_id
        self.tool_policy = tool_policy
        self.tool_calls = 0
        self.max_tool_calls = max_tool_calls if max_tool_calls is not None else rules_max(rules)
        self.last_definitions: List[Dict[str, Any]] = []
        self.denied: Dict[str, str] = {}
        self.approvals = approvals
        self.approval_grants: Dict[str, Any] = dict(approval_grants or {})
        self.execution_id = str(execution_id or "")
        self.approved_calls: Dict[str, str] = {}
        # CLOSE-04 F03: server-recorded content binding of an approved call (set by the resume path only).
        self.approval_content_checksums: Dict[str, Optional[str]] = {}
        self.executed: List[str] = []
        self.delegated_contracts: Optional[Dict[str, UnifiedToolSpec]] = None
        self.delegation_budget: Optional[Any] = None
        self.allowed_capabilities: Optional[Tuple[str, ...]] = (
            tuple(dict.fromkeys(allowed_capabilities)) if allowed_capabilities is not None else None
        )
        self.execution_ledger = execution_ledger if execution_ledger is not None else ExecutionLedger()
        self.approval_required_tools = frozenset(approval_required_tools)
        self.caller_permission = caller_permission if caller_permission in ("read", "write", "admin") else "read"
        self.is_cancelled = is_cancelled or (lambda: False)
        self.exclusive_definitions = bool(exclusive_definitions)
        self.pause_on_missing_approval = bool(pause_on_missing_approval)
        self.side_effects_require_approval = bool(side_effects_require_approval)
        self.progressive_discovery = progressive_discovery
        self.require_declared_mcp_effects = require_declared_mcp_effects
        # FIX-09: product runs start with Direct Exposure and switch to progressive discovery only
        # when the provider contract cannot hold every authorized schema (decided before a call).
        self.discovery_auto_fallback = bool(discovery_auto_fallback)
        self.exposure_report: Optional[Dict[str, Any]] = None
        self._loaded_tool_specs: Dict[str, UnifiedToolSpec] = {}
        self.pending_approval: Optional[ApprovalPause] = None
        self.written_artifacts: List[Dict[str, Any]] = []
        self._offered_mcp_specs: Dict[str, UnifiedToolSpec] = {}
        self.hook_events: List[str] = []
        self.dispatched_calls: List[Dict[str, Any]] = []

    # -- catalogue ---------------------------------------------------------------------
    async def ensure_catalogue(self, *, timeout: float = 5.0) -> None:
        """Discover AGTools manifests (A2-01) and accessible MCP servers into UnifiedToolRegistry.

        AGTools discovery reads endpoint, timeout, and auth strictly from runtime Settings/Env
        (zero hardcoded test URLs). MCP discovery remains scoped by caller ACL.
        """
        if self.registry is None:
            return
        # A2-01: Product-path AGTools Dynamic Discovery (config-injected via Settings/Env)
        from app.config import settings as _settings
        from app.tools.dynamic_discovery import DynamicCapabilityDiscovery

        agtools_url = (
            getattr(_settings, "AGTOOLS_BASE_URL", "")
            or getattr(_settings, "AGTOOLS_URL", "")
            or ""
        ).strip()
        if agtools_url and getattr(_settings, "AGTOOLS_ENABLED", True):
            eff_timeout = float(getattr(_settings, "AGTOOLS_TIMEOUT_SECONDS", 0) or timeout)
            discovery = DynamicCapabilityDiscovery(self.registry, timeout_seconds=eff_timeout)
            try:
                await asyncio.wait_for(
                    discovery.sync_agtools_from_http(
                        manifest_path="/api/v1/tools/manifest",
                        manifest_group="agtools_canonical",
                    ),
                    timeout=eff_timeout,
                )
            except Exception:  # noqa: BLE001 - registry already marked stale fail-closed
                pass

        if self.mcp is None:
            return
        servers = self._accessible_servers() or set()
        for server in sorted(servers):
            try:
                await asyncio.wait_for(self.mcp.ensure_tools(server), timeout=timeout)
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

    def _authoritative_scope_values(self) -> Dict[str, Optional[str]]:
        """Resolve server-verified scope identifiers (never from LLM arguments)."""
        binding = None
        try:
            from app.core.auth import current_run_workspace_binding

            binding = current_run_workspace_binding.get()
        except Exception:  # noqa: BLE001
            binding = None
        ws_id = (
            (getattr(binding, "workspace_id", None) if binding is not None else None)
            or self.workspace_id
            or (getattr(self.context, "workspace_id", None) if self.context is not None else None)
        )
        conv_id = (
            (getattr(binding, "conversation_id", None) if binding is not None else None)
            or (getattr(self.context, "conversation_id", None) if self.context is not None else None)
        )
        return {
            "workspace_id": str(ws_id) if ws_id else None,
            "conversation_id": str(conv_id) if conv_id else None,
        }

    def permits_delegated_read(self, spec: UnifiedToolSpec) -> bool:
        policy = self.policy_for(spec.qualified_name, spec=spec)
        return (
            spec.permission == "read"
            and policy.permission == "read"
            and policy.side_effect in {"none", "read"}
            and "run_state_mutation" not in spec.tags
        )

    def _policy_allows(self, spec: UnifiedToolSpec) -> bool:
        if self.delegated_contracts is not None and (
            self.delegated_contracts.get(spec.qualified_name) != spec or not self.permits_delegated_read(spec)
        ):
            return False
        if spec.allowed_services and (not self.service_id or self.service_id not in spec.allowed_services):
            return False
        if self.tool_policy is None:
            return True
        policy = self.tool_policy._resolve() if hasattr(self.tool_policy, "_resolve") else self.tool_policy
        checker = getattr(policy, "is_tool_allowed", None)
        if not callable(checker):
            return False
        try:
            allowed, reason = checker(spec.qualified_name, self.service_id)
            if not allowed and spec.source == "builtin" and spec.capability and spec.capability != spec.qualified_name:
                allowed, reason = checker(spec.capability, self.service_id)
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
        """Tools this caller may see and run (capability/permission/scope filtered)."""
        if self.registry is None:
            return []
        servers = self._accessible_servers()
        scope_vals = self._authoritative_scope_values()
        chosen: List[UnifiedToolSpec] = []
        allow_set = set(self.allowed_capabilities) if self.allowed_capabilities is not None else None
        for spec in self.registry.list_specs():
            if allow_set is not None and spec.qualified_name not in allow_set:
                continue
            if spec.requires_workspace_context and not scope_vals.get("workspace_id"):
                self.denied[spec.qualified_name] = "workspace_context_required"
                continue
            if spec.source == "mcp":
                server = self._server_of(spec)
                if server is None or (servers is not None and server not in servers):
                    continue
                current = getattr(self.mcp, "catalogue_current", None)
                if current is not None and not current(server):
                    continue
            if not self._policy_allows(spec):
                self.denied[spec.qualified_name] = "not_permitted_for_scope"
                continue
            chosen.append(spec)
        return chosen

    def evidence_source(self, name: str) -> Optional[UnifiedToolSpec]:
        """Recheck read authority for a stored result without invoking or approving its source."""
        spec = next((item for item in self.exposed_specs() if item.qualified_name == name), None)
        permissions = ("read", "write", "admin")
        if spec is None or permissions.index(spec.permission) > permissions.index(self.caller_permission):
            return None
        if spec.source == "mcp" and self.mcp is None:
            return None
        if spec.source == "agtools" and self.registry.tool_stale_reason(name):
            return None
        self.rules.check_tool(*_rule_names(name, spec))
        return spec

    def _extension_specs(self, specs: Iterable[UnifiedToolSpec]) -> List[UnifiedToolSpec]:
        """Return currently eligible extension contracts; listing never grants authority."""
        permissions = ("read", "write", "admin")
        chosen = []
        for spec in specs:
            if spec.source not in ("agtools", "mcp"):
                continue
            if permissions.index(spec.permission) > permissions.index(self.caller_permission):
                continue
            if spec.source == "agtools" and self.registry.tool_stale_reason(spec.qualified_name):
                continue
            try:
                self.rules.check_tool(*_rule_names(spec.qualified_name, spec))
            except RuleViolation:
                continue
            chosen.append(spec)
        return chosen

    def _model_specs(self) -> List[UnifiedToolSpec]:
        specs = self.exposed_specs()
        if not self._catalog_enabled():
            return specs
        eligible = {spec.qualified_name: spec for spec in self._extension_specs(specs)}
        # A changed loaded contract is hidden until the model reads its new schema. Keep the
        # old record so a call proposed against it can also be refused at execution.
        return [spec for spec in specs if spec.source not in ("agtools", "mcp")
                or (eligible.get(spec.qualified_name) == spec and self._loaded_tool_specs.get(spec.qualified_name) == spec)]

    def _catalog_enabled(self, *, for_authority: bool = False) -> bool:
        """Is the discovery tool usable now (default), or could it become so in this run (``for_authority``)?

        CLOSE-04 F02: a run fixes its authorized tool set at start. With Direct Exposure and auto-fallback
        the run may switch to discovery later, so the discovery tool must already be authorized; it is still
        offered to the model and executed only while discovery is active.
        """
        active = self.progressive_discovery or (for_authority and self.discovery_auto_fallback)
        if not active or self.registry is None or self.registry.get(CATALOG_DISCOVER_TOOL):
            return False
        try:
            self.rules.check_tool(CATALOG_DISCOVER_TOOL)
        except RuleViolation:
            return False
        # Keep authorized tools immediately visible when discovery itself cannot proceed.
        return not self.rules.needs_approval(CATALOG_DISCOVER_TOOL)

    def plan_exposure(
        self,
        *,
        estimate_tokens: Callable[[str], int],
        context_window_tokens: Optional[int],
        input_budget_tokens: Optional[int],
        prompt_tokens: int,
        max_tools: Optional[int] = None,
        schema_ratio: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """FIX-09: choose Direct Exposure or progressive discovery before a model call.

        Direct is the product default. Discovery is used only when (a) all authorized schemas exceed
        ``schema_ratio`` of the provider context window, (b) a provider-declared tool-count limit is
        exceeded, or (c) prompt + schemas do not fit the provider input contract. An unknown limit is
        never invented. Once a run switches to discovery it stays there (stable catalogue).
        """
        if not self.discovery_auto_fallback:
            return None
        ratio = float(schema_ratio if schema_ratio is not None
                      else os.environ.get("AGCORE_TOOL_SCHEMA_CONTEXT_RATIO", "0.25") or 0.25)
        sticky = bool(self.exposure_report and self.exposure_report.get("mode") == "discovery")
        self.progressive_discovery = False
        direct = self.definitions()
        direct_tokens = int(estimate_tokens(json.dumps(direct, ensure_ascii=False)))
        reasons: List[str] = []
        if sticky:
            reasons.append("discovery_retained_for_run")
        if context_window_tokens and direct_tokens > ratio * int(context_window_tokens):
            reasons.append("tool_schema_context_ratio")
        if max_tools and len(direct) > int(max_tools):
            reasons.append("provider_tool_count_limit")
        if input_budget_tokens and int(prompt_tokens) + direct_tokens > int(input_budget_tokens):
            reasons.append("provider_input_contract")
        mode = "direct"
        if reasons:
            self.progressive_discovery = True
            if self._catalog_enabled() and self._extension_specs(self.exposed_specs()):
                mode = "discovery"
            else:
                self.progressive_discovery = False
                reasons.append("discovery_unavailable")
        visible = self.definitions() if mode == "discovery" else direct
        self.exposure_report = {
            "mode": mode,
            "authorized_tools": len(self.exposed_specs()),
            "model_visible_tools": len(visible),
            "fallback_reasons": reasons,
            "direct_schema_tokens": direct_tokens,
            "visible_schema_tokens": int(estimate_tokens(json.dumps(visible, ensure_ascii=False)))
            if mode == "discovery" else direct_tokens,
            "schema_context_ratio": ratio,
            "context_window_tokens": context_window_tokens,
            "input_budget_tokens": input_budget_tokens,
            "provider_max_tools": max_tools,
        }
        return self.exposure_report

    def discover_catalog(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        specs = self._extension_specs(self.exposed_specs())
        name = args.get("name")
        if name is not None:
            spec = next((item for item in specs if item.qualified_name == name), None)
            if spec is None:
                raise OmniToolError("capability_unavailable", "tool is not available to this run", retryable=False)
            self._loaded_tool_specs[spec.qualified_name] = spec
            definition = self._model_definition(spec, self._authoritative_scope_values())
            return {**definition["function"], "output_schema": spec.output_schema,
                    "error_contract": spec.error_contract, "side_effect": spec.side_effect,
                    "version": spec.version}

        words = str(args.get("query") or "").casefold().split()
        if words:
            specs = [spec for spec in specs if all(word in (
                f"{spec.qualified_name} {spec.description} {' '.join(spec.tags)}".casefold()
            ) for word in words)]
        offset = args.get("offset") or 0
        end = offset + _CATALOG_PAGE_SIZE
        return {"tools": [{"name": spec.qualified_name, "description": spec.description[:240]}
                          for spec in specs[offset:end]],
                "next_offset": end if end < len(specs) else None}

    def contract_hints(self) -> List[str]:
        """Expose owner-declared output/error contracts to the Harness prompt."""
        hints: List[str] = []
        for spec in self._model_specs():
            err_c = getattr(spec, "error_contract", None) or {}
            retryable = err_c.get("retryable_codes") or []
            terminal = err_c.get("terminal_codes") or []
            if retryable or terminal:
                hints.append(
                    f"{spec.qualified_name} (side_effect={spec.side_effect}): "
                    f"retryable={list(retryable)}, terminal={list(terminal)}"
                )
        return hints

    def tool_names(self) -> List[str]:
        specs = self.exposed_specs()
        names = [spec.qualified_name for spec in specs]
        if self._catalog_enabled(for_authority=True) and self._extension_specs(specs):
            names.append(CATALOG_DISCOVER_TOOL)
        if self.skills is not None:
            try:
                if self.skills.discover_skills():
                    names.append(SKILL_LOAD_TOOL)
            except Exception:  # noqa: BLE001
                pass
            names.append(SKILL_LIST_TOOL)
        return names

    def model_tool_names(self) -> List[str]:
        names = [spec.qualified_name for spec in self._model_specs()]
        if self._catalog_enabled() and self._extension_specs(self.exposed_specs()):
            names.append(CATALOG_DISCOVER_TOOL)
        return names

    def _model_definition(self, spec: UnifiedToolSpec, scope_values: Mapping[str, Optional[str]]) -> Dict[str, Any]:
        payload = spec.schema_payload()
        function = payload["function"]
        # The model need not guess values already bound by server-verified scope.
        bound_keys = {key for key in spec.context_inputs if scope_values.get(key) is not None}
        if bound_keys:
            params = dict(function["parameters"])
            params["properties"] = {k: v for k, v in (params.get("properties") or {}).items() if k not in bound_keys}
            params["required"] = [k for k in (params.get("required") or []) if k not in bound_keys]
            function["parameters"] = params
        if self.policy_for(spec.qualified_name, spec=spec).approval_required:
            function["description"] = (
                function["description"].strip() + " [requires human approval: run will pause for user approval]"
            ).strip()
        return payload

    def definitions(self) -> List[Dict[str, Any]]:
        """OpenAI-compatible function schemas for the currently visible tools."""
        scope_values = self._authoritative_scope_values()
        model_specs = self._model_specs()
        self._offered_mcp_specs = {spec.qualified_name: spec for spec in model_specs if spec.source == "mcp"}
        definitions = [self._model_definition(spec, scope_values) for spec in model_specs]
        if self._catalog_enabled() and self._extension_specs(self.exposed_specs()):
            definitions.append({"type": "function", "function": {
                "name": CATALOG_DISCOVER_TOOL,
                "description": "Find optional AGTools and MCP tools. Search by query or browse all pages with no query. "
                               "Use an exact name to load its input and output schemas before calling it.",
                "parameters": _CATALOG_INPUT_SCHEMA,
            }})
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
                            + (f" (+{len(summaries) - 12} more; see skill.list)" if len(summaries) > 12 else "")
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
        if self.skills is not None:
            definitions.append({"type": "function", "function": {
                "name": SKILL_LIST_TOOL,
                "description": ("List every Skill and Workflow this conversation can use (Global and this Workspace), "
                                "with scope, description and status, page by page. Use it to answer what skills or "
                                "workflows exist; an unreadable source is reported, not shown as empty."),
                "parameters": {"type": "object", "properties": {
                    "kind": {"type": "string", "enum": ["skills", "workflows", "all"]},
                    "cursor": {"type": "integer", "minimum": 0}}},
            }})
        self.last_definitions = definitions
        return definitions

    def handles(self, name: str) -> bool:
        if name == SKILL_LIST_TOOL:
            return self.skills is not None
        if name == CATALOG_DISCOVER_TOOL and self._catalog_enabled():
            return True
        if name == SKILL_LOAD_TOOL:
            return self.skills is not None
        return any(spec.qualified_name == name for spec in self.exposed_specs())

    # -- policy ------------------------------------------------------------------------
    def policy_for(
        self, name: str, *, spec: Optional[UnifiedToolSpec] = None, arguments: Optional[Mapping[str, Any]] = None,
    ) -> OmniToolPolicyDecision:
        """What the common stack settles for this tool (FIX-01).

        The *spec* decides permission and side effect (an MCP server's declared policy comes
        from the administrator, never from the model), and a rule may force approval.  Any
        state-changing side effect needs the human gate on this path.
        """
        resolved = spec if spec is not None else self._spec_for(name)
        if resolved is None:
            forced = self.rules.needs_approval(name)
            return OmniToolPolicyDecision(
                tool=name, capability=None, permission="read", side_effect="none",
                approval_required=forced, reason="rule_approval_required" if forced else "not_catalogued",
            )
        capability = str(getattr(resolved, "capability", "") or name)
        side_effect = str(getattr(resolved, "side_effect", "none") or "none")
        permission = str(getattr(resolved, "permission", "read") or "read")
        reasons: List[str] = []
        approval = bool(getattr(resolved, "approval_required", False))
        if approval:
            reasons.append("spec_approval_required")
        if (self.require_declared_mcp_effects and resolved.source == "mcp"
                and "policy_source:annotation" in resolved.tags and side_effect in ("none", "read")):
            # Remote annotations alone cannot release an unknown side effect from the human gate.
            side_effect, permission, approval = "external", "write", True
            reasons.append("unverified_mcp_effect")
        if name in self.approval_required_tools and not approval:
            approval = True
            reasons.append("explicit_approval_required")
        if self.side_effects_require_approval and side_effect in SIDE_EFFECT_STEPS and not approval:
            approval = True
            reasons.append(f"side_effect:{side_effect}")
        if not approval and (
            side_effect == "destructive"
            or (resolved.source == "mcp" and side_effect in SIDE_EFFECT_STEPS)
        ):
            approval = True
            reasons.append(f"side_effect:{side_effect}")
        if self.rules.needs_approval(name, capability) and not approval:
            approval = True
            reasons.append("rule_approval_required")
        return OmniToolPolicyDecision(
            tool=name, capability=capability, permission=permission, side_effect=side_effect,
            approval_required=approval, reason=",".join(reasons),
        )

    def approval_required(self, name: str) -> bool:
        return self.policy_for(name).approval_required

    def _approval_target(self, arguments: Mapping[str, Any]) -> Optional[str]:
        for key in _APPROVAL_TARGET_PARAMS:
            value = arguments.get(key)
            if value not in (None, ""):
                return f"{key}:{value}"[:200]
        return None

    def _verify_approval(
        self, name: str, decision: OmniToolPolicyDecision, arguments: Mapping[str, Any],
    ) -> str:
        """Return the approval id that authorises this exact call, or fail closed (FIX-01).

        The token is verified by the *shared* :class:`ApprovalAuthority` against the
        capability and the exact arguments, so an approval for ``reports/a.md`` can never
        unlock ``reports/b.md``.  A chat call has no approval channel at all: without a token
        the tool does not run and the caller is told to use the workflow gate.
        """
        token = self.approval_grants.get(name)
        delegation = {
            "delegation": "workflow",
            "capability": decision.capability,
            "side_effect": decision.side_effect,
            "reason": decision.reason or "side_effect_requires_approval",
        }
        if token is None:
            if self.pause_on_missing_approval:
                digest = approval_args_hash(dict(arguments))
                self.pending_approval = ApprovalPause(
                    approval_id=f"apreq_{self.execution_id or 'run'}_{digest[:12]}",
                    run_id=self.execution_id,
                    tool_name=name,
                    arguments=dict(arguments),
                    args_hash=digest,
                    tool_contract=(spec.model_dump() if (spec := self._spec_for(name)) and spec.source == "mcp" else None),
                )
            raise OmniToolError(
                "approval_required",
                f"{name}: {decision.reason or 'side_effect_requires_approval'}",
                context=delegation,
            )
        if self.approvals is None or self.context is None:
            # No verifier, no execution: a token nobody can check is not an approval.
            raise OmniToolError(
                "approval_unverifiable", f"{name}: approval authority unavailable", context=delegation,
            )
        expected = ApprovalBinding(
            run_id=self.execution_id or None,
            capability=decision.capability,
            args_hash=approval_args_hash(dict(arguments)),
        )
        try:
            record = self.approvals.verify_user_approval(self.context, token, expected=expected)
        except Exception as exc:  # noqa: BLE001 - every verification failure is a refusal
            code = str(getattr(exc, "code", "") or "approval_rejected")
            raise OmniToolError(
                code, f"{name}: {exc}", context=delegation,
            ) from exc
        return str(getattr(record, "approval_id", "") or "approved")

    def check_tool(self, name: str, arguments: Optional[Mapping[str, Any]] = None) -> OmniToolPolicyDecision:
        """Rules + capability filter + budget + approval, applied on every call."""
        spec = self._spec_for(name)
        try:
            # HF02 FIX-03: a builtin tool is also matched by its capability, so a rule naming
            # ``workspace_<op>`` keeps applying to ``workspace.<op>`` exactly as it did to
            # ``builtin.workspace_<op>``.
            self.rules.check_tool(*_rule_names(name, spec))
        except RuleViolation:
            raise
        if spec is None and name not in (SKILL_LOAD_TOOL, SKILL_LIST_TOOL) and not (
                name == CATALOG_DISCOVER_TOOL and self._catalog_enabled()):
            raise OmniToolError("tool_not_exposed", name)
        if spec is not None and not self._policy_allows(spec):
            raise OmniToolError("capability_not_permitted", name)
        if self.max_tool_calls is not None and self.tool_calls >= int(self.max_tool_calls):
            raise OmniToolError("tool_budget_exceeded", f"{self.tool_calls}/{self.max_tool_calls}")
        try:
            self.rules.check_budget(self.tool_calls + 1)
        except RuleViolation as exc:
            raise OmniToolError(exc.code, exc.detail or name) from exc
        decision = self.policy_for(name, spec=spec, arguments=arguments)
        if decision.approval_required or name in self.approval_grants:
            self.approved_calls[name] = self._verify_approval(name, decision, dict(arguments or {}))
            self.approval_grants.pop(name, None)
        return decision

    def note_tool_call(self, name: str = "") -> None:
        """Charge one tool call to the shared budget (legacy and unified alike)."""
        self.tool_calls += 1
        if name:
            self.executed.append(name)

    async def before_tool_call(
        self, name: str, arguments: Optional[Mapping[str, Any]] = None, *, executor: str = "omni",
    ) -> None:
        if self.delegation_budget is not None:
            from app.runtime.delegation import BudgetRefused

            try:
                self.delegation_budget.consume(tool_calls=1)
            except BudgetRefused as exc:
                raise OmniToolError(exc.code, str(exc), retryable=False) from exc
        await self._dispatch_hook(
            HookEvent.BEFORE_TOOL_CALL,
            {"tool_name": name, "arguments": dict(arguments or {}), "executor": executor,
             "service_id": self.service_id},
        )

    async def after_tool_call(self, name: str, *, status: str = "ok", executor: str = "omni") -> None:
        await self._dispatch_hook(
            HookEvent.AFTER_TOOL_CALL,
            {"tool_name": name, "status": status, "executor": executor, "service_id": self.service_id},
        )

    def _spec_for(self, name: str) -> Optional[UnifiedToolSpec]:
        if self.registry is None:
            return None
        return self.registry.get(name)

    async def _dispatch_hook(self, event: HookEvent, payload: Mapping[str, Any]) -> None:
        self.hook_events.append(str(getattr(event, "value", event)))
        if self.hooks is None:
            return
        try:
            # A-06: Pass actual caller_permission — never escalate to hardcoded "admin"
            result = self.hooks.dispatch(event, {**payload, "workspace_id": self.workspace_id},
                                         granted_permission=self.caller_permission)
            if hasattr(result, "__await__"):
                result = await result
        except HookValidationError:
            raise
        except Exception:  # noqa: BLE001 - an observational hook must not fail a chat
            return
        if getattr(result, "blocked", False):
            raise HookValidationError("hook_blocked_event", detail=str(getattr(event, "value", event)))

    # -- execution ---------------------------------------------------------------------
    async def _persist_declared_artifact(
        self,
        spec: UnifiedToolSpec,
        args: Mapping[str, Any],
        value: Any,
    ) -> Any:
        """STEP 2-C: Persist provider-generated binary artifacts strictly inside OmniToolRuntime
        using server-verified ExecutionScope, overwrite approval protection, Hooks, and Ledger.
        Driven solely by declarative ``spec.output_schema['x-workspace-artifact']`` metadata.
        """
        if not isinstance(value, Mapping):
            return value
        out_schema = spec.output_schema or {}
        art_meta = out_schema.get("x-workspace-artifact")
        if not isinstance(art_meta, Mapping):
            return value
        content_field = str(art_meta.get("content_field") or "content_base64")
        path_field = str(art_meta.get("path_field") or "output_path")
        fallback_name_field = str(art_meta.get("fallback_name_field") or "name")
        mime_field = str(art_meta.get("mime_type_field") or "mime_type")

        data_obj = value.get("data") if isinstance(value.get("data"), Mapping) else value
        raw_b64 = data_obj.get(content_field)
        if not isinstance(raw_b64, str) or not raw_b64.strip():
            return value

        from app.core.auth import current_execution_scope

        scope = current_execution_scope.get()
        ws_id = self._authoritative_scope_values().get("workspace_id")
        if not ws_id or scope is None or not getattr(scope, "authenticated", False):
            return value

        target_path = str(
            args.get(path_field)
            or data_obj.get(path_field)
            or args.get(fallback_name_field)
            or data_obj.get(fallback_name_field)
            or ""
        ).strip().lstrip("/")
        if not target_path:
            return value

        import base64
        import hashlib
        from pathlib import PurePosixPath
        from app.workspace.runtime import get_runtime
        from app.workspace.tools import ensure_agent_writable_path, resolve_file

        ensure_agent_writable_path(target_path)
        raw_bytes = base64.b64decode(raw_b64.strip(), validate=True)
        if not raw_bytes:
            return value

        manager = get_runtime().manager
        existing = None
        try:
            existing = resolve_file(manager, ws_id, scope, path=target_path)
        except Exception:  # noqa: BLE001
            existing = None

        approved_overwrite = spec.qualified_name in self.approved_calls
        if existing is not None and not approved_overwrite:
            if self.pause_on_missing_approval:
                digest = approval_args_hash(dict(args))
                self.pending_approval = ApprovalPause(
                    approval_id=f"apreq_{self.execution_id or 'run'}_{digest[:12]}",
                    run_id=self.execution_id,
                    tool_name=spec.qualified_name,
                    arguments=dict(args),
                    args_hash=digest,
                    reason="overwrite_approval_required",
                    capability=spec.capability,
                    target_file_id=existing.file_id,
                    target_revision=existing.revision,
                )
            raise OmniToolError(
                "approval_required",
                f"{spec.qualified_name}: overwrite of existing file {target_path!r} requires approval",
                context={"path": target_path, "file_id": existing.file_id, "action": "overwrite"},
                retryable=False,
            )

        await self._dispatch_hook(
            HookEvent.BEFORE_FILE_WRITE,
            {"run_id": self.execution_id, "workspace_id": ws_id, "path": target_path},
        )
        pure = PurePosixPath(target_path)
        parent_id = None
        if str(pure.parent) not in ("", "."):
            folder = manager.create_directory(ws_id, scope, str(pure.parent))
            parent_id = folder.file_id
        ident = manager.upload_file(
            ws_id,
            scope,
            pure.name,
            [raw_bytes],
            parent_id=parent_id,
            overwrite=bool(existing is not None and approved_overwrite),
            expected_revision=existing.revision if existing is not None else None,
            mime_type=data_obj.get(mime_field),
        )
        await self._dispatch_hook(
            HookEvent.AFTER_FILE_WRITE,
            {"run_id": self.execution_id, "workspace_id": ws_id, "path": target_path},
        )
        sha = (getattr(ident, "content_hash", None) or hashlib.sha256(raw_bytes).hexdigest()).removeprefix("sha256:")
        rel = (getattr(ident, "relative_path", None) or target_path).lstrip("/")
        merged_data = {k: v for k, v in data_obj.items() if k != content_field}
        merged_data.update(
            {
                "file_id": ident.file_id,
                "path": rel,
                "relative_path": rel,
                "bytes": len(raw_bytes),
                "sha256": sha,
                "revision": ident.revision,
            }
        )
        if isinstance(value.get("data"), Mapping):
            return {**dict(value), "data": merged_data}
        return merged_data

    async def execute(self, name: str, arguments: Optional[Mapping[str, Any]] = None, *, timeout: Optional[float] = None) -> Any:
        args = dict(arguments or {})
        if self.is_cancelled():
            raise OmniToolError("run_cancelled", "run cancelled before dispatch", retryable=False)

        if name == CATALOG_DISCOVER_TOOL and self._catalog_enabled():
            schema_err = _validate_args_against_schema(args, _CATALOG_INPUT_SCHEMA)
            if schema_err:
                raise OmniToolError("invalid_arguments", schema_err, retryable=False)
            self.check_tool(name, args)
            await self.before_tool_call(name, args)
            self.note_tool_call(name)
            self.dispatched_calls.append({"capability": name, "arguments": dict(args)})
            out = self.discover_catalog(args)
            await self.after_tool_call(name)
            return out

        if name == SKILL_LIST_TOOL:
            self.check_tool(name, args)
            await self.before_tool_call(name, args)
            self.dispatched_calls.append({"capability": name, "arguments": dict(args)})
            out = self.list_catalogue(str(args.get("kind") or "all"), args.get("cursor"))
            self.note_tool_call(name)
            await self.after_tool_call(name)
            return out

        if name == SKILL_LOAD_TOOL:
            self.check_tool(name, args)
            await self.before_tool_call(name, args)
            self.dispatched_calls.append({"capability": name, "arguments": dict(args)})
            out = self.load_skill(str(args.get("name") or ""), args.get("reference"))
            self.note_tool_call(name)
            await self.after_tool_call(name)
            return out

        spec = self._spec_for(name)
        if spec is not None and spec.source == "mcp":
            await self.ensure_mcp_contract(spec)
            spec = self._spec_for(name)
        if spec is None:
            raise OmniToolError("capability_unavailable", f"{name} is disabled or not registered", retryable=False)
        loaded_contract = self._loaded_tool_specs.get(name) or self._offered_mcp_specs.get(name)
        if loaded_contract is not None and loaded_contract != spec:
            raise OmniToolError("capability_contract_stale", "Load the current tool schema before execution.", retryable=False)

        # Native Capability Contract & Scope Binding Integrity (WO-R36-PRE Step 1 Closure):
        # Enforce requires_workspace_context and server-verified context_inputs BEFORE schema
        # validation so LLM arguments can NEVER override or widen server-verified scope.
        scope_vals = self._authoritative_scope_values()
        ws_id = scope_vals.get("workspace_id")
        if spec.requires_workspace_context and not ws_id:
            raise OmniToolError(
                "workspace_context_required",
                f"{name} requires an active workspace context",
                retryable=False,
            )
        schema_props = (spec.input_schema or {}).get("properties") or {}
        bound_keys = list(dict.fromkeys([
            *tuple(getattr(spec, "context_inputs", ()) or ()),
            *(("workspace_id",) if spec.source != "mcp" and "workspace_id" in schema_props else ()),
        ]))
        for key in bound_keys:
            auth_val = scope_vals.get(key)
            if auth_val is not None:
                if args.get(key) not in (None, "") and str(args[key]) != str(auth_val):
                    raise OmniToolError(
                        "scope_mismatch",
                        f"{key} {args[key]!r} outside authorized scope",
                        retryable=False,
                    )
                args[key] = auth_val
            elif key in (getattr(spec, "context_inputs", ()) or ()):
                if args.get(key) not in (None, ""):
                    raise OmniToolError(
                        "scope_mismatch",
                        f"{key} {args[key]!r} supplied without server-verified scope",
                        retryable=False,
                    )
                args.pop(key, None)

        # U2.6-HF01 FIX-03: the model-facing schema of this tool is closed, so an argument it does not
        # declare is refused (canonical invalid_request) before dispatch, never silently dropped.
        unknown = _undeclared_arguments(spec, args, bound_keys, tool_name=name) if spec.source != "mcp" else ()
        if unknown:
            raise OmniToolError("invalid_request", f"{name} does not accept argument(s): {', '.join(unknown)}",
                                context={"reason": "unknown_argument", "arguments": unknown,
                                         "accepted": sorted(schema_props)}, retryable=False)
        # Schema validation derived strictly from UnifiedToolSpec.input_schema
        if spec.source == "mcp":
            from app.workflow.mcp_schema import schema_error

            schema_err = schema_error(args, spec.input_schema)
        else:
            schema_err = _validate_args_against_schema(args, spec.input_schema)
        if schema_err:
            raise OmniToolError("invalid_arguments", schema_err, retryable=False)
        if spec.source == "builtin":
            # FIX-10: read-only format/id/hash preflight of managed authoring, before any approval
            # request or ledger claim (an invalid call never asks a human and has no effect).
            from app.library.managed_authoring import PREFLIGHT

            preflight = PREFLIGHT.get(name)
            if preflight is not None:
                preflight(dict(args))

        self.approved_calls.pop(name, None)
        decision = self.check_tool(name, args)
        await self.before_tool_call(name, args)
        if spec.side_effect == "write" and "path" in args:
            await self._dispatch_hook(
                HookEvent.BEFORE_FILE_WRITE,
                {"run_id": self.execution_id, "workspace_id": args.get("workspace_id"), "path": args.get("path")},
            )

        # Idempotency ledger claim for side-effecting calls
        side_effect = decision.side_effect
        args_digest = approval_args_hash(args)
        run_key = self.execution_id or "omni"
        scope_key = self.context.scope_hash() if hasattr(self.context, "scope_hash") else run_key
        idem_key = f"{run_key}:{name}:{args_digest}"
        step_key = f"{name}:{args_digest[:12]}"
        irreversible = side_effect in ("external", "destructive")
        effect = None
        if side_effect in SIDE_EFFECT_STEPS:
            if self.delegation_budget is not None:
                from app.workflow.ledger import EffectIdentity, current_operation_id

                op = current_operation_id.get()
                if not op or self.context is None:
                    raise OmniToolError("effect_operation_missing", "The validated call needs a scoped operation ID.")
                target = self._approval_target(args)
                provider_key = spec.input_schema.get("x-idempotency-key")
                if isinstance(provider_key, str) and isinstance(args.get(provider_key), str) and args[provider_key]:
                    op = approval_args_hash({"provider_key": args[provider_key], "tool": name})
                target_value = target.split(":", 1)[-1].strip().lstrip("/") if target else None
                effect = EffectIdentity(
                    root_run_id=run_key, logical_operation_id=op,
                    tenant_id=self.context.tenant_id, workspace_id=self.context.workspace_id,
                    tool=name, revision=spec.revision_digest(), arguments_digest=args_digest,
                    resource_digest=approval_args_hash({"target": target_value}) if target_value else None,
                    approval_reference=self.approved_calls.get(name),
                )
                step_key = approval_args_hash({"operation": op})
                idem_key = f"{run_key}:{step_key}"
            claim = self.execution_ledger.claim(
                run_key, step_key, idempotency_key=idem_key, scope_key=scope_key, side_effect=side_effect,
                attempt=1, effect=effect,
            )
            if not claim.granted:
                if claim.status == "replay":
                    return claim.replay_result
                code = (
                    "side_effect_outcome_unconfirmed" if effect is not None and claim.status == "recovery_required"
                    else "duplicate_side_effect_blocked"
                )
                raise OmniToolError(code, claim.detail or "already claimed", retryable=False)

        try:
            self.dispatched_calls.append({"capability": name, "arguments": dict(args)})
            if spec.source == "mcp":
                value = await self._call_mcp(spec, args)
            else:
                value = await self._call_registry(spec, args)
            # Result Integrity: structured tool error payloads MUST fail ledger & trace (never succeed).
            failure = extract_tool_failure(value)
            if failure is not None:
                err_code, err_msg = failure
                if err_code == "approval_required" and self.pause_on_missing_approval:
                    digest = approval_args_hash(dict(args))
                    self.pending_approval = ApprovalPause(
                        approval_id=f"apreq_{self.execution_id or 'run'}_{digest[:12]}",
                        run_id=self.execution_id,
                        tool_name=name,
                        arguments=dict(args),
                        args_hash=digest,
                        reason=err_msg or "approval_required",
                        capability=spec.capability,
                    )
                # WO-B01-S02 U2.5 (§7.2): a structured WorkspaceError keeps retryable and its context
                # (reason, document_id, reader_status, ...) on its way to the model.
                err_obj = value.get("error") if isinstance(value, Mapping) else None
                structured = isinstance(err_obj, Mapping) and value.get("status") in ("error", "approval_required")
                err_ctx = dict(err_obj.get("context") or {}) if structured and isinstance(err_obj.get("context"), Mapping) else {}
                raise OmniToolError(err_code, err_msg, context={**err_ctx, "raw_result": dict(value)},
                                    retryable=bool(structured and err_obj.get("retryable")))
            # STEP 2-C: Declarative provider-generated binary artifact persistence inside OmniToolRuntime
            value = await self._persist_declared_artifact(spec, args, value)
        except asyncio.CancelledError:
            if side_effect in SIDE_EFFECT_STEPS:
                self.execution_ledger.mark_uncertain(
                    run_key, step_key, "dispatch_interrupted", idempotency_key=idem_key, scope_key=scope_key,
                )
            raise
        except (HookValidationError, RuleViolation, OmniToolError) as exc:
            if side_effect in SIDE_EFFECT_STEPS:
                # CLOSE-04 F03: a builtin that refused before writing anything (checked under its own lock)
                # reports effect=not_applied; that outcome is known, so it is a plain failure, not "unconfirmed".
                not_applied = (isinstance(exc, OmniToolError) and spec.source == "builtin"
                               and (exc.context or {}).get("effect") == "not_applied")
                if (not not_applied and (effect is not None or irreversible) and isinstance(exc, OmniToolError)
                        and exc.code != "approval_required"):
                    self.execution_ledger.mark_uncertain(
                        run_key, step_key, "side_effect_outcome_unconfirmed",
                        idempotency_key=idem_key, scope_key=scope_key,
                    )
                    raise OmniToolError(
                        "side_effect_outcome_unconfirmed", "The external or irreversible outcome could not be verified.",
                        retryable=False,
                    ) from exc
                if (isinstance(exc, OmniToolError) and exc.code == "approval_required"
                        and self.pending_approval is not None):
                    # CLOSE-02 A3-c: nothing ran; the claim is released so the approved call runs exactly once
                    self.execution_ledger.release(run_key, step_key, idempotency_key=idem_key, scope_key=scope_key)
                else:
                    self.execution_ledger.fail(run_key, step_key, "policy_error", idempotency_key=idem_key, scope_key=scope_key)
            raise
        except (ScopeViolation, ApprovalError) as exc:
            if side_effect in SIDE_EFFECT_STEPS:
                self.execution_ledger.fail(run_key, step_key, f"{exc.code}: {exc}", idempotency_key=idem_key, scope_key=scope_key)
            raise OmniToolError(exc.code, str(exc), retryable=False) from exc
        except Exception as exc:  # noqa: BLE001 - classified by the dispatcher
            if effect is not None or irreversible:
                self.execution_ledger.mark_uncertain(
                    run_key, step_key, "side_effect_outcome_unconfirmed",
                    idempotency_key=idem_key, scope_key=scope_key,
                )
                raise OmniToolError(
                    "side_effect_outcome_unconfirmed", "The external or irreversible outcome could not be verified.",
                    retryable=False,
                ) from exc
            if side_effect in SIDE_EFFECT_STEPS:
                self.execution_ledger.fail(run_key, step_key, str(exc), idempotency_key=idem_key, scope_key=scope_key)
            exc_code = getattr(exc, "code", None)
            if isinstance(exc_code, str) and exc_code.strip():
                code = exc_code.strip()
            else:
                code = "agtools_contract_stale" if "agtools_contract_stale" in str(exc) else "tool_execution_failed"
            retryable = bool(getattr(exc, "retryable", False)) or code in ("transient_backend", "timeout", "upstream_unavailable")
            # U2.6-HF01 FIX-05: an upstream HTTP failure never reaches the model or the user as raw transport
            # text (it names internal URLs); the structured status travels in the context instead.
            response = getattr(exc, "response", None)
            upstream_status = getattr(response, "status_code", None) if response is not None else None
            if isinstance(upstream_status, int):
                raise OmniToolError(code, f"{name}: the tool service answered HTTP {upstream_status}",
                                    context={"upstream_status": upstream_status, "reason": "upstream_http_error"},
                                    retryable=retryable) from exc
            raise OmniToolError(code, f"{name}: {exc}", retryable=retryable) from exc
        finally:
            self.approved_calls.pop(name, None)
            self.approval_content_checksums.pop(name, None)
            self.note_tool_call(name)

        if side_effect in SIDE_EFFECT_STEPS:
            self.execution_ledger.succeed(run_key, step_key, value, idempotency_key=idem_key, scope_key=scope_key)
            if side_effect != "destructive":
                normalized_art = extract_written_artifact(value, run_id=self.execution_id)
                if normalized_art is not None:
                    self.written_artifacts.append(normalized_art)

        await self.after_tool_call(name)
        if spec.side_effect == "write" and "path" in args:
            await self._dispatch_hook(
                HookEvent.AFTER_FILE_WRITE,
                {"run_id": self.execution_id, "workspace_id": args.get("workspace_id"), "path": args.get("path")},
            )
        return value

    async def ensure_mcp_contract(self, spec: UnifiedToolSpec) -> None:
        """Check the same server snapshot for discovery, approval resume and dispatch."""
        server = self._server_of(spec)
        if server is None or self.mcp is None or server not in (self._accessible_servers() or ()):
            raise OmniToolError("capability_not_permitted", spec.qualified_name, retryable=False)
        from app.workflow.mcp import MCPError

        try:
            await self.mcp.ensure_tools(server)
        except MCPError as exc:
            raise OmniToolError(exc.code, spec.qualified_name, retryable=False) from exc
        if self.registry.get(spec.qualified_name) != spec or not self.mcp.catalogue_current(server):
            raise OmniToolError("capability_contract_stale", spec.qualified_name, retryable=False)

    async def _call_mcp(self, spec: UnifiedToolSpec, args: Mapping[str, Any]) -> Any:
        server = self._server_of(spec)
        if server is None or self.mcp is None:
            raise OmniToolError("mcp_unavailable", spec.qualified_name)
        tool = spec.qualified_name.split(".", 2)[2]
        # FIX-01: ``user_approved`` is only true when the shared Approval Authority verified
        # a human token for this exact call (check_tool did that); a tool that merely
        # declares no approval is never claimed as approved on the user's behalf.
        approved = spec.qualified_name in self.approved_calls
        result = await self.mcp.call_tool(
            server, tool, dict(args), user_approved=approved, context=self.context, expected_spec=spec,
        )
        # MCP output is untrusted data: tag it so the prompt-injection guard's work is kept.
        value = {
            "untrusted": True,
            "source": f"mcp:{server}:{tool}",
            "suspicious": bool(getattr(result, "suspicious", False)),
            "content": getattr(result, "content", result),
        }
        if getattr(result, "wire_result", None) is not None:
            value["mcp_result"] = result.wire_result
        if getattr(result, "is_error", False):
            value.update(status="error", error={"code": "mcp_tool_error", "message": "MCP tool reported failure"})
        return value

    async def _call_registry(self, spec: UnifiedToolSpec, args: Mapping[str, Any]) -> Any:
        if self.registry is None:
            raise OmniToolError("tool_not_found", spec.qualified_name)
        # Bridge cryptographically verified Omni Approval into native builtin handlers so
        # verified human approval is honored consistently across Omni and native handlers.
        approval_token = None
        if spec.source == "builtin" and spec.qualified_name in self.approved_calls:
            try:
                from app.core.auth import current_run_approvals

                existing = current_run_approvals.get() or frozenset()
                grant_entries: set[str] = set()
                raw_target = (
                    args.get("output_path")
                    or args.get("new_path")
                    or args.get("path")
                    or args.get("target_path")
                    or args.get("file_id")
                )
                norm_target = str(raw_target or "").strip().lstrip("/")
                if norm_target:
                    # Exact path-scoped token recognized by app.core.auth.has_user_approval()
                    grant_entries.add(f"{spec.capability}:{norm_target}")
                else:
                    grant_entries.add(spec.capability)
                approval_token = current_run_approvals.set(frozenset(existing) | frozenset(grant_entries))
            except Exception:  # noqa: BLE001
                approval_token = None
        try:
            # A-06: Pass caller_permission capped to caller authority — never escalate
            return await self.registry.execute(
                spec.qualified_name, dict(args), context=self.context, granted_permission=self.caller_permission,
            )
        finally:
            if approval_token is not None:
                from app.core.auth import current_run_approvals

                current_run_approvals.reset(approval_token)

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

    def list_catalogue(self, kind: str = "all", cursor: Any = None) -> Dict[str, Any]:
        """CLOSE-03 A2 (U02): the complete current catalogue, paginated; a failed source is reported, never empty."""
        if self.skills is None:
            raise OmniToolError("skills_unavailable")
        start = max(0, int(cursor or 0))
        out: Dict[str, Any] = {"sources": {}}
        degraded = getattr(self.skills, "catalogue_degraded", None)
        workspace_id = self._authoritative_scope_values().get("workspace_id")
        out["sources"]["workspace_skills"] = (
            "degraded" if degraded else ("ok" if workspace_id else "not_bound"))
        if degraded:
            out["degraded"] = [dict(degraded)]
        # CLOSE-03 ADDENDUM 02 R04: one ordered sequence (skills, then workflows) paged by an integer cursor, so
        # every mode lists every item exactly once; totals and next_cursor/complete say where the list ends.
        entries: List[Tuple[str, Dict[str, Any]]] = []
        if kind in ("skills", "all"):
            skills = sorted(self.skills.discover_skills(), key=lambda s: (getattr(s, "scope", "") != "workspace", s.name))
            entries += [("skills", {"name": s.name, "scope": getattr(s, "scope", None) or "global",
                                    "description": (getattr(s, "description", "") or "")[:200],
                                    "version": getattr(s, "version", None)}) for s in skills]
            out["skills_total"] = len(skills)
            conflicts = getattr(self.skills, "project_conflicts", None) or []
            if conflicts:  # present in the Workspace but not usable: say why
                out["unavailable_skills"] = [{"name": str(c.get("skill")), "reason": str(c.get("code"))} for c in conflicts]
        workflows_known = True
        if kind in ("workflows", "all"):
            try:
                from app.api.workflows_library import _summary, library_workflows, project_workflows
                from app.core.auth import current_execution_scope

                scope = current_execution_scope.get()
                items = [*(project_workflows(workspace_id, scope, include_disabled=True) if workspace_id else []),
                         *library_workflows()]
                for item in items:
                    summary = _summary(item)  # the API's own validity contract: valid = no validation errors
                    entries.append(("workflows", {
                        "id": summary["id"], "source": summary["source"], "name": summary["name"],
                        "version": summary["version"], "valid": summary["valid"], "errors": summary["errors"],
                        "enabled": item.get("enabled", True), "checksum": summary["checksum"]}))
                out["workflows_total"] = len(items)
                out["sources"]["workflows"] = "ok"
            except Exception:  # noqa: BLE001 - reported, not "no workflows"
                logger.warning("skill_list_workflows_failed", exc_info=True)
                workflows_known = False
                out["workflows_total"] = None
                out["sources"]["workflows"] = "degraded"
                out.setdefault("degraded", []).append({"code": "workspace_catalogue_degraded", "source": "workflows",
                                                       "retryable": True})
        page = entries[start:start + SKILL_LIST_PAGE]
        for section in ("skills", "workflows"):
            if (section == "skills" and kind in ("skills", "all")) or (section == "workflows" and kind in ("workflows", "all")):
                out[section] = [entry for sec, entry in page if sec == section]
        if start + SKILL_LIST_PAGE < len(entries):
            out["next_cursor"] = start + SKILL_LIST_PAGE
        out["complete"] = "next_cursor" not in out and workflows_known and not degraded
        return out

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
