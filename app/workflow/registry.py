"""WP-07 Unified Tool Registry.

R3 workflows call tools that live in five different places: AGCore built-ins, AGTools
(R2.1 parsers/writers/RAG), external MCP servers, Skill packs and downstream products.
:class:`UnifiedToolRegistry` is the single catalogue for all of them.

Design notes
------------
* One spec type (:class:`UnifiedToolSpec`) carries everything the planner, the approval
  gate and the budget manager need: schemas, capability, permission, side-effect class,
  timeout, error contract and whether user approval is required.
* Legacy AGCore tools are *bridged*, not copied: :meth:`UnifiedToolRegistry.bridge_legacy`
  reads ``app/tools/registry.py`` and maps each ``ToolRegistration`` to a unified spec.
  The legacy runtime and its policy file stay authoritative for exposure.
* Registration is strict.  A duplicate qualified name raises
  :class:`ToolCollisionError`; a second product implementing a capability that another
  source already owns raises :class:`DuplicateCapabilityError` unless the caller
  explicitly supersedes it.  That is the "제품별 중복 구현 방지" guard.
* Schemas are only returned on request (:meth:`select`) so the context budget never
  carries the full catalogue.
"""
from __future__ import annotations

import inspect
import os
import re
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

__all__ = [
    "ToolSource",
    "SideEffect",
    "Permission",
    "ToolCollisionError",
    "DuplicateCapabilityError",
    "ToolNotFound",
    "ToolSpecError",
    "UnifiedToolSpec",
    "ToolRegistrationResult",
    "UnifiedToolRegistry",
    "ContextInput",
    "EvidenceContract",
    "CANVAS_TOOLS_ENV",
    "canvas_tools_enabled",
    "register_native_builtins",
]


CANVAS_TOOLS_ENV = "AGCORE_CANVAS_TOOLS_ENABLED"
_TRUTHY = ("1", "true", "yes", "on")


def canvas_tools_enabled() -> bool:
    """Read the opt-in flag at call time (1/true/yes/on, case-insensitive)."""
    return (os.environ.get(CANVAS_TOOLS_ENV) or "").strip().lower() in _TRUTHY


ContextInput = Literal["conversation_id", "workspace_id"]


class EvidenceContract(BaseModel):
    kind: Literal["workspace_file", "session_attachment"]
    rows: tuple[str, ...] = ()
    id_field: str
    text_fields: tuple[str, ...]
    argument_field: Optional[str] = None
    fallback_inputs: Optional[Dict[str, str]] = None
    fallback_options: Dict[str, Any] = {}


ToolSource = Literal["builtin", "agtools", "mcp", "skill", "downstream"]
SideEffect = Literal["none", "read", "write", "external", "destructive"]
Permission = Literal["read", "write", "admin"]

_TOOL_SOURCES: Tuple[str, ...] = ("builtin", "agtools", "mcp", "skill", "downstream")
_SIDE_EFFECTS: Tuple[str, ...] = ("none", "read", "write", "external", "destructive")
_PERMISSIONS: Tuple[str, ...] = ("read", "write", "admin")
_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,127}$")
_NAMESPACE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,63}$")
_VERSION_RE = re.compile(r"^\d+(\.\d+){0,3}([-+][a-zA-Z0-9.\-]+)?$")


class ToolSpecError(ValueError):
    """Invalid tool specification."""


class ToolCollisionError(ToolSpecError):
    """Two tools claim the same qualified name (namespace + name)."""

    def __init__(self, qualified_name: str, existing: "UnifiedToolSpec", incoming: "UnifiedToolSpec") -> None:
        self.qualified_name = qualified_name
        self.existing = existing
        self.incoming = incoming
        super().__init__(
            f"tool_collision: {qualified_name} "
            f"(registered source={existing.source} version={existing.version}, "
            f"incoming source={incoming.source} version={incoming.version})"
        )


class DuplicateCapabilityError(ToolCollisionError):
    """A second product/source implements a capability another source already owns."""

    def __init__(self, capability: str, qualified_name: str, existing: "UnifiedToolSpec", incoming: "UnifiedToolSpec") -> None:
        self.capability = capability
        super().__init__(qualified_name, existing, incoming)
        self.args = (
            f"duplicate_capability: {capability} is already provided by {existing.qualified_name} "
            f"({existing.source}); {incoming.qualified_name} ({incoming.source}) must supersede explicitly",
        )


class ToolNotFound(KeyError):
    def __init__(self, qualified_name: str) -> None:
        self.qualified_name = qualified_name
        super().__init__(f"tool_not_found: {qualified_name}")


class UnifiedToolSpec(BaseModel):
    """Provider-agnostic description of one callable tool."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    namespace: str
    version: str = "1.0.0"
    description: str = ""
    input_schema: Dict[str, Any] = Field(default_factory=dict)
    output_schema: Optional[Dict[str, Any]] = Field(default_factory=dict)
    mcp_annotations: Optional[Dict[str, Any]] = None
    mcp_revision: Optional[int] = None
    capability: str
    permission: Permission = "read"
    side_effect: SideEffect = "none"
    timeout_seconds: float = 30.0
    error_contract: Dict[str, Any] = Field(default_factory=dict)
    approval_required: bool = False
    source: ToolSource = "builtin"
    tags: Tuple[str, ...] = ()
    allowed_services: Optional[Tuple[str, ...]] = None
    requires_workspace_context: bool = False
    context_inputs: Tuple[str, ...] = ()
    evidence: Optional[Dict[str, Any]] = None

    def revision_digest(self) -> str:
        """Fingerprint the complete published capability contract."""
        from hashlib import sha256
        import json

        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return sha256(canonical.encode()).hexdigest()

    @property
    def parameters(self) -> Dict[str, Any]:
        """Compatibility alias for callers expecting OpenAI-style ``parameters``."""
        return dict(self.input_schema or {"type": "object", "properties": {}})

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not _NAME_RE.match(value or ""):
            raise ValueError("invalid_tool_name")
        if value.count(".") > 0 and value.split(".")[0] == value:
            raise ValueError("invalid_tool_name")
        return value

    @field_validator("namespace")
    @classmethod
    def _validate_namespace(cls, value: str) -> str:
        if not _NAMESPACE_RE.match(value or ""):
            raise ValueError("invalid_tool_namespace")
        return value

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        if not _VERSION_RE.match(value or ""):
            raise ValueError("invalid_tool_version")
        return value

    @field_validator("capability")
    @classmethod
    def _validate_capability(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned or len(cleaned) > 128:
            raise ValueError("invalid_capability")
        return cleaned

    @field_validator("input_schema")
    @classmethod
    def _validate_input_schema(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError("input_schema_must_be_object")
        if value and value.get("type", "object") != "object":
            raise ValueError("input_schema_type_must_be_object")
        return value

    @field_validator("timeout_seconds")
    @classmethod
    def _validate_timeout(cls, value: float) -> float:
        if value is None or not (0 < float(value) <= 600):
            raise ValueError("invalid_timeout")
        return float(value)

    @field_validator("source")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        if value not in _TOOL_SOURCES:
            raise ValueError("invalid_tool_source")
        return value

    @model_validator(mode="after")
    def _consistent_policy(self) -> "UnifiedToolSpec":
        if self.side_effect == "none" and self.permission == "read":
            return self
        # ``external`` + ``read`` is deliberately allowed: a read-only outbound call (web
        # search, remote lookup) crosses the service boundary but persists nothing, so it
        # does not need write authority.  Only state-changing side effects do.
        if self.side_effect in ("write", "destructive") and self.permission == "read":
            raise ValueError("writable_side_effect_requires_write_permission")
        if self.side_effect == "destructive" and not self.approval_required:
            raise ValueError("destructive_tools_require_user_approval")
        return self

    @property
    def qualified_name(self) -> str:
        return f"{self.namespace}.{self.name}"

    @property
    def is_read_only(self) -> bool:
        """True only when the tool neither persists nor leaves the process boundary."""
        return self.side_effect in ("none", "read") and self.permission == "read"

    def schema_payload(self) -> Dict[str, Any]:
        """OpenAI-compatible function schema (used for lazy prompt exposure)."""
        return {
            "type": "function",
            "function": {
                "name": self.qualified_name,
                "description": self.description,
                "parameters": self.input_schema or {"type": "object", "properties": {}},
            },
        }


class ToolRegistrationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    qualified_name: str
    source: ToolSource
    created: bool
    superseded: Optional[str] = None


class UnifiedToolRegistry:
    """Catalogue of every tool an R3 workflow may call."""

    def __init__(self) -> None:
        self._specs: Dict[str, UnifiedToolSpec] = {}
        self._handlers: Dict[str, Callable[..., Any]] = {}
        self._capability_owner: Dict[str, UnifiedToolSpec] = {}
        self._namespaces: Dict[str, ToolSource] = {}
        self._agtools_manifest_hash: Optional[str] = None
        self._agtools_manifest_version: Optional[str] = None
        self._agtools_stale_reason: Optional[str] = None
        self._agtools_stale_by_group: Dict[str, str] = {}
        self._agtools_endpoints: Dict[str, Dict[str, Any]] = {}
        self._agtools_groups: Dict[str, set[str]] = {}
        self._agtools_tool_group: Dict[str, str] = {}

    # -- registration ------------------------------------------------------------------
    def register(
        self,
        spec: UnifiedToolSpec,
        *,
        handler: Optional[Callable[..., Any]] = None,
        replace: bool = False,
        supersede: bool = False,
    ) -> ToolRegistrationResult:
        """Register one tool.

        ``replace=True`` swaps the identical qualified name (used by tests/fixtures);
        ``supersede=True`` declares a deliberate override of a capability owned by
        another source (recorded in the result).
        """
        if not isinstance(spec, UnifiedToolSpec):
            raise ToolSpecError("spec_must_be_UnifiedToolSpec")
        qualified = spec.qualified_name

        owner = self._capability_owner.get(spec.capability)
        existing = self._specs.get(qualified)
        superseded: Optional[str] = None

        if existing is not None:
            identical = (
                existing.source == spec.source
                and existing.capability == spec.capability
                and existing.version == spec.version
            )
            if not (replace or supersede) and not identical:
                raise ToolCollisionError(qualified, existing, spec)

        if owner is not None and owner.qualified_name != qualified and not supersede:
            raise DuplicateCapabilityError(spec.capability, qualified, owner, spec)
        if owner is not None and owner.qualified_name != qualified and supersede:
            superseded = owner.qualified_name
            # Only one live implementation per capability: retire the previous tool.
            self._specs.pop(owner.qualified_name, None)
            self._handlers.pop(owner.qualified_name, None)
            self._capability_owner.pop(spec.capability, None)

        namespace_owner = self._namespaces.get(spec.namespace)
        if namespace_owner is not None and namespace_owner != spec.source and not supersede:
            raise ToolCollisionError(qualified, existing or spec, spec)

        self._specs[qualified] = spec
        self._capability_owner[spec.capability] = spec
        self._namespaces.setdefault(spec.namespace, spec.source)
        if handler is not None:
            if not callable(handler):
                raise ToolSpecError("handler_must_be_callable")
            self._handlers[qualified] = handler
        return ToolRegistrationResult(
            qualified_name=qualified,
            source=spec.source,
            created=existing is None,
            superseded=superseded,
        )

    def unregister(self, qualified_name: str) -> None:
        spec = self._specs.pop(qualified_name, None)
        self._handlers.pop(qualified_name, None)
        if spec is not None and self._capability_owner.get(spec.capability) is spec:
            self._capability_owner.pop(spec.capability, None)

    def replace_mcp_catalogue(self, server_id: str, specs: Sequence[UnifiedToolSpec]) -> None:
        """Publish one fully validated server snapshot on the registry's event loop."""
        namespace = f"mcp.{server_id}"
        incoming = {spec.qualified_name: spec for spec in specs}
        if len(incoming) != len(specs) or self._namespaces.get(namespace, "mcp") != "mcp":
            raise ToolSpecError("invalid_mcp_catalogue")
        before = {name for name, spec in self._specs.items()
                  if spec.namespace == namespace and spec.source == "mcp"}
        for name, spec in incoming.items():
            owner = self._capability_owner.get(spec.capability)
            if (spec.namespace != namespace or spec.source != "mcp" or spec.capability != name
                    or (name in self._specs and name not in before)
                    or (owner is not None and owner.qualified_name not in before)):
                raise ToolSpecError("mcp_catalogue_collision")
        removed = before - incoming.keys()
        owners = {name: owner for name, owner in self._capability_owner.items()
                  if owner.qualified_name not in before}
        self._capability_owner = {**owners, **incoming}
        self._handlers = {name: handler for name, handler in self._handlers.items() if name not in removed}
        if incoming:
            self._namespaces.setdefault(namespace, "mcp")
        self._specs = {**{name: spec for name, spec in self._specs.items() if name not in removed}, **incoming}

    # -- lookup ------------------------------------------------------------------------
    def get(self, qualified_name: str) -> Optional[UnifiedToolSpec]:
        return self._specs.get(qualified_name)

    def require(self, qualified_name: str) -> UnifiedToolSpec:
        spec = self.get(qualified_name)
        if spec is None:
            raise ToolNotFound(qualified_name)
        return spec

    def __contains__(self, qualified_name: object) -> bool:
        return self.get(str(qualified_name)) is not None

    def __len__(self) -> int:
        return len(self._specs)

    def list_specs(self, *, source: Optional[ToolSource] = None) -> List[UnifiedToolSpec]:
        specs = list(self._specs.values())
        if source is not None:
            specs = [spec for spec in specs if spec.source == source]
        return sorted(specs, key=lambda spec: spec.qualified_name)

    def by_namespace(self, namespace: str) -> List[UnifiedToolSpec]:
        return [spec for spec in self.list_specs() if spec.namespace == namespace or spec.namespace.startswith(namespace + ".")]

    def by_capability(self, capability: str) -> List[UnifiedToolSpec]:
        return [spec for spec in self.list_specs() if spec.capability == capability]

    def by_permission(self, permission: Permission) -> List[UnifiedToolSpec]:
        return [spec for spec in self.list_specs() if spec.permission == permission]

    def by_side_effect(self, side_effect: SideEffect) -> List[UnifiedToolSpec]:
        return [spec for spec in self.list_specs() if spec.side_effect == side_effect]

    def requiring_approval(self) -> List[UnifiedToolSpec]:
        return [spec for spec in self.list_specs() if spec.approval_required]

    def namespaces(self) -> Dict[str, ToolSource]:
        return dict(self._namespaces)

    # -- lazy schema exposure ----------------------------------------------------------
    def select(self, qualified_names: Sequence[str]) -> List[UnifiedToolSpec]:
        """Return exactly the requested specs (unknown names are skipped)."""
        chosen: List[UnifiedToolSpec] = []
        for name in qualified_names:
            spec = self._specs.get(name)
            if spec is not None:
                chosen.append(spec)
        return chosen

    def schemas_for(self, qualified_names: Sequence[str]) -> List[Dict[str, Any]]:
        return [spec.schema_payload() for spec in self.select(qualified_names)]

    def all_schemas(self) -> List[Dict[str, Any]]:
        return [spec.schema_payload() for spec in self.list_specs()]

    def _refresh_stale_aggregate(self) -> None:
        if not self._agtools_stale_by_group:
            self._agtools_stale_reason = None
        else:
            # Deterministic aggregate summary across stale manifest groups
            first_key = next(iter(self._agtools_stale_by_group))
            self._agtools_stale_reason = self._agtools_stale_by_group[first_key]

    def mark_agtools_stale(self, reason: str, *, manifest_group: Optional[str] = None) -> None:
        """RC-01: Mark a specific AGTools manifest group (or default) stale on refresh failure."""
        group = (manifest_group or "default").strip() or "default"
        self._agtools_stale_by_group[group] = str(reason or "manifest_refresh_failed")
        self._refresh_stale_aggregate()

    @property
    def agtools_stale_reason(self) -> Optional[str]:
        return self._agtools_stale_reason

    @property
    def agtools_stale_groups(self) -> Dict[str, str]:
        return dict(self._agtools_stale_by_group)

    def group_stale_reason(self, manifest_group: str) -> Optional[str]:
        return self._agtools_stale_by_group.get(manifest_group) or self._agtools_stale_by_group.get("default")

    def tool_stale_reason(self, qualified_name: str) -> Optional[str]:
        group = self._agtools_tool_group.get(qualified_name)
        if group is not None:
            return self._agtools_stale_by_group.get(group) or self._agtools_stale_by_group.get("default")
        return self._agtools_stale_reason

    def endpoint_for(self, qualified_name: str) -> Optional[Dict[str, Any]]:
        return dict(self._agtools_endpoints[qualified_name]) if qualified_name in self._agtools_endpoints else None

    def sync_agtools_manifest(
        self,
        manifest: Dict[str, Any],
        *,
        invoker: Optional[Callable[..., Any]] = None,
        supersede: bool = True,
        manifest_group: str = "default",
    ) -> Dict[str, Any]:
        """G-01: Atomic, strict, multi-manifest AGTools synchronization into UnifiedToolRegistry.

        - Phase 1 validates ALL entries before mutating any registry state (no partial registration).
        - Missing mandatory contracts (description, input_schema/parameters, side_effect/permission)
          fail closed without inventing arbitrary defaults and mark AGTools contracts stale.
        - Namespace / qualified-name collisions against Native (builtin) or MCP tools are blocked.
        - Multiple AGTools manifests (e.g. ``tools_manifest`` vs ``r3_office``) are tracked by
          ``manifest_group`` so syncing one never deletes capabilities owned by another manifest.
        """
        import hashlib
        import json as _json

        if not isinstance(manifest, dict):
            self.mark_agtools_stale("invalid_manifest_payload", manifest_group=manifest_group)
            raise ToolSpecError("invalid_manifest_payload")

        raw_entries = manifest.get("capabilities")
        if raw_entries is None:
            raw_entries = manifest.get("tools")
        if not isinstance(raw_entries, list):
            self.mark_agtools_stale("manifest_missing_entries", manifest_group=manifest_group)
            raise ToolSpecError("manifest_missing_entries")

        # --- Phase 1: Validate every entry BEFORE any mutation (atomic all-or-nothing) ---
        staged_specs: List[Tuple[str, UnifiedToolSpec, Optional[Callable[..., Any]], Dict[str, Any]]] = []
        disabled_names: set[str] = set()
        seen_in_manifest: set[str] = set()

        try:
            for idx, entry in enumerate(raw_entries):
                if not isinstance(entry, dict):
                    raise ToolSpecError(f"invalid_manifest_entry:{idx}")
                # RC-01: Actual AGTools r3/office/capabilities uses "capability" without "name"
                raw_name = str(entry.get("name") or entry.get("capability") or "").strip()
                raw_ns = str(entry.get("namespace") or "").strip()
                if not raw_name:
                    raise ToolSpecError(f"missing_tool_name:{idx}")
                if raw_ns:
                    qualified = f"{raw_ns}.{raw_name}" if not raw_name.startswith(f"{raw_ns}.") else raw_name
                    ns, short_name = (qualified.split(".", 1)[0], qualified.split(".", 1)[1])
                elif "." in raw_name:
                    ns, short_name = raw_name.split(".", 1)
                    qualified = raw_name
                else:
                    ns, short_name = "agtools", raw_name
                    qualified = f"agtools.{raw_name}"

                entry_status = entry.get("status")
                if entry_status is not None and str(entry_status).strip().lower() != "provided":
                    disabled_names.add(qualified)
                    continue
                enabled = entry.get("enabled", True)
                available = entry.get("available", True)
                if not enabled or not available:
                    disabled_names.add(qualified)
                    continue

                if qualified in seen_in_manifest:
                    raise ToolSpecError(f"duplicate_manifest_entry:{qualified}")
                seen_in_manifest.add(qualified)

                # Block cross-source namespace or qualified-name collisions (Native / MCP vs AGTools)
                existing = self._specs.get(qualified)
                if existing is not None and existing.source != "agtools":
                    raise ToolCollisionError(qualified, existing, existing)
                ns_owner = self._namespaces.get(ns)
                if ns_owner is not None and ns_owner != "agtools":
                    raise ToolSpecError(f"namespace_collision:{ns} owned by {ns_owner}")

                # Strict mandatory contract validation — NEVER invent defaults for missing fields!
                description = str(entry.get("description") or "").strip()
                if not description:
                    raise ToolSpecError(f"missing_description:{qualified}")
                raw_schema = entry.get("input_schema") if "input_schema" in entry else entry.get("parameters")
                if not isinstance(raw_schema, dict) or raw_schema.get("type") != "object":
                    raise ToolSpecError(f"missing_or_invalid_input_schema:{qualified}")

                if "side_effect" in entry and entry["side_effect"] is not None:
                    side_effect: SideEffect = entry["side_effect"]
                elif "is_read_only" in entry:
                    side_effect = "read" if bool(entry["is_read_only"]) else "write"
                else:
                    raise ToolSpecError(f"missing_side_effect:{qualified}")

                if "permission" in entry and entry["permission"] is not None:
                    permission: Permission = entry["permission"]
                elif "is_read_only" in entry:
                    permission = "read" if bool(entry["is_read_only"]) else "write"
                else:
                    permission = "read" if side_effect in ("none", "read") else "write"

                output_schema = entry.get("output_schema") or {"type": "object"}
                raw_ep = entry.get("endpoint")
                if isinstance(raw_ep, dict):
                    endpoint = {
                        **raw_ep,
                        "method": str(raw_ep.get("method") or entry.get("method") or "POST").upper(),
                        "path": str(raw_ep.get("path") or "").strip(),
                        "timeout_seconds": float(raw_ep.get("timeout_seconds") or entry.get("timeout_seconds") or 30.0),
                    }
                elif isinstance(raw_ep, str) and raw_ep.strip():
                    # RC-01: Actual AGTools r3/office/capabilities publishes string endpoint + sibling method
                    endpoint = {
                        "method": str(entry.get("method") or "POST").upper(),
                        "path": raw_ep.strip(),
                        "timeout_seconds": float(entry.get("timeout_seconds") or 30.0),
                    }
                else:
                    endpoint = {}
                timeout = float(entry.get("timeout_seconds") or endpoint.get("timeout_seconds") or 30.0)
                error_contract = entry.get("error_contract") or {
                    "type": "object",
                    "error_codes": ["agtools_error", "tool_timeout", "invalid_arguments"],
                }
                approval_req = bool(entry.get("approval_required", side_effect in ("write", "external", "destructive")))

                spec = UnifiedToolSpec(
                    name=short_name,
                    namespace=ns,
                    version=str(entry.get("version") or manifest.get("version") or "1.0.0"),
                    description=description,
                    input_schema=dict(raw_schema),
                    output_schema=dict(output_schema),
                    capability=str(entry.get("capability") or qualified),
                    permission=permission,
                    side_effect=side_effect,
                    timeout_seconds=timeout,
                    error_contract=dict(error_contract),
                    approval_required=approval_req,
                    source="agtools",
                    evidence=dict(entry["evidence"]) if isinstance(entry.get("evidence"), dict) else None,
                )
                handler = None
                if callable(invoker):
                    _qname = qualified
                    _ep = dict(endpoint)
                    try:
                        _sig = inspect.signature(invoker)
                        _accepts_ctx = "context" in _sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
                        )
                    except (TypeError, ValueError):
                        _accepts_ctx = False

                    async def _bound_invoker(
                        _name=_qname,
                        _endpoint=_ep,
                        _with_ctx=_accepts_ctx,
                        _execution_context=None,
                        **kwargs,
                    ):
                        if _with_ctx:
                            res = invoker(_name, kwargs, _endpoint, context=_execution_context)
                        else:
                            res = invoker(_name, kwargs, _endpoint)
                        if inspect.isawaitable(res):
                            return await res
                        return res

                    setattr(_bound_invoker, "_accepts_execution_context", True)
                    handler = _bound_invoker
                staged_specs.append((qualified, spec, handler, endpoint))
        except (ToolSpecError, ToolCollisionError, ValueError) as exc:
            self.mark_agtools_stale(f"manifest_validation_failed:{exc}", manifest_group=manifest_group)
            raise

        # --- Phase 2: Transactional Commit with Full Snapshot Rollback on Failure (A2-01) ---
        snap_specs = dict(self._specs)
        snap_handlers = dict(self._handlers)
        snap_owners = dict(self._capability_owner)
        snap_namespaces = dict(self._namespaces)
        snap_endpoints = {k: dict(v) for k, v in self._agtools_endpoints.items()}
        snap_groups = {k: set(v) for k, v in self._agtools_groups.items()}
        snap_tool_group = dict(self._agtools_tool_group)

        active_names: set[str] = set()
        added: List[str] = []
        updated: List[str] = []
        removed: List[str] = []
        prev_group = set(self._agtools_groups.get(manifest_group, set()))

        try:
            for qualified, spec, handler, endpoint in staged_specs:
                existed = qualified in self._specs
                self.register(spec, handler=handler, supersede=supersede)
                if endpoint:
                    self._agtools_endpoints[qualified] = dict(endpoint)
                self._agtools_tool_group[qualified] = manifest_group
                active_names.add(qualified)
                (updated if existed else added).append(qualified)

            # Unregister disabled or dropped tools belonging ONLY to this manifest_group
            to_remove = (prev_group - active_names) | (disabled_names & set(self._specs.keys()))
            for name_to_drop in sorted(to_remove):
                existing_spec = self._specs.get(name_to_drop)
                if existing_spec is not None and existing_spec.source == "agtools":
                    self.unregister(name_to_drop)
                    self._agtools_endpoints.pop(name_to_drop, None)
                    self._agtools_tool_group.pop(name_to_drop, None)
                    removed.append(name_to_drop)

            self._agtools_groups[manifest_group] = set(active_names)
        except Exception as exc:  # noqa: BLE001 - rollback to exact prior snapshot
            self._specs = snap_specs
            self._handlers = snap_handlers
            self._capability_owner = snap_owners
            self._namespaces = snap_namespaces
            self._agtools_endpoints = snap_endpoints
            self._agtools_groups = snap_groups
            self._agtools_tool_group = snap_tool_group
            self.mark_agtools_stale(f"commit_rollback:{exc}", manifest_group=manifest_group)
            raise
        digest = hashlib.sha256(
            _json.dumps(manifest, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()[:16]
        self._agtools_manifest_hash = digest
        self._agtools_manifest_version = str(manifest.get("version") or "1.0.0")
        # RC-01: Clear stale status ONLY for this manifest_group (never wipe other groups' stale state)
        self._agtools_stale_by_group.pop(manifest_group, None)
        self._refresh_stale_aggregate()
        return {
            "group": manifest_group,
            "version": self._agtools_manifest_version,
            "hash": digest,
            "active": sorted(active_names),
            "added": added,
            "updated": updated,
            "removed": removed,
        }

    # -- execution ---------------------------------------------------------------------
    def get_handler(self, qualified_name: str) -> Optional[Callable[..., Any]]:
        return self._handlers.get(qualified_name)

    async def execute(
        self,
        qualified_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        context: Any = None,
        granted_permission: Permission = "write",
    ) -> Any:
        """Call a tool through the unified catalogue.

        The registry enforces the declared permission floor; the caller must pass the
        permission it was granted (a read-only workflow cannot call a write tool).
        """
        spec = self.require(qualified_name)
        if spec.source == "agtools":
            stale = self.tool_stale_reason(qualified_name)
            if stale:
                raise RuntimeError(f"agtools_contract_stale: {stale}")
        if _PERMISSIONS.index(spec.permission) > _PERMISSIONS.index(granted_permission):
            raise PermissionError(f"permission_denied: {qualified_name} requires {spec.permission}")
        handler = self._handlers.get(qualified_name)
        if handler is None:
            raise ToolNotFound(f"{qualified_name} (no handler bound)")
        kwargs = dict(arguments or {})
        if getattr(handler, "_accepts_execution_context", False):
            result = handler(_execution_context=context, **kwargs)
        else:
            result = handler(**kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    # -- diagnostics -------------------------------------------------------------------
    def describe(self) -> Dict[str, Any]:
        counts: Dict[str, int] = {}
        for spec in self._specs.values():
            counts[spec.source] = counts.get(spec.source, 0) + 1
        return {
            "total": len(self._specs),
            "by_source": counts,
            "namespaces": dict(self._namespaces),
            "approval_required": len(self.requiring_approval()),
        }


def register_native_builtins(registry: UnifiedToolRegistry) -> List[str]:
    """Register AGCore-owned native builtin capabilities directly into UnifiedToolRegistry."""
    from app.library.managed_authoring import (
        project_item_activate,
        project_memory_save,
        project_skill_draft_save,
        project_workflow_draft_save,
    )
    from app.runtime.delegation import DELEGATE, DelegationProposal, delegate, enabled
    from app.runtime.task_state import TaskPlan, update_task_plan
    from app.runtime.tool_evidence import RESTORE, restore_evidence
    from app.tools.builtin.math import calculate
    from app.tools.builtin.text_measure import text_measure
    from app.tools.builtin.system import echo, get_datetime

    registered: List[str] = []
    specs = [
        (
            UnifiedToolSpec(
                name="task_plan_update",
                namespace="system",
                version="1.0.0",
                description="Maintain the current plan and todos for multi-step work. Use stable todo IDs and "
                            "completed tool-call IDs for evidence. This does not verify deliverables.",
                input_schema=TaskPlan.model_json_schema(),
                output_schema={"type": "object", "properties": {"task_state": {"type": "object"}}},
                capability="system.task_plan_update",
                tags=("run_state_mutation",),
                permission="read",
                side_effect="none",
                source="builtin",
            ),
            update_task_plan,
        ),
        (
            UnifiedToolSpec(
                name="evidence_restore", namespace="system", version="1.0.0",
                description="Read an exact segment of an original tool result using its evidence receipt. "
                            "Offsets count Unicode characters. Follow next_offset for more.",
                input_schema={"type": "object", "additionalProperties": False, "properties": {
                    "reference": {"type": "string", "pattern": "^ev-[a-f0-9]{32}$"},
                    "revision": {"type": "integer", "minimum": 1},
                    "sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 4000, "default": 4000},
                }, "required": ["reference", "revision", "sha256"]},
                output_schema={"type": "object"}, capability=RESTORE, permission="read", side_effect="none",
                source="builtin",
            ),
            restore_evidence,
        ),
        (
            UnifiedToolSpec(
                name="echo",
                namespace="system",
                version="1.0.0",
                description="입력받은 텍스트를 그대로 반환합니다.",
                input_schema={
                    "type": "object",
                    "properties": {"text": {"type": "string", "description": "반환할 텍스트"}},
                    "required": ["text"],
                },
                output_schema={"type": "object"},
                capability="system.echo",
                permission="read",
                side_effect="none",
                timeout_seconds=10.0,
                error_contract={"type": "object", "error_codes": ["tool_error"]},
                approval_required=False,
                source="builtin",
            ),
            echo,
        ),
        (
            UnifiedToolSpec(
                name="get_datetime",
                namespace="system",
                version="1.0.0",
                description="현재 시스템의 날짜와 시간 정보를 조회합니다.",
                input_schema={"type": "object", "properties": {}},
                output_schema={"type": "object"},
                capability="system.get_datetime",
                permission="read",
                side_effect="read",
                timeout_seconds=10.0,
                error_contract={"type": "object", "error_codes": ["tool_error"]},
                approval_required=False,
                source="builtin",
            ),
            get_datetime,
        ),
        (
            UnifiedToolSpec(
                name="calculate",
                namespace="math",
                version="1.0.0",
                description="안전한 사칙연산 및 기본 수학 표현식을 계산합니다.",
                input_schema={
                    "type": "object",
                    "properties": {"expression": {"type": "string", "description": "계산할 수식"}},
                    "required": ["expression"],
                },
                output_schema={"type": "object"},
                capability="math.calculate",
                permission="read",
                side_effect="none",
                timeout_seconds=10.0,
                error_contract={"type": "object", "error_codes": ["tool_error"]},
                approval_required=False,
                source="builtin",
            ),
            calculate,
        ),
        (
            UnifiedToolSpec(
                name="measure",
                namespace="text",
                version="1.0.0",
                description="글자 수·단어 수·줄 수·바이트를 정확히 셉니다(NFC 기준, 공백 포함/제외 모두). 텍스트를 주거나 "
                            "Workspace 파일(workspace_id, file_id)을 지정합니다. 'N자' 같은 길이는 어림하지 말고 이 도구 결과로 말하세요.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "잴 텍스트"},
                        "workspace_id": {"type": "string"},
                        "file_id": {"type": "string", "description": "잴 Workspace 파일 id (text 대신)"},
                    },
                    "additionalProperties": False,
                },
                output_schema={"type": "object"},
                capability="text.measure",
                permission="read",
                side_effect="read",
                timeout_seconds=30.0,
                error_contract={"type": "object", "error_codes": ["invalid_arguments", "file_not_readable", "access_denied"]},
                approval_required=False,
                source="builtin",
            ),
            text_measure,
        ),
    ]
    specs.extend([
        (
            UnifiedToolSpec(
                name="memory_save", namespace="project", capability="project.memory_save",
                description="Save a Workspace Memory entry (secret-scanned, scoped). Use it when the user asks to "
                            "remember or record something; you save it after the user's approval. Never ask the user "
                            "to copy or save it manually. The result is read back and verified.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "workspace_id": {"type": "string"},
                        "title": {"type": "string", "minLength": 1, "maxLength": 200},
                        "body": {"type": "string", "minLength": 1, "maxLength": 4000},
                        "category": {"type": "string", "default": "decisions",
                                     "enum": ["architecture", "decisions", "known-issues", "lessons-learned"]},
                        "entry_id": {"type": "string"},
                        "force": {"type": "boolean", "default": False},
                    },
                    "required": ["title", "body"],
                },
                output_schema={"type": "object"},
                permission="write",
                side_effect="write",
                approval_required=True,
                requires_workspace_context=True,
                context_inputs=("workspace_id",),
                source="builtin",
            ),
            project_memory_save,
        ),
        (
            UnifiedToolSpec(
                name="skill_draft_save", namespace="project", capability="project.skill_draft_save",
                description=("Save a Workspace Skill (SKILL.md) as an inactive draft after the user's approval. Use it "
                             "when the user asks to create or change a skill; never ask the user to copy or save it. "
                             "text format: '---\\nname: <skill_id>\\nversion: 1.0.0\\ndescription: <one line>\\n---\\n"
                             "<Markdown instructions>'. Quote YAML values containing ': '. The result returns the "
                             "verified content_hash; to make the skill usable call project.item_activate with it "
                             "(a separate approval)."),
                input_schema={
                    "type": "object",
                    "properties": {
                        "workspace_id": {"type": "string"},
                        "skill_id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_-]{1,63}$",
                                     "description": "Lowercase id; must equal the frontmatter name."},
                        "text": {"type": "string", "minLength": 1,
                                 "description": "Full SKILL.md: YAML frontmatter (name, version, description) + body."},
                        "expected_content_hash": {"type": "string",
                                                  "description": "Required when updating an existing skill."},
                    },
                    "required": ["skill_id", "text"],
                },
                output_schema={"type": "object"},
                permission="write",
                side_effect="write",
                approval_required=True,
                requires_workspace_context=True,
                context_inputs=("workspace_id",),
                source="builtin",
            ),
            project_skill_draft_save,
        ),
        (
            UnifiedToolSpec(
                name="workflow_draft_save", namespace="project", capability="project.workflow_draft_save",
                description=("Save a Workspace Workflow (agcore.workflow/1) as an inactive draft after the user's "
                             "approval; never ask the user to copy or save it. definition: {schema:'agcore.workflow/1', "
                             "id:<workflow_id>, version:'1.0.0', name, inputs:[{name,type}], steps:[{step_id, name, "
                             "capability, depends_on?}]}. To make it usable call project.item_activate with the "
                             "returned content_hash (a separate approval)."),
                input_schema={
                    "type": "object",
                    "properties": {
                        "workspace_id": {"type": "string"},
                        "workflow_id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{1,63}$",
                                        "description": "Lowercase letters, digits and '-' only."},
                        "definition": {"type": ["object", "string"]},
                        "expected_content_hash": {"type": "string",
                                                  "description": "Required when updating an existing workflow."},
                    },
                    "required": ["workflow_id", "definition"],
                },
                output_schema={"type": "object"},
                permission="write",
                side_effect="write",
                approval_required=True,
                requires_workspace_context=True,
                context_inputs=("workspace_id",),
                source="builtin",
            ),
            project_workflow_draft_save,
        ),
        (
            UnifiedToolSpec(
                name="item_activate", namespace="project", capability="project.item_activate",
                description=("Activate (or deactivate) a saved Workspace Skill or Workflow so it can be used. Call it "
                             "only when the user asked to make it usable, with the content_hash returned by the draft "
                             "save. It runs after its own explicit approval, is bound to that exact content, and the "
                             "result is read back from the runtime catalogue."),
                input_schema={
                    "type": "object",
                    "properties": {
                        "workspace_id": {"type": "string"},
                        "kind": {"type": "string", "enum": ["skills", "workflows"]},
                        "item_id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_-]{1,63}$"},
                        "expected_content_hash": {"type": "string", "minLength": 1},
                        "configuration_checksum": {
                            "type": "string", "minLength": 1,
                            "description": ("Optional. Only after an activation_content_changed refusal: the "
                                            "current_configuration_checksum it reported, after you re-read and "
                                            "verified the changed files. Binds the new approval to that content.")},
                        "enabled": {"type": "boolean", "default": True},
                    },
                    "required": ["kind", "item_id", "expected_content_hash"],
                },
                output_schema={"type": "object"},
                permission="write",
                side_effect="write",
                approval_required=True,
                requires_workspace_context=True,
                context_inputs=("workspace_id",),
                source="builtin",
            ),
            project_item_activate,
        ),
    ])
    if enabled():
        specs.append((
            UnifiedToolSpec(
                name="delegate", namespace="system", capability=DELEGATE,
                description="Delegate bounded independent or dependent subtasks. List exact tool identities from the "
                            "current catalogue and only the references each child requires. Children can execute read-only "
                            "tools only. Evaluate child evidence and propose any required changes from the parent.",
                input_schema=DelegationProposal.model_json_schema(),
                output_schema={"type": "object"},
                tags=("run_state_mutation",),
            ),
            delegate,
        ))
    for spec, handler in specs:
        registry.register(spec, handler=handler, supersede=True)
        registered.append(spec.qualified_name)
    return registered
