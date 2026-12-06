"""R2.1 / AGTools integration strategy — capability interface, Mock and Runtime adapters.

R3 workflows must be able to run acceptance scenarios long before the real AGTools
runtime is reachable.  The contract therefore has three parts:

* :class:`OfficeCapabilityAdapter` — the five capabilities R3 depends on:
  ``workspace.rag.search``, ``office.xlsx.analyze``, ``office.docx.compare``,
  ``office.pptx.generate``, ``workspace.file.write``.
* :class:`MockOfficeAdapter` — deterministic, in-memory implementation used by
  pre-development and Acceptance Scenario A.  It never touches the network.
* :class:`RuntimeOfficeAdapter` — HTTP client for the real AGTools/R2.1 endpoints.  It
  validates every response against the same contract and refuses to be used with a
  missing base URL, so the switch from mock to runtime is a configuration change only.

The adapters exchange plain dictionaries at the boundary (JSON-serialisable), which is
also what the MCP/AGTools cross-repository contract uses.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from abc import ABC, abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, ClassVar, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "OFFICE_CAPABILITIES",
    "AGTOOLS_PROVIDED_CAPABILITIES",
    "SERVICE_AGCORE",
    "SERVICE_AGTOOLS",
    "CAPABILITY_SERVICE",
    "SERVICE_PROVIDED_CAPABILITIES",
    "SERVICE_IDENTITY_HEADERS",
    "SCOPE_OVERRIDE_KEYS",
    "CAPABILITY_MANIFEST_PATH",
    "OfficeAdapterError",
    "OfficeAdapterUnavailable",
    "OfficeHealth",
    "OfficeAvailability",
    "OfficeResult",
    "AdapterCallScope",
    "OfficeCapabilityAdapter",
    "MockOfficeAdapter",
    "RuntimeOfficeAdapter",
    "HttpTransport",
    "get_office_adapter",
    "assert_adapter_allowed",
]

#: Capability ids are the contract between the planner and the adapters.
OFFICE_CAPABILITIES: Tuple[str, ...] = (
    "workspace.rag.search",
    "office.xlsx.analyze",
    "office.docx.compare",
    "office.pptx.generate",
    "workspace.file.write",
)

#: Capability owners (WO-INT-01).  Two of the five capabilities are AGCore's and three are
#: AGTools': a single HTTP root cannot serve both, because each service owns different state
#: and different identity rules.  ``CAPABILITIES`` is therefore split by owner and the runtime
#: adapter routes every capability to the service that really provides it.
SERVICE_AGCORE: str = "agcore"
SERVICE_AGTOOLS: str = "agtools"

CAPABILITY_SERVICE: Dict[str, str] = {
    "workspace.rag.search": SERVICE_AGCORE,
    "workspace.file.write": SERVICE_AGCORE,
    "office.xlsx.analyze": SERVICE_AGTOOLS,
    "office.docx.compare": SERVICE_AGTOOLS,
    "office.pptx.generate": SERVICE_AGTOOLS,
}

#: What each service declares in its own ``GET /api/v1/r3/office/capabilities`` manifest
#: (AGCORE: ``app/knowledge/r3_bridge.py``, AGTools: ``app/api/v1/r3_office.py``).  A service is
#: only trusted for its own half: a root that advertised the other service's capability is
#: ignored, never routed there.
SERVICE_PROVIDED_CAPABILITIES: Dict[str, frozenset] = {
    SERVICE_AGCORE: frozenset({"workspace.rag.search", "workspace.file.write"}),
    SERVICE_AGTOOLS: frozenset({
        "office.xlsx.analyze", "office.docx.compare", "office.pptx.generate",
    }),
}


def default_office_capability_specs() -> List[Dict[str, Any]]:
    """Owner-declared UnifiedToolSpec payloads for the 5 shared R3 office/workspace capabilities.

    AGCore owns ``workspace.rag.search`` and ``workspace.file.write`` (``source="builtin"``);
    AGTools owns ``office.docx.compare``, ``office.xlsx.analyze``, and ``office.pptx.generate``
    (``source="agtools"``). Callers consume these specs through ``UnifiedToolRegistry`` rather
    than duplicating schemas in harness modules (WO-R35-FIX001 FIX-002).
    """
    return [
        {
            "name": "rag.search",
            "namespace": "workspace",
            "version": "1.0.0",
            "capability": "workspace.rag.search",
            "source": "builtin",
            "permission": "read",
            "side_effect": "read",
            "approval_required": False,
            "timeout_seconds": 30.0,
            "description": "Search workspace documents for matching text snippets and hit count.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "workspace_id": {"type": "string", "description": "Active workspace ID"},
                    "query": {"type": "string", "description": "Search query term or phrase"},
                    "limit": {"type": "integer", "description": "Maximum hits to return", "minimum": 1, "maximum": 20},
                },
                "required": ["query"],
            },
            "output_schema": {
                "type": "object",
                "properties": {"hit_count": {"type": "integer"}, "hits": {"type": "array"}},
            },
            "error_contract": {
                "retryable_codes": ["transient_backend", "timeout", "temporarily_unavailable"],
                "terminal_codes": ["scope_mismatch", "invalid_arguments"],
            },
        },
        {
            "name": "file.write",
            "namespace": "workspace",
            "version": "1.0.0",
            "capability": "workspace.file.write",
            "source": "builtin",
            "permission": "write",
            "side_effect": "write",
            "approval_required": False,
            "timeout_seconds": 30.0,
            "description": "Write or update a text/markdown file in the active workspace.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "workspace_id": {"type": "string", "description": "Active workspace ID"},
                    "path": {"type": "string", "description": "Relative target file path (e.g. results/out.md)"},
                    "content": {"type": "string", "description": "Exact text content to write"},
                    "overwrite": {"type": "boolean", "description": "Allow overwriting an existing file"},
                },
                "required": ["path", "content"],
            },
            "output_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "bytes": {"type": "integer"}},
            },
            "error_contract": {
                "retryable_codes": [],
                "terminal_codes": ["scope_mismatch", "invalid_arguments", "approval_required"],
            },
        },
        {
            "name": "docx.compare",
            "namespace": "office",
            "version": "1.0.0",
            "capability": "office.docx.compare",
            "source": "agtools",
            "permission": "read",
            "side_effect": "read",
            "approval_required": False,
            "timeout_seconds": 30.0,
            "description": "Compare two DOCX/text revisions and return added/removed lines.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "base_ref": {"type": "string", "description": "Path to older/base revision file"},
                    "target_ref": {"type": "string", "description": "Path to newer/target revision file"},
                },
                "required": ["base_ref", "target_ref"],
            },
            "output_schema": {
                "type": "object",
                "properties": {"added": {"type": "array"}, "removed": {"type": "array"}},
            },
            "error_contract": {
                "retryable_codes": ["transient_backend", "timeout", "temporarily_unavailable"],
                "terminal_codes": ["file_not_found", "invalid_arguments"],
            },
        },
        {
            "name": "xlsx.analyze",
            "namespace": "office",
            "version": "1.0.0",
            "capability": "office.xlsx.analyze",
            "source": "agtools",
            "permission": "read",
            "side_effect": "read",
            "approval_required": False,
            "timeout_seconds": 30.0,
            "description": "Analyze a spreadsheet/table file and return summary statistics (count, sum, mean, min, max).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "file_ref": {"type": "string", "description": "Path to spreadsheet file (e.g. tables/budget.xlsx)"},
                    "operations": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Operations to run (default: ['summary'])",
                    },
                },
                "required": ["file_ref"],
            },
            "output_schema": {"type": "object"},
            "error_contract": {
                "retryable_codes": ["transient_backend", "timeout"],
                "terminal_codes": ["file_not_found", "invalid_arguments"],
            },
        },
        {
            "name": "pptx.generate",
            "namespace": "office",
            "version": "1.0.0",
            "capability": "office.pptx.generate",
            "source": "agtools",
            "permission": "write",
            "side_effect": "write",
            "approval_required": False,
            "timeout_seconds": 30.0,
            "description": "Generate a slide deck (.pptx) from a title and slide definitions.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Deck title"},
                    "slides": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "List of slide objects with title/bullets",
                    },
                    "template": {"type": "string", "description": "Optional template name"},
                },
                "required": ["title"],
            },
            "output_schema": {"type": "object"},
            "error_contract": {
                "retryable_codes": [],
                "terminal_codes": ["template_not_found", "invalid_arguments"],
            },
        },
    ]

#: The manifest route both services publish (``r3-office/v1``).
CAPABILITY_MANIFEST_PATH: str = "/api/v1/r3/office/capabilities"

#: Per-service identity vocabulary and credential header (WP-01).
#:
#: The two services are authenticated by different code and read a different header set:
#:
#: * AGCore (``app/core/auth.py:resolve_caller_scope``) authenticates a machine call with
#:   ``X-Service-Token`` (a credential-scope secret) and reads the delegation from
#:   ``X-HD2Lab-*``; it ignores ``Authorization``.
#: * AGTools (``app/core/auth.py:get_current_caller``) accepts ``Authorization`` or
#:   ``X-Service-Token`` and reads attribution from ``X-Owner-Id`` / ``X-Tenant-Id`` /
#:   ``X-Access-Scope`` - and silently falls back to ``default_user``/``default_tenant``
#:   when they are absent.  Its R3 office router (``app/api/v1/r3_office.py``,
#:   ``caller_context``) additionally honours ``X-HD2Lab-User``/``X-HD2Lab-Tenant``, so both
#:   spellings name the same verified caller and both are sent.
#:
#: Sending one service's header vocabulary to the other therefore loses the identity: an
#: AGTools call without ``X-Owner-Id`` runs as ``default_user`` in ``default_tenant`` even
#: though the verified scope said otherwise.  Every call now renders the profile of the
#: service that owns the capability, with that service's own credential.
SERVICE_IDENTITY_HEADERS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    SERVICE_AGCORE: {
        "tenant": ("X-HD2Lab-Tenant",),
        "owner": ("X-HD2Lab-User",),
        "service": ("X-HD2Lab-Service",),
        "workspace": ("X-HD2Lab-Workspace",),
        "conversation": ("X-HD2Lab-Conversation",),
        "access_scope": (),
        "credential": ("X-Service-Token",),
    },
    SERVICE_AGTOOLS: {
        "tenant": ("X-Tenant-Id", "X-HD2Lab-Tenant"),
        "owner": ("X-Owner-Id", "X-HD2Lab-User"),
        "service": (),
        "workspace": (),
        "conversation": (),
        "access_scope": ("X-Access-Scope",),
        "credential": ("X-Service-Token",),
    },
}

#: Body keys that would restate the authenticated scope.  A plan step, a tool argument or any
#: other model-produced parameter may not carry them: the server-side ``ExecutionScope`` is
#: the only source of attribution (WP-01).  ``workspace_id``/``document_id`` and friends are
#: capability parameters, not identity, and stay allowed.
SCOPE_OVERRIDE_KEYS: frozenset = frozenset({
    "tenant_id", "owner_id", "service_id", "role", "access_scope", "access_token",
    "token", "credentials", "credential", "authorization", "scope", "call_scope",
    "adapter_scope", "extra_headers", "headers", "x-hd2lab-tenant", "x-hd2lab-user",
    "x-hd2lab-service", "x-hd2lab-role", "x-service-token", "x-tenant-id", "x-owner-id",
})

#: Capabilities the AGTools runtime (AGPilot0006 `98113bc`, `app/r3_capabilities.py`
#: ``SHARED_CAPABILITY_INTERFACE``) actually provides.  Everything else is served by the
#: Mock adapter during pre-development only; a live runtime must report ``unavailable``
#: for it instead of answering with fabricated data (FIX-08).
#:
#: Kept as the **legacy single-root** default: an adapter constructed with ``base_url`` only
#: (no ``service_roots``) keeps exactly the FIX-08 answer, because one root cannot be both
#: services.  A dual-root adapter derives its set from :data:`SERVICE_PROVIDED_CAPABILITIES`.
AGTOOLS_PROVIDED_CAPABILITIES: frozenset = frozenset({"workspace.rag.search"})

_PRODUCTION_ENVS = frozenset({"production", "prod", "live"})
_SAFE_PATH = re.compile(r"^(?!/)(?!.*\.\.)[^\x00]{1,512}$")


class OfficeAdapterError(RuntimeError):
    """Contract or validation failure inside an office adapter."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(code if not detail else f"{code}: {detail}")


class OfficeAdapterUnavailable(OfficeAdapterError):
    """The runtime adapter cannot reach AGTools/R2.1."""


class OfficeHealth(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter: str
    status: str
    capabilities: Tuple[str, ...] = ()
    detail: Optional[str] = None


class OfficeResult(BaseModel):
    """Uniform envelope for every capability call."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    capability: str
    ok: bool = True
    data: Dict[str, Any] = Field(default_factory=dict)
    adapter: str = "mock"
    untrusted: bool = False


class OfficeAvailability(BaseModel):
    """Whether a capability can really run here (FIX-08).

    ``unavailable`` is an answer, not an error: the runtime reports it up instead of
    returning a Mock result on a production path.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    capability: str
    status: str = "available"
    adapter: str = "mock"
    detail: Optional[str] = None

    @property
    def available(self) -> bool:
        return self.status == "available"


@dataclass(frozen=True)
class AdapterCallScope:
    """Identity propagated to the R2.1 runtime on every capability call (FIX-08/FIX-02).

    The credential is carried as a token that is only rendered into an authentication header;
    it never appears in a trajectory, a log line or a repr.  ``workspace_id`` and
    ``conversation_id`` are the *verified* attribution of the run: a workspace capability
    may only be called for that workspace, never for an id chosen by the step body.

    WP-01: the verified identity headers this scope renders always win.  ``extra_headers`` is
    for non-identity transport extras only; an entry that would restate or override an
    identity/credential header is dropped, so a caller cannot re-label the run.
    """

    tenant_id: str
    owner_id: str
    service_id: Optional[str] = None
    workspace_id: Optional[str] = None
    conversation_id: Optional[str] = None
    access_token: Optional[str] = field(default=None, repr=False)
    extra_headers: Mapping[str, str] = field(default_factory=dict, repr=False)

    @property
    def authenticated(self) -> bool:
        return bool(str(self.tenant_id or "").strip() and str(self.owner_id or "").strip())

    @classmethod
    def from_context(cls, context: Any, *, access_token: Optional[str] = None) -> Optional["AdapterCallScope"]:
        if context is None:
            return None
        getter = getattr(context, "get", None)
        def _read(key: str) -> Any:
            if callable(getter):
                return context.get(key)
            return getattr(context, key, None)
        tenant_id = _read("tenant_id")
        owner_id = _read("owner_id")
        if not tenant_id or not owner_id:
            return None
        return cls(
            tenant_id=str(tenant_id),
            owner_id=str(owner_id),
            service_id=(str(_read("service_id")) if _read("service_id") else None),
            workspace_id=(str(_read("workspace_id")) if _read("workspace_id") else None),
            conversation_id=(str(_read("conversation_id")) if _read("conversation_id") else None),
            access_token=access_token,
        )

    def headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {
            "X-HD2Lab-Tenant": self.tenant_id,
            "X-HD2Lab-User": self.owner_id,
        }
        if self.service_id:
            headers["X-HD2Lab-Service"] = self.service_id
        if self.workspace_id:
            headers["X-HD2Lab-Workspace"] = self.workspace_id
        if self.conversation_id:
            headers["X-HD2Lab-Conversation"] = self.conversation_id
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        # WP-01: verified identity/credential headers are never restated by extras.  A
        # transport extra may add a correlation id, never a different owner or token.
        for key, value in (self.extra_headers or {}).items():
            if str(key).strip().lower() in _RESERVED_SCOPE_HEADERS:
                continue
            headers[str(key)] = str(value)
        return headers


#: Header names that carry identity or a credential; ``extra_headers`` may not set them.
_RESERVED_SCOPE_HEADERS = frozenset({
    "authorization", "x-service-token", "x-trusted-proxy-secret", "cookie",
    "x-hd2lab-tenant", "x-hd2lab-user", "x-hd2lab-service", "x-hd2lab-role",
    "x-hd2lab-workspace", "x-hd2lab-conversation", "x-tenant-id", "x-owner-id",
    "x-access-scope",
})


#: Set for the duration of one ``invoke`` so the concrete call carries the caller's scope
#: without changing every capability method signature.
current_adapter_scope: ContextVar[Optional[AdapterCallScope]] = ContextVar(
    "current_adapter_scope", default=None,
)

#: Nesting depth of an ``invoke`` that already authorized this call, so a capability
#: method reached through dispatch does not repeat the workspace verification.
current_adapter_authorization: ContextVar[int] = ContextVar(
    "current_adapter_authorization", default=0,
)


#: Capabilities that only mean something inside an authenticated workspace.
WORKSPACE_SCOPED_CAPABILITIES: Tuple[str, ...] = (
    "workspace.rag.search",
    "workspace.file.write",
)


class OfficeCapabilityAdapter(ABC):
    """The five-capability interface shared by Mock and Runtime adapters."""

    name: ClassVar[str] = "abstract"
    capabilities: ClassVar[Tuple[str, ...]] = OFFICE_CAPABILITIES
    is_mock: ClassVar[bool] = False
    #: A real adapter refuses a workspace capability without a verified workspace binding;
    #: only the in-memory development mock relaxes this (and it never runs in production).
    enforce_workspace_scope: ClassVar[bool] = True

    # -- individual capabilities -------------------------------------------------------
    @abstractmethod
    async def workspace_rag_search(
        self, *, workspace_id: str, query: str, limit: int = 5, filters: Optional[Dict[str, Any]] = None,
        document_id: Optional[str] = None,
    ) -> OfficeResult: ...

    @abstractmethod
    async def xlsx_analyze(
        self, *, file_ref: str, operations: Sequence[str] = ("summary",), sheet: Optional[str] = None
    ) -> OfficeResult: ...

    @abstractmethod
    async def docx_compare(self, *, base_ref: str, target_ref: str, granularity: str = "paragraph") -> OfficeResult: ...

    @abstractmethod
    async def pptx_generate(
        self, *, title: str, slides: Sequence[Mapping[str, Any]], template_ref: Optional[str] = None
    ) -> OfficeResult: ...

    @abstractmethod
    async def workspace_file_write(
        self, *, workspace_id: str, path: str, content: str, overwrite: bool = False
    ) -> OfficeResult: ...

    # -- workspace authorization (FIX-02) ----------------------------------------------
    def _workspace_flag(self, scope: Optional[AdapterCallScope]) -> bool:
        """Feature flag for the calling service (default: the AGCore workspace flag)."""
        enabled = getattr(self, "_workspace_enabled", None)
        if enabled is not None:
            return bool(enabled(getattr(scope, "service_id", None) if scope else None))
        from app.config import is_workspace_enabled_for_service

        return bool(is_workspace_enabled_for_service(getattr(scope, "service_id", None) if scope else None))

    def _verify_workspace(self, workspace_id: str, scope: AdapterCallScope) -> None:
        """Prove the workspace is open for this owner; fail closed when it cannot be proven."""
        verifier = getattr(self, "_workspace_verifier", None)
        if verifier is None:
            if self.is_mock:
                return
            raise OfficeAdapterError(
                "workspace_verification_unavailable",
                f"{workspace_id}: no workspace verifier is configured for the runtime adapter",
            )
        try:
            verifier(workspace_id, scope)
        except OfficeAdapterError:
            raise
        except Exception as exc:  # noqa: BLE001 - an unreadable registry is a refusal
            raise OfficeAdapterError(
                "workspace_binding_unverified", f"{workspace_id}: {type(exc).__name__}",
            ) from exc

    def authorize_call(
        self,
        capability: str,
        payload: Mapping[str, Any],
        call_scope: Optional[AdapterCallScope],
    ) -> None:
        """Read/write workspace calls need an authenticated, matching, open workspace.

        FIX-02 closed the read-only hole: ``workspace.rag.search`` is checked exactly like
        ``workspace.file.write`` - identity, attribution, feature flag and liveness.
        """
        if capability not in WORKSPACE_SCOPED_CAPABILITIES:
            return
        workspace_id = str((payload or {}).get("workspace_id") or "").strip()
        if not self.enforce_workspace_scope:
            # Development mock only: no Workspace engine exists.  Attribution is still
            # cross-checked when the run carries one.
            if call_scope is not None and call_scope.workspace_id and workspace_id \
                    and str(call_scope.workspace_id) != workspace_id:
                raise OfficeAdapterError(
                    "workspace_scope_mismatch",
                    f"{capability}: scope={call_scope.workspace_id} requested={workspace_id}",
                )
            return
        if not workspace_id:
            raise OfficeAdapterError("workspace_required", capability)
        if call_scope is None or not call_scope.authenticated:
            raise OfficeAdapterError("adapter_scope_required", f"{capability}: no authenticated caller scope")
        if call_scope.workspace_id and str(call_scope.workspace_id) != workspace_id:
            raise OfficeAdapterError(
                "workspace_scope_mismatch", f"{capability}: scope={call_scope.workspace_id} requested={workspace_id}",
            )
        if not self._workspace_flag(call_scope):
            raise OfficeAdapterError(
                "workspace_tool_disabled", f"{capability}: service={call_scope.service_id or '-'}",
            )
        self._verify_workspace(workspace_id, call_scope)

    # -- generic dispatch --------------------------------------------------------------
    @staticmethod
    def _guard_payload(capability: str, payload: Mapping[str, Any]) -> None:
        """Refuse a payload that tries to restate the authenticated scope (WP-01).

        The server-side ``ExecutionScope`` is the only identity a capability call may carry.
        A plan step body or model-produced argument that names a tenant, owner, service,
        role, token or header is rejected instead of being forwarded, so neither the request
        body nor a model's generated arguments can change who the call runs as.
        """
        offenders = sorted(
            str(key) for key in (payload or {})
            if str(key).strip().lower().replace("-", "_") in SCOPE_OVERRIDE_KEYS
            or str(key).strip().lower() in SCOPE_OVERRIDE_KEYS
        )
        if offenders:
            raise OfficeAdapterError(
                "scope_override_rejected", f"{capability}: {', '.join(offenders)}",
            )

    async def invoke(
        self,
        capability: str,
        params: Mapping[str, Any],
        *,
        call_scope: Optional[AdapterCallScope] = None,
    ) -> OfficeResult:
        """Call a capability by id — the form the workflow planner uses.

        ``call_scope`` is the authenticated identity passed to the R2.1 runtime; an
        adapter that cannot run the capability reports it as unavailable instead of
        answering with a stand-in result.
        """
        if capability not in self.capabilities:
            raise OfficeAdapterError("unknown_capability", capability)
        self._guard_payload(capability, params or {})
        self.authorize_call(capability, params or {}, call_scope)
        availability = self.availability(capability)
        if not availability.available:
            raise OfficeAdapterUnavailable(
                "capability_unavailable", f"{capability}: {availability.detail or availability.status}",
            )
        payload = dict(params or {})
        token = current_adapter_scope.set(call_scope)
        depth_token = current_adapter_authorization.set(current_adapter_authorization.get() + 1)
        try:
            if capability == "workspace.rag.search":
                return await self.workspace_rag_search(
                    workspace_id=payload.pop("workspace_id"),
                    query=payload.pop("query"),
                    **payload,
                )
            if capability == "office.xlsx.analyze":
                return await self.xlsx_analyze(**payload)
            if capability == "office.docx.compare":
                return await self.docx_compare(**payload)
            if capability == "office.pptx.generate":
                return await self.pptx_generate(**payload)
            if capability == "workspace.file.write":
                return await self.workspace_file_write(**payload)
        except KeyError as exc:
            raise OfficeAdapterError("missing_parameter", str(exc)) from exc
        except TypeError as exc:
            raise OfficeAdapterError("invalid_parameters", str(exc)) from exc
        finally:
            current_adapter_authorization.reset(depth_token)
            current_adapter_scope.reset(token)
        raise OfficeAdapterError("unknown_capability", capability)

    # -- availability ------------------------------------------------------------------
    def availability(self, capability: Optional[str] = None) -> OfficeAvailability:
        """Default: the adapter can serve every capability it declares."""
        target = capability or "*"
        return OfficeAvailability(capability=target, status="available", adapter=self.name)

    def availability_report(self) -> Dict[str, Dict[str, Any]]:
        return {
            capability: self.availability(capability).model_dump()
            for capability in self.capabilities
        }

    async def health(self) -> OfficeHealth:
        return OfficeHealth(adapter=self.name, status="ok", capabilities=self.capabilities)


class MockOfficeAdapter(OfficeCapabilityAdapter):
    """Deterministic in-memory adapter for R3 pre-development and Scenario A.

    Every result is a pure function of the inputs (plus, for file writes, the current
    in-memory workspace), so assertions never depend on timing or hashing randomness.  It
    is a development stand-in only: production refuses it
    (:func:`assert_adapter_allowed`) and the real adapter keeps the strict workspace
    contract.
    """

    name: ClassVar[str] = "mock"
    is_mock: ClassVar[bool] = True
    enforce_workspace_scope: ClassVar[bool] = False

    def __init__(self, *, documents: Optional[Mapping[str, str]] = None, environment: Optional[str] = None) -> None:
        self.files: Dict[str, str] = dict(documents or {})
        self.calls: List[Dict[str, Any]] = []
        self.side_effects: List[str] = []
        self.environment = (environment or "").strip().lower()

    def availability(self, capability: Optional[str] = None) -> OfficeAvailability:
        """The Mock adapter is a pre-development stand-in: never available in production."""
        target = capability or "*"
        if self.environment in _PRODUCTION_ENVS:
            return OfficeAvailability(
                capability=target, status="unavailable", adapter=self.name,
                detail="mock_adapter_forbidden_in_production",
            )
        return OfficeAvailability(capability=target, status="available", adapter=self.name)

    # -- helpers -----------------------------------------------------------------------
    def _record(self, capability: str, params: Mapping[str, Any]) -> None:
        self.calls.append({"capability": capability, "params": dict(params)})

    def _result(self, capability: str, data: Dict[str, Any]) -> OfficeResult:
        return OfficeResult(capability=capability, ok=True, data=data, adapter=self.name)

    @staticmethod
    def _tokens(text: str) -> List[str]:
        return [token for token in re.split(r"[^0-9a-zA-Z가-힣]+", (text or "").lower()) if token]

    # -- capabilities ------------------------------------------------------------------
    async def workspace_rag_search(
        self, *, workspace_id: str, query: str, limit: int = 5, filters: Optional[Dict[str, Any]] = None,
        document_id: Optional[str] = None,
    ) -> OfficeResult:
        self._record("workspace.rag.search", {
            "workspace_id": workspace_id, "query": query, "limit": limit, "document_id": document_id,
        })
        if not workspace_id:
            raise OfficeAdapterError("workspace_required")
        terms = self._tokens(query)
        hits: List[Dict[str, Any]] = []
        for path, content in sorted(self.files.items()):
            if filters and filters.get("path_prefix") and not path.startswith(str(filters["path_prefix"])):
                continue
            haystack = content.lower()
            matched = [term for term in terms if term in haystack]
            if not matched:
                continue
            overlap = len(set(matched)) / max(1, len(set(terms)))
            first = next((line for line in content.splitlines() if any(term in line.lower() for term in terms)), "")
            hits.append({
                "path": path,
                "chunk_id": f"{path}#0",
                "score": round(0.4 + 0.6 * overlap, 4),
                "snippet": first.strip()[:280],
                "matched_terms": sorted(set(matched)),
            })
        hits.sort(key=lambda hit: (-hit["score"], hit["path"]))
        capped = hits[: max(1, int(limit))]
        return self._result("workspace.rag.search", {
            "workspace_id": workspace_id,
            "query": query,
            "hits": capped,
            "hit_count": len(capped),
            "total_candidates": len(hits),
            "truncated": len(hits) > len(capped),
        })

    async def xlsx_analyze(
        self, *, file_ref: str, operations: Sequence[str] = ("summary",), sheet: Optional[str] = None
    ) -> OfficeResult:
        self._record("office.xlsx.analyze", {"file_ref": file_ref, "operations": list(operations), "sheet": sheet})
        rows = self._json_rows(file_ref)
        columns: List[str] = []
        for row in rows:
            for key in row:
                if key not in columns:
                    columns.append(key)
        stats: Dict[str, Dict[str, float]] = {}
        for column in columns:
            values = [row[column] for row in rows if isinstance(row.get(column), (int, float)) and not isinstance(row.get(column), bool)]
            if values:
                stats[column] = {
                    "count": len(values),
                    "sum": round(float(sum(values)), 6),
                    "avg": round(float(sum(values)) / len(values), 6),
                    "min": min(values),
                    "max": max(values),
                }
        return self._result("office.xlsx.analyze", {
            "file_ref": file_ref,
            "sheet": sheet or "Sheet1",
            "row_count": len(rows),
            "columns": columns,
            "operations": list(operations),
            "stats": stats,
            "empty": not rows,
        })

    def _json_rows(self, file_ref: str) -> List[Dict[str, Any]]:
        raw = self.files.get(file_ref)
        if raw is None:
            raise OfficeAdapterError("file_not_found", file_ref)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise OfficeAdapterError("invalid_table_payload", file_ref) from exc
        if isinstance(parsed, dict):
            parsed = parsed.get("rows", [])
        if not isinstance(parsed, list) or not all(isinstance(row, dict) for row in parsed):
            raise OfficeAdapterError("invalid_table_payload", file_ref)
        return parsed

    async def docx_compare(self, *, base_ref: str, target_ref: str, granularity: str = "paragraph") -> OfficeResult:
        self._record("office.docx.compare", {"base_ref": base_ref, "target_ref": target_ref, "granularity": granularity})
        base = self._lines(base_ref)
        target = self._lines(target_ref)
        base_set, target_set = set(base), set(target)
        added = [line for line in target if line not in base_set]
        removed = [line for line in base if line not in target_set]
        return self._result("office.docx.compare", {
            "base_ref": base_ref,
            "target_ref": target_ref,
            "granularity": granularity,
            "added": added,
            "removed": removed,
            "added_count": len(added),
            "removed_count": len(removed),
            "changed": bool(added or removed),
            "similarity": round(len(base_set & target_set) / max(1, len(base_set | target_set)), 4),
        })

    def _lines(self, file_ref: str) -> List[str]:
        if file_ref not in self.files:
            raise OfficeAdapterError("file_not_found", file_ref)
        return [line.strip() for line in self.files[file_ref].splitlines() if line.strip()]

    async def pptx_generate(
        self, *, title: str, slides: Sequence[Mapping[str, Any]], template_ref: Optional[str] = None
    ) -> OfficeResult:
        self._record("office.pptx.generate", {"title": title, "slide_count": len(slides), "template_ref": template_ref})
        if not title:
            raise OfficeAdapterError("title_required")
        canonical = json.dumps(
            {"title": title, "slides": [dict(slide) for slide in slides], "template_ref": template_ref},
            sort_keys=True,
            ensure_ascii=False,
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        return self._result("office.pptx.generate", {
            "artifact_id": f"pptx_{digest}",
            "title": title,
            "slide_count": len(slides),
            "template_ref": template_ref,
            "checksum": f"sha256:{digest}",
            "estimated_bytes": 1024 + 512 * len(slides),
        })

    async def workspace_file_write(
        self, *, workspace_id: str, path: str, content: str, overwrite: bool = False
    ) -> OfficeResult:
        self._record("workspace.file.write", {"workspace_id": workspace_id, "path": path, "overwrite": overwrite})
        if not workspace_id:
            raise OfficeAdapterError("workspace_required")
        if not _SAFE_PATH.match(path or ""):
            raise OfficeAdapterError("path_escape", path)
        if path in self.files and not overwrite:
            raise OfficeAdapterError("file_exists", path)
        existed = path in self.files
        payload = content.encode("utf-8")
        self.files[path] = content
        self.side_effects.append(f"write:{workspace_id}:{path}")
        return self._result("workspace.file.write", {
            "workspace_id": workspace_id,
            "path": path,
            "bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
            "created": not existed,
            "overwritten": existed,
        })


HttpTransport = Callable[[str, str, Dict[str, str], Dict[str, Any], float], Awaitable[Tuple[int, Any]]]


class RuntimeOfficeAdapter(OfficeCapabilityAdapter):
    """HTTP adapter for the real AGCore/AGTools runtime — one root per owning service.

    WO-INT-01: the five capabilities have two owners, and the two are separate services with
    separate state.  ``service_roots`` names the root of each and every call is routed to the
    service that owns the capability (``CAPABILITY_SERVICE``):

    * ``workspace.rag.search``  → AGCore ``POST /api/v1/knowledge/search`` (``dk/v1``)
    * ``workspace.file.write``  → AGCore ``POST /api/v1/workspace/files`` (``r3-office/v1``)
    * ``office.xlsx.analyze``   → AGTools ``POST /api/v1/xlsx/analyze``
    * ``office.docx.compare``   → AGTools ``POST /api/v1/docx/compare``
    * ``office.pptx.generate``  → AGTools ``POST /api/v1/pptx/generate``

    The caller's verified scope travels on every request (``X-HD2Lab-User``,
    ``X-HD2Lab-Tenant`` and friends), never derived from the step body.  A capability whose
    owning root is not configured is reported ``unavailable`` (``service_root_not_configured``)
    instead of being sent to the other service; :meth:`discover_capabilities` can additionally
    confirm the set against each service's ``GET /api/v1/r3/office/capabilities`` manifest
    (fail-closed: only a capability the owning service declares as provided is adopted).

    A single ``base_url`` (no ``service_roots``) keeps the pre-integration behaviour for
    existing deployments and tests: it is one legacy root, and ``provided_capabilities``
    defaults to :data:`AGTOOLS_PROVIDED_CAPABILITIES`.  The transport is injectable so
    contract tests can run without a server.
    """

    name: ClassVar[str] = "runtime"
    is_mock: ClassVar[bool] = False

    ENDPOINTS: ClassVar[Dict[str, str]] = {
        # R2.1 (`feat/r21-document-knowledge-engine`) is the knowledge owner: the federated
        # search route is ``POST /api/v1/knowledge/search`` (``dk/v1``), not a workspace-wide
        # ``/api/v1/search``.  The AGTools document-scoped route remains available through
        # ``AGTOOLS_ENDPOINT_OVERRIDES`` for a pre-R2.1 deployment.
        "workspace.rag.search": "/api/v1/knowledge/search",
        "office.xlsx.analyze": "/api/v1/xlsx/analyze",
        "office.docx.compare": "/api/v1/docx/compare",
        "office.pptx.generate": "/api/v1/pptx/generate",
        "workspace.file.write": "/api/v1/workspace/files",
    }

    #: R2.1 knowledge contract version this adapter speaks (``docs/r21/DOCUMENT_KNOWLEDGE_CONTRACT.md``).
    KNOWLEDGE_CONTRACT: ClassVar[str] = "dk/v1"

    #: Access scope an AGTools call runs under.  AGCore derives the role from its credential
    #: scope; AGTools takes it from the request, so the integration states the narrowest one
    #: (read/write of the caller's own tenant) instead of leaving AGTools on its default.
    AGTOOLS_ACCESS_SCOPE: ClassVar[str] = "read_write"

    #: AGPilot0006 `98113bc` provides ``workspace.rag.search`` as **document-scoped**
    #: ``POST /api/v1/documents/{doc_id}/search`` (``r3-capability/v1`` manifest, tool
    #: ``document.search``).  A deployment that points the runtime adapter at AGTools must
    #: pass this map as ``endpoint_overrides`` (or wire a dedicated adapter) and send
    #: ``doc_id`` - AGTools has no workspace-wide search route.  The default map above is
    #: the pre-integration contract and is never silently used against AGTools.
    AGTOOLS_ENDPOINT_OVERRIDES: ClassVar[Dict[str, str]] = {
        "workspace.rag.search": "/api/v1/documents/{doc_id}/search",
    }

    def __init__(
        self,
        base_url: Optional[str] = None,
        *,
        service_roots: Optional[Mapping[str, str]] = None,
        service_tokens: Optional[Mapping[str, Any]] = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        transport: Optional[HttpTransport] = None,
        auth_header: Optional[Callable[[], Mapping[str, str]]] = None,
        token_provider: Optional[Callable[[], Optional[str]]] = None,
        provided_capabilities: Optional[Sequence[str]] = None,
        workspace_enabled: Optional[Callable[[Optional[str]], bool]] = None,
        workspace_verifier: Optional[Callable[[str, AdapterCallScope], None]] = None,
        endpoint_overrides: Optional[Mapping[str, str]] = None,
    ) -> None:
        roots: Dict[str, str] = {}
        for service, url in dict(service_roots or {}).items():
            name = str(service or "").strip().lower()
            cleaned = str(url or "").strip().rstrip("/")
            if not cleaned:
                continue
            if not cleaned.startswith(("http://", "https://")):
                raise OfficeAdapterError("invalid_base_url", f"{name}: {cleaned[:60]}")
            roots[name] = cleaned
        base = (base_url or "").strip().rstrip("/")
        if base and not base.startswith(("http://", "https://")):
            raise OfficeAdapterError("invalid_base_url")
        if not base and not roots:
            raise OfficeAdapterError("base_url_required")
        self.base_url = base
        #: Explicit per-service roots.  When present they are authoritative: a capability
        #: whose owner has no root here is unavailable, never re-routed to another service.
        self.service_roots: Dict[str, str] = roots
        #: True when only ``base_url`` was given (pre-integration single root).
        self.legacy_single_root: bool = bool(base) and not roots
        self.timeout_seconds = float(timeout_seconds)
        self.max_retries = max(0, int(max_retries))
        self._transport = transport or self._http_transport
        self._auth_header = auth_header
        self._token_provider = token_provider
        #: Per-service credentials (WO-INT-01/WP-01).  AGCore and AGTools are separate
        #: services with separate secrets; a token may be a string or a provider callable
        #: (so a rotated/expiring credential is re-read on every call).
        self._service_tokens: Dict[str, Callable[[], Optional[str]]] = {}
        for service, source in dict(service_tokens or {}).items():
            name = str(service or "").strip().lower()
            if not name:
                continue
            if callable(source):
                self._service_tokens[name] = source
            else:
                fixed = str(source or "")

                def _fixed(value: str = fixed) -> Optional[str]:
                    return value

                self._service_tokens[name] = _fixed
        self.calls: List[Dict[str, Any]] = []
        if provided_capabilities is not None:
            declared = frozenset(provided_capabilities)
        elif roots:
            declared = frozenset().union(*(
                SERVICE_PROVIDED_CAPABILITIES.get(service, frozenset()) for service in roots
            ))
            declared = frozenset(capability for capability in declared if capability in OFFICE_CAPABILITIES)
        else:
            declared = AGTOOLS_PROVIDED_CAPABILITIES
        self.provided_capabilities: frozenset = declared
        self._workspace_enabled = workspace_enabled
        self._workspace_verifier = workspace_verifier or self._verify_via_r2_workspace
        self.endpoint_overrides: Dict[str, str] = {
            str(key): str(value) for key, value in (endpoint_overrides or {}).items()
        }

    # -- routing -----------------------------------------------------------------------
    @staticmethod
    def service_for(capability: str) -> Optional[str]:
        """The service that owns a capability (``None`` for an unknown id)."""
        return CAPABILITY_SERVICE.get(str(capability or "").strip())

    def root_for(self, capability: str) -> Optional[str]:
        """The HTTP root a capability is sent to, or ``None`` when it is not configured.

        With explicit ``service_roots`` there is no cross-service fallback: sending an AGTools
        Office call to the AGCore root (or the reverse) is the integration defect this split
        closes, so a missing owner root is answered as *not configured*.
        """
        if self.service_roots:
            service = self.service_for(capability)
            return self.service_roots.get(service) if service else None
        return self.base_url or None

    def service_root_report(self) -> Dict[str, Any]:
        """Which root serves which capability (diagnostics; no credential is rendered)."""
        return {
            "contract": "r3-office/v1",
            "mode": "service_roots" if self.service_roots else "legacy_single_root",
            "services": {
                service: {
                    "root": url,
                    "capabilities": sorted(
                        capability for capability, owner in CAPABILITY_SERVICE.items() if owner == service
                    ),
                }
                for service, url in sorted(self.service_roots.items())
            },
            "capabilities": {
                capability: {
                    "service": self.service_for(capability),
                    "root": self.root_for(capability),
                    "endpoint": self.endpoint_for(capability),
                }
                for capability in self.capabilities
            },
        }

    def endpoint_for(self, capability: str) -> Optional[str]:
        return self.endpoint_overrides.get(capability) or self.ENDPOINTS.get(capability)

    def _render_url(self, capability: str, payload: Mapping[str, Any]) -> Optional[str]:
        """Render an endpoint that carries path parameters (e.g. ``{doc_id}``)."""
        endpoint = self.endpoint_for(capability)
        if endpoint is None:
            return None
        root = self.root_for(capability)
        if root is None:
            raise OfficeAdapterError(
                "service_root_not_configured",
                f"{capability}: service={self.service_for(capability) or 'unknown'}",
            )
        values: Dict[str, str] = {}
        for token in {part.split("}")[0] for part in endpoint.split("{")[1:]}:
            token = token.strip()
            value = payload.get(token) or payload.get("document_id")
            if not value:
                raise OfficeAdapterError("missing_parameter", f"{capability}: {token}")
            values[token] = quote(str(value), safe="")
        return f"{root}{endpoint.format(**values)}"

    @staticmethod
    def _verify_via_r2_workspace(workspace_id: str, scope: AdapterCallScope) -> None:
        """Default verifier: open the workspace with the R2 workspace manager.

        When the Workspace engine is disabled there is no registry to prove ownership
        against, so the call is refused rather than forwarded on an opaque id.
        """
        from app.config import is_workspace_enabled

        if not is_workspace_enabled():
            raise OfficeAdapterError(
                "workspace_verification_unavailable", f"{workspace_id}: workspace engine disabled",
            )
        from app.core.auth import ExecutionScope
        from app.workspace.manager import WorkspaceFailure
        from app.workspace.runtime import get_runtime

        execution_scope = ExecutionScope(
            tenant_id=scope.tenant_id,
            owner_id=scope.owner_id,
            service_id=scope.service_id or "",
            role="user",
            authenticated=True,
            auth_source="workflow_runtime",
        )
        try:
            get_runtime().manager.ensure_open(workspace_id, execution_scope)
        except WorkspaceFailure as exc:
            code = getattr(getattr(exc, "error", None), "code", None)
            raise OfficeAdapterError(
                "workspace_binding_unverified", f"{workspace_id}: {getattr(code, 'value', code) or type(exc).__name__}",
            ) from exc

    # -- availability ------------------------------------------------------------------
    def availability(self, capability: Optional[str] = None) -> OfficeAvailability:
        """Report the capability matrix (FIX-08 + WO-INT-01).

        ``unavailable`` is an answer, not an error: a capability is available only when (a)
        the deployment declares it provided *and* (b) the root of the service that owns it is
        configured.  It is never silently answered by the Mock adapter on a runtime path, and
        it is never routed to the other service.
        """
        if capability is None:
            return OfficeAvailability(capability="*", status="available", adapter=self.name)
        service = self.service_for(capability)
        # A missing owner root is a configuration error and is named as such; otherwise a
        # capability the deployment does not declare is ``not provided`` by the runtime.
        if self.root_for(capability) is None:
            return OfficeAvailability(
                capability=capability, status="unavailable", adapter=self.name,
                detail=f"service_root_not_configured:{service or 'unknown'}",
            )
        if capability not in self.provided_capabilities:
            return OfficeAvailability(
                capability=capability, status="unavailable", adapter=self.name,
                detail="capability_not_provided_by_runtime",
            )
        return OfficeAvailability(capability=capability, status="available", adapter=self.name)

    def availability_report(self) -> Dict[str, Dict[str, Any]]:
        """Per-capability availability plus the owning service and its endpoint."""
        report: Dict[str, Dict[str, Any]] = {}
        for capability in self.capabilities:
            entry = self.availability(capability).model_dump()
            entry["service"] = self.service_for(capability)
            entry["endpoint"] = self.endpoint_for(capability)
            report[capability] = entry
        return report

    # -- manifest discovery (WO-INT-01 Mandatory #2) -------------------------------------
    def _manifest_roots(self) -> Dict[str, str]:
        """One manifest request per distinct root, labelled by the service that owns it."""
        if self.service_roots:
            return dict(self.service_roots)
        return {"runtime": self.base_url} if self.base_url else {}

    @staticmethod
    def _provided_from_manifest(body: Any) -> Optional[frozenset]:
        """The ``provided`` capability ids of an ``r3-office/v1`` manifest, or ``None``."""
        if not isinstance(body, Mapping):
            return None
        items = body.get("capabilities")
        if not isinstance(items, list):
            return None
        provided: set = set()
        for item in items:
            if not isinstance(item, Mapping):
                continue
            capability = str(item.get("capability") or "").strip()
            status = str(item.get("status") or "provided").strip().lower()
            if capability and status == "provided":
                provided.add(capability)
        return frozenset(provided)

    async def discover_capabilities(self, *, call_scope: Optional[AdapterCallScope] = None) -> Dict[str, Any]:
        """Ask every configured service what it really serves (``r3-office/v1`` manifest).

        Read-only and non-mutating: it reports what was answered and never widens what the
        adapter may run.  ``call_scope`` is the verified caller the manifest request is made
        for (both services authenticate the manifest); without it the request carries no
        identity and a service that requires one answers ``401``, which is reported as an
        error rather than treated as "no capabilities".  Use :meth:`refresh_capabilities`
        to adopt the confirmed set.
        """
        report: Dict[str, Any] = {
            "contract": "r3-office/v1",
            "manifest": CAPABILITY_MANIFEST_PATH,
            "service_roots": dict(self.service_roots),
            "mode": "service_roots" if self.service_roots else "legacy_single_root",
            "services": {},
            "provided": [],
            "elsewhere": [],
            "errors": {},
        }
        provided: set = set()
        elsewhere: set = set()
        token = current_adapter_scope.set(call_scope) if call_scope is not None else None
        try:
            for service, root in sorted(self._manifest_roots().items()):
                url = f"{root}{CAPABILITY_MANIFEST_PATH}"
                try:
                    status, body = await asyncio.wait_for(
                        self._transport("GET", url, self._headers(service=service), {}, self.timeout_seconds),
                        timeout=self.timeout_seconds + 1,
                    )
                except OfficeAdapterError as exc:
                    # No live credential for this service: fail closed and say why.
                    report["errors"][service] = exc.code
                    continue
                except Exception as exc:  # noqa: BLE001 - an unreachable manifest is not a capability
                    report["errors"][service] = type(exc).__name__
                    continue
                if status >= 400:
                    report["errors"][service] = f"http_{status}"
                    continue
                declared = self._provided_from_manifest(body)
                if declared is None:
                    report["errors"][service] = "invalid_manifest"
                    continue
                # Fail closed: a service may only claim the capability it actually owns.
                owned = SERVICE_PROVIDED_CAPABILITIES.get(service, declared) & declared
                foreign = sorted(declared - owned)
                report["services"][service] = {
                    "root": root,
                    "declared": sorted(declared),
                    "accepted": sorted(owned),
                    "ignored": foreign,
                }
                provided |= owned
                if isinstance(body, Mapping):
                    for item in body.get("elsewhere") or ():
                        if isinstance(item, Mapping) and item.get("capability"):
                            elsewhere.add(str(item["capability"]))
        finally:
            if token is not None:
                current_adapter_scope.reset(token)
        report["provided"] = sorted(provided)
        report["elsewhere"] = sorted(elsewhere)
        return report

    async def refresh_capabilities(self, *, call_scope: Optional[AdapterCallScope] = None) -> Dict[str, Any]:
        """Adopt only the capabilities every owning service confirmed as provided."""
        report = await self.discover_capabilities(call_scope=call_scope)
        self.provided_capabilities = frozenset(report["provided"])
        report["applied"] = sorted(self.provided_capabilities)
        return report

    def _credential_for(self, service: Optional[str]) -> Optional[str]:
        """The credential of the service that owns the call (WP-01, fail-closed).

        Once the deployment declares per-service credentials, every owning service must have
        a live one: a missing, expired or revoked credential (the provider answers ``None`` /
        empty, or raises) stops the call here.  The adapter never sends that call
        unauthenticated and never borrows the other service's credential.
        """
        provider = self._service_tokens.get(str(service or "").strip().lower())
        if provider is not None:
            try:
                token = provider()
            except OfficeAdapterError:
                raise
            except Exception as exc:  # noqa: BLE001 - an unreadable credential store is a refusal
                raise OfficeAdapterError(
                    "credential_unavailable", f"{service}: {type(exc).__name__}",
                ) from exc
            token = str(token or "").strip()
            if not token:
                raise OfficeAdapterError("credential_missing", f"{service}: no live credential")
            return token
        if self._service_tokens:
            # Credentials are configured for this deployment, so a service without one is a
            # configuration defect, not a reason to call it anonymously - unless the
            # deployment authenticates that half on another path (a global auth_header, e.g.
            # the trusted-proxy secret, or a legacy token_provider).
            if self._auth_header is not None or self._token_provider is not None:
                return None
            raise OfficeAdapterError("credential_missing", f"{service}: no credential configured")
        return None

    def _identity_headers(self, scope: AdapterCallScope, service: Optional[str]) -> Dict[str, str]:
        """Render the verified scope in the vocabulary of the service being called."""
        profile = SERVICE_IDENTITY_HEADERS.get(str(service or "").strip().lower())
        if profile is None:
            # A single legacy root keeps the pre-integration AGCore-shaped headers.
            return dict(scope.headers())
        headers: Dict[str, str] = {}
        for name in profile["tenant"]:
            headers[name] = scope.tenant_id
        for name in profile["owner"]:
            headers[name] = scope.owner_id
        if scope.service_id:
            for name in profile["service"]:
                headers[name] = scope.service_id
        if scope.workspace_id:
            for name in profile["workspace"]:
                headers[name] = scope.workspace_id
        if scope.conversation_id:
            for name in profile["conversation"]:
                headers[name] = scope.conversation_id
        for name in profile["access_scope"]:
            headers[name] = self.AGTOOLS_ACCESS_SCOPE
        return headers

    def _scope_headers(
        self, capability: Optional[str] = None, service: Optional[str] = None,
    ) -> Dict[str, str]:
        """Identity + the owning service's credential, in that service's own vocabulary."""
        own = service or (self.service_for(capability) if capability else None)
        scope = current_adapter_scope.get()
        headers: Dict[str, str] = {}
        if scope is not None:
            headers.update(self._identity_headers(scope, own))
            if scope.access_token:
                headers["Authorization"] = f"Bearer {scope.access_token}"
            for key, value in (scope.extra_headers or {}).items():
                if str(key).strip().lower() in _RESERVED_SCOPE_HEADERS:
                    continue
                headers[str(key)] = str(value)
        credential = self._credential_for(own)
        if credential is not None:
            profile = SERVICE_IDENTITY_HEADERS.get(str(own or "").strip().lower())
            if profile is not None:
                for name in profile["credential"]:
                    headers[name] = credential
            else:
                headers.setdefault("Authorization", f"Bearer {credential}")
        elif self._token_provider is not None and "Authorization" not in headers:
            token = self._token_provider()
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return headers

    # -- transport ---------------------------------------------------------------------
    @staticmethod
    async def _http_transport(
        method: str, url: str, headers: Dict[str, str], payload: Dict[str, Any], timeout: float
    ) -> Tuple[int, Any]:
        import httpx

        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(method, url, headers=headers, json=payload)
            try:
                body = response.json()
            except Exception:  # noqa: BLE001 - non-JSON error page
                body = {"raw_status": response.status_code}
            return response.status_code, body

    def _headers(self, capability: Optional[str] = None, service: Optional[str] = None) -> Dict[str, str]:
        headers = {"content-type": "application/json", "accept": "application/json"}
        if self._auth_header is not None:
            headers.update({
                str(k): str(v) for k, v in (self._auth_header() or {}).items()
                if str(k).strip().lower() not in _RESERVED_SCOPE_HEADERS
            })
        # FIX-08: the caller's verified scope travels with the request.  It is never
        # derived from the step parameters, so a plan cannot widen its own authority.
        headers.update(self._scope_headers(capability, service))
        return headers

    def _is_knowledge_route(self, capability: str) -> bool:
        """True when this capability speaks the R2.1 ``dk/v1`` body (no R3 envelope)."""
        endpoint = self.endpoint_for(capability) or ""
        return endpoint.startswith("/api/v1/knowledge")

    def _knowledge_search_body(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """Map the R3 ``workspace.rag.search`` call onto ``FederatedSearchRequest``.

        R3 carries ``workspace_id``/``query``/``limit``/``filters`` and (for a document-scoped
        call) ``doc_id``.  R2.1 expects ``query``/``mode``/``top_k``/``filters`` plus the
        federated scope (``workspace_id``, ``conversation_id``, ``sources``,
        ``document_ids``).  Nothing is invented: a missing workspace stays missing and R2.1
        refuses it with its own ``workspace_required`` code.
        """
        filters = payload.get("filters") or {}
        if not isinstance(filters, Mapping):
            filters = {}
        body: Dict[str, Any] = {
            "query": str(payload.get("query") or ""),
            "mode": str(payload.get("mode") or "hybrid"),
            "top_k": int(payload.get("limit") or payload.get("top_k") or 8),
            "filters": dict(filters),
            "workspace_id": payload.get("workspace_id"),
            "sources": list(payload.get("sources") or ("workspace", "session_attachment")),
        }
        scope = current_adapter_scope.get()
        conversation_id = payload.get("conversation_id")
        if conversation_id is None and scope is not None:
            conversation_id = getattr(scope, "conversation_id", None)
        if conversation_id:
            body["conversation_id"] = conversation_id
        document = payload.get("doc_id") or payload.get("document_id")
        if document:
            body["document_ids"] = [str(document)]
        if payload.get("file_ids"):
            body["file_ids"] = [str(item) for item in payload["file_ids"]]
        return body

    def _unwrap_knowledge_search(self, capability: str, response: Mapping[str, Any]) -> OfficeResult:
        """Turn an R2.1 ``SearchResponse`` into the hit envelope the workflow already reads."""
        error = response.get("error")
        if isinstance(error, Mapping):
            raise OfficeAdapterError(str(error.get("code") or "knowledge_error"), str(error.get("message") or "")[:200])
        results = response.get("results") or []
        hits: List[Dict[str, Any]] = []
        for item in results:
            if not isinstance(item, Mapping):
                continue
            document = item.get("document") if isinstance(item.get("document"), Mapping) else {}
            citation = item.get("citation") if isinstance(item.get("citation"), Mapping) else {}
            locator = item.get("locator") if isinstance(item.get("locator"), Mapping) else {}
            hits.append({
                "path": document.get("metadata", {}).get("path") if isinstance(document.get("metadata"), Mapping) else None,
                "name": document.get("name"),
                "document_id": document.get("document_id"),
                "namespace": document.get("namespace"),
                "revision": document.get("revision"),
                "hit_id": item.get("hit_id"),
                "chunk_id": item.get("chunk_id"),
                "score": item.get("score"),
                "snippet": item.get("excerpt"),
                "citation_ref": citation.get("citation_id"),
                "citation_id": citation.get("citation_id"),
                "locator": dict(locator),
                "matched_by": list(item.get("matched_by") or ()),
            })
        total = int(response.get("total_matches") or len(hits))
        return OfficeResult(
            capability=capability,
            ok=True,
            adapter=self.name,
            untrusted=True,
            data={
                "hits": hits,
                "hit_count": len(hits),
                "total_candidates": total,
                "truncated": total > len(hits),
                "contract_version": response.get("contract_version") or self.KNOWLEDGE_CONTRACT,
                "mode_requested": response.get("mode_requested"),
                "mode_effective": response.get("mode_effective"),
                "degraded": bool(response.get("degraded")),
                "degradation_reason": response.get("degradation_reason"),
                "warnings": list(response.get("warnings") or ()),
            },
        )

    async def _call(self, capability: str, payload: Mapping[str, Any]) -> OfficeResult:
        url = self._render_url(capability, payload)
        if url is None:
            raise OfficeAdapterError("unknown_capability", capability)
        self._guard_payload(capability, payload)
        # Direct capability methods are the same outbound contract as ``invoke``: a
        # workspace call that did not pass through the dispatch boundary still has to
        # prove its scope (FIX-02).
        if current_adapter_authorization.get() == 0:
            self.authorize_call(capability, payload, current_adapter_scope.get())
        native = self._is_knowledge_route(capability)
        body = self._knowledge_search_body(payload) if native else {"capability": capability, "params": dict(payload)}
        self.calls.append({"capability": capability, "url": url, "contract": self.KNOWLEDGE_CONTRACT if native else "r3-capability/v1"})
        last_error_code = "unavailable"
        last_error_detail = ""
        attempts = self.max_retries + 1
        for attempt in range(attempts):
            try:
                status, response = await asyncio.wait_for(
                    self._transport("POST", url, self._headers(capability), body, self.timeout_seconds),
                    timeout=self.timeout_seconds + 1,
                )
            except asyncio.TimeoutError:
                last_error_code, last_error_detail = "timeout", capability
            except OfficeAdapterError:
                # A credential that cannot be rendered (missing/expired/unavailable) is a
                # fail-closed refusal, not a transport failure: keep its own code.
                raise
            except Exception as exc:  # noqa: BLE001 - transport failures degrade, never crash the workflow
                last_error_code = "transport_error"
                last_error_detail = f"{capability} ({type(exc).__name__})"
            else:
                if status in (401, 403):
                    # Fail closed: a missing/expired/revoked credential or a revoked access
                    # policy is not retried and is never answered by another service.
                    raise OfficeAdapterError(
                        "credential_rejected", f"{capability} status={status}",
                    )
                if status >= 500:
                    last_error_code, last_error_detail = "upstream_unavailable", f"{capability} status={status}"
                elif status >= 400:
                    raise OfficeAdapterError("upstream_rejected", f"{capability} status={status}")
                else:
                    if native:
                        return self._unwrap_knowledge_search(capability, response if isinstance(response, Mapping) else {})
                    return self._unwrap(capability, response)
            if attempt + 1 < attempts and self._retry_delay > 0:
                await asyncio.sleep(self._retry_delay)
        raise OfficeAdapterUnavailable(last_error_code, last_error_detail)

    _retry_delay: float = 0.0

    def _unwrap(self, capability: str, response: Any) -> OfficeResult:
        if not isinstance(response, Mapping):
            raise OfficeAdapterError("invalid_response", "not_an_object")
        if response.get("ok") is False:
            raise OfficeAdapterError("upstream_error", str(response.get("error") or "unknown"))
        echoed = response.get("capability")
        if echoed is not None and echoed != capability:
            raise OfficeAdapterError("capability_mismatch", f"expected={capability} got={echoed}")
        data = response.get("data", response)
        if not isinstance(data, Mapping):
            raise OfficeAdapterError("invalid_response", "data_not_an_object")
        return OfficeResult(capability=capability, ok=True, data=dict(data), adapter=self.name, untrusted=True)

    # -- capabilities ------------------------------------------------------------------
    async def workspace_rag_search(
        self, *, workspace_id: str, query: str, limit: int = 5, filters: Optional[Dict[str, Any]] = None,
        document_id: Optional[str] = None, doc_id: Optional[str] = None,
    ) -> OfficeResult:
        payload = {"workspace_id": workspace_id, "query": query, "limit": limit, "filters": filters or {}}
        target_doc = document_id or doc_id
        if target_doc:
            payload["doc_id"] = target_doc
        return await self._call("workspace.rag.search", payload)

    async def xlsx_analyze(
        self, *, file_ref: str, operations: Sequence[str] = ("summary",), sheet: Optional[str] = None
    ) -> OfficeResult:
        return await self._call("office.xlsx.analyze", {
            "file_ref": file_ref, "operations": list(operations), "sheet": sheet,
        })

    async def docx_compare(self, *, base_ref: str, target_ref: str, granularity: str = "paragraph") -> OfficeResult:
        return await self._call("office.docx.compare", {
            "base_ref": base_ref, "target_ref": target_ref, "granularity": granularity,
        })

    async def pptx_generate(
        self, *, title: str, slides: Sequence[Mapping[str, Any]], template_ref: Optional[str] = None
    ) -> OfficeResult:
        return await self._call("office.pptx.generate", {
            "title": title, "slides": [dict(slide) for slide in slides], "template_ref": template_ref,
        })

    async def workspace_file_write(
        self, *, workspace_id: str, path: str, content: str, overwrite: bool = False
    ) -> OfficeResult:
        if not _SAFE_PATH.match(path or ""):
            raise OfficeAdapterError("path_escape", path)
        return await self._call("workspace.file.write", {
            "workspace_id": workspace_id, "path": path, "content": content, "overwrite": overwrite,
        })

    async def health(self) -> OfficeHealth:
        """Health of every configured service root (a single root keeps the old answer)."""
        roots = self._manifest_roots()
        states: Dict[str, int] = {}
        failed: Dict[str, str] = {}
        for service, root in sorted(roots.items()):
            try:
                status, _ = await asyncio.wait_for(
                    self._transport("GET", f"{root}/health", self._headers(service=service), {}, self.timeout_seconds),
                    timeout=self.timeout_seconds + 1,
                )
            except OfficeAdapterError as exc:  # a missing credential is reported, not hidden
                failed[service] = exc.code
                continue
            except Exception as exc:  # noqa: BLE001
                failed[service] = type(exc).__name__
                continue
            if status >= 400:
                failed[service] = f"http_{status}"
            states[service] = status
        if not states or failed:
            detail = ",".join(f"{service}:{reason}" for service, reason in sorted(failed.items())
                              ) or "no_service_root"
            return OfficeHealth(adapter=self.name, status="degraded",
                                capabilities=self.capabilities, detail=detail[:200])
        detail = ",".join(f"{service}:http_{status}" for service, status in sorted(states.items()))
        return OfficeHealth(adapter=self.name, status="ok", capabilities=self.capabilities,
                            detail=detail[:200])


def assert_adapter_allowed(adapter: OfficeCapabilityAdapter, *, environment: Optional[str]) -> None:
    """Production refuses the Mock adapter: real runtime only."""
    env = (environment or "").strip().lower()
    if adapter.is_mock and env in _PRODUCTION_ENVS:
        raise OfficeAdapterError("mock_adapter_forbidden_in_production")


def get_office_adapter(
    kind: str = "mock",
    *,
    environment: Optional[str] = None,
    documents: Optional[Mapping[str, str]] = None,
    base_url: Optional[str] = None,
    service_roots: Optional[Mapping[str, str]] = None,
    service_tokens: Optional[Mapping[str, Any]] = None,
    transport: Optional[HttpTransport] = None,
    token_provider: Optional[Callable[[], Optional[str]]] = None,
    provided_capabilities: Optional[Sequence[str]] = None,
) -> OfficeCapabilityAdapter:
    """Factory used by the runtime wiring; mock is rejected in production.

    ``service_roots`` (WO-INT-01) is the dual-root form: ``{"agcore": ..., "agtools": ...}``.
    ``service_tokens`` (WP-01) is the matching per-service credential map: each root is
    called with its own secret, never with the other service's.
    ``base_url`` remains the single-root form for a pre-integration deployment.
    """
    normalized = (kind or "mock").strip().lower()
    if normalized == "mock":
        adapter: OfficeCapabilityAdapter = MockOfficeAdapter(
            documents=documents, environment=environment,
        )
    elif normalized == "runtime":
        if not base_url and not service_roots:
            raise OfficeAdapterError("base_url_required")
        adapter = RuntimeOfficeAdapter(
            base_url, transport=transport, token_provider=token_provider,
            provided_capabilities=provided_capabilities, service_roots=service_roots,
            service_tokens=service_tokens,
        )
    else:
        raise OfficeAdapterError("unknown_adapter", kind)
    assert_adapter_allowed(adapter, environment=environment)
    return adapter
