"""WP-06 MCP Client.

An MCP server is untrusted by default.  This module therefore does four things at once:

* **Lifecycle** — ``registered -> connected -> degraded -> closed`` with ``health_check``
  and bounded retries (:class:`MCPClientManager`).
* **Normalisation** — discovered tools are translated into
  :class:`~app.workflow.registry.UnifiedToolSpec` and registered under the
  ``mcp.<server_id>.<tool>`` namespace so the planner sees one catalogue.
* **Allowlist** — an empty ``allowed_tools`` list means *no tool is exposed*.  Anything
  not listed is reported as blocked instead of being registered.
* **Isolation** — credentials live only in :class:`CredentialStore` (referenced by
  ``credential_ref``, never serialised), and every response body is tagged as untrusted
  data by the prompt-injection guard before it can reach a prompt.

Transport clients are injected (``client_factory``).  The default factory returns a stub
that reports the MCP runtime as unavailable, so importing this module never opens a
socket.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
from enum import Enum
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.workflow.isolation import (
    MCPSecurityError,
    MCPServerAccess,
    assert_server_access,
    mask_endpoint,
    protected_overlap,
    validate_allowed_root,
    validate_command,
    validate_endpoint,
    validate_resource_root,
)
from app.workflow.mcp_schema import schema_error, schema_validator
from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec
from app.workflow.safety import ExecutionContext, PromptInjectionGuard
from app.workflow.transport import (
    MCPTransportError,
    MCPTransportTimeout,
    StdioMCPClient,
    StreamableHTTPMCPClient,
)

__all__ = [
    "MCPTransport",
    "MCPState",
    "MCPServerConfig",
    "MCPToolDefinition",
    "MCPResource",
    "MCPPrompt",
    "MCPDiscoveryReport",
    "MCPToolResult",
    "MCPHealth",
    "MCPError",
    "MCPConfigError",
    "MCPRegistrationError",
    "MCPUnavailable",
    "MCPToolDenied",
    "MCPApprovalRequired",
    "MCPClient",
    "MCPClientFactory",
    "CredentialStore",
    "MCPClientManager",
    "default_client_factory",
    "unavailable_client_factory",
    "TOOL_POLICY_VALUES",
]

MCPTransport = str
_SERVER_ID = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,47}$")
_TOOL_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,95}$")
_INLINE_SECRET = re.compile(r"(?:bearer\s+[A-Za-z0-9\-._~+/]{12,}|^sk-[A-Za-z0-9_\-]{8,}$|^ghp_[A-Za-z0-9]{16,}$)", re.I)

#: Per-tool policy a server owner may declare at registration.  This declaration, not the
#: server's own annotation, is what decides side effects and the approval gate (FIX-07).
TOOL_POLICY_VALUES: Tuple[str, ...] = (
    "read_only", "read", "write", "external", "destructive", "approval_required",
)


class MCPState(str, Enum):
    REGISTERED = "registered"
    CONNECTED = "connected"
    DEGRADED = "degraded"
    CLOSED = "closed"


class MCPError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(code if not detail else f"{code}: {detail}")


class MCPConfigError(MCPError, ValueError):
    pass


class MCPRegistrationError(MCPError):
    pass


class MCPUnavailable(MCPError):
    pass


class MCPToolDenied(MCPError, PermissionError):
    pass


class MCPApprovalRequired(MCPError, PermissionError):
    pass


class MCPServerConfig(BaseModel):
    """Declaration of one MCP server.  Holds a credential *reference*, never a secret."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    server_id: str
    transport: MCPTransport = "streamable_http"
    command_or_url: str
    allowed_tools: Tuple[str, ...] = ()
    timeout_seconds: float = 15.0
    max_retries: int = 2
    credential_ref: Optional[str] = None
    description: str = ""
    # -- FIX-07: ownership, per-tool server policy and egress policy
    tenant_id: Optional[str] = None
    owner_id: Optional[str] = None
    service_id: Optional[str] = None
    shared: bool = False
    tool_policies: Dict[str, str] = Field(default_factory=dict)
    policy_mode: str = "advisory"
    allowed_hosts: Tuple[str, ...] = ()
    command_allowlist: Tuple[str, ...] = ()
    allow_private_network: bool = False
    # -- FIX-04: stdio sandbox policy
    sandbox_required: bool = True
    allow_unsandboxed_stdio: bool = False
    sandbox_allow_network: bool = False
    workdir_root: Optional[str] = None
    script_roots: Tuple[str, ...] = ()
    trusted_bin_dirs: Tuple[str, ...] = ()
    #: FIX-02: extra host paths the sandboxed child may read (declared resource roots).
    resource_roots: Tuple[str, ...] = ()
    #: FIX-05: the declared working directory of the child (absolute, never protected).
    working_dir: Optional[str] = None

    @field_validator("server_id")
    @classmethod
    def _server_id(cls, value: str) -> str:
        cleaned = (value or "").strip().lower()
        if not _SERVER_ID.match(cleaned):
            raise ValueError("invalid_mcp_server_id")
        return cleaned

    @field_validator("transport")
    @classmethod
    def _transport(cls, value: str) -> str:
        normalized = (value or "").strip().lower()
        if normalized not in ("stdio", "streamable_http"):
            raise ValueError("invalid_mcp_transport")
        return normalized

    @field_validator("allowed_tools", "script_roots", "trusted_bin_dirs", "resource_roots", mode="before")
    @classmethod
    def _string_tuple(cls, value: Any) -> Tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            return (value,)
        return tuple(str(item) for item in value)

    @field_validator("credential_ref")
    @classmethod
    def _credential_ref(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if _INLINE_SECRET.search(cleaned):
            raise ValueError("inline_credential_rejected")
        return cleaned

    @field_validator("timeout_seconds")
    @classmethod
    def _timeout(cls, value: float) -> float:
        if not (0 < float(value) <= 300):
            raise ValueError("invalid_mcp_timeout")
        return float(value)

    @field_validator("max_retries")
    @classmethod
    def _retries(cls, value: int) -> int:
        if int(value) < 0 or int(value) > 10:
            raise ValueError("invalid_mcp_retries")
        return int(value)

    @model_validator(mode="after")
    def _target_matches_transport(self) -> "MCPServerConfig":
        target = (self.command_or_url or "").strip()
        if not target:
            raise ValueError("mcp_target_required")
        if self.transport == "streamable_http" and not target.startswith(("http://", "https://")):
            raise ValueError("mcp_http_url_required")
        if self.transport == "stdio" and target.startswith(("http://", "https://")):
            raise ValueError("mcp_stdio_command_required")
        if self.policy_mode not in ("advisory", "strict"):
            raise ValueError("invalid_mcp_policy_mode")
        unknown = [name for name in self.tool_policies if self.tool_policies[name] not in TOOL_POLICY_VALUES]
        if unknown:
            raise ValueError(f"invalid_mcp_tool_policy: {','.join(sorted(unknown))}")
        if self.workdir_root is not None and not os.path.isabs(self.workdir_root):
            raise ValueError("mcp_workdir_root_must_be_absolute")
        # FIX-05: a declared resource root (or a working-directory root) may not be, contain
        # or live inside a protected path.  Refused at registration so a bad declaration
        # never reaches the sandbox builder, where the same check runs a second time.
        try:
            for root in self.resource_roots:
                if str(root or "").strip():
                    validate_resource_root(root)
            # WO-INT-01 Mandatory #4: the other two directory allowlists of a stdio
            # declaration are checked exactly like a resource root.  ``script_roots``
            # authorise script arguments and ``trusted_bin_dirs`` choose the launcher; a root
            # that is, contains or lives inside a protected path would hand the child the
            # repository, ``data/*.db``, credentials or another workspace.
            for root in self.script_roots:
                if str(root or "").strip():
                    validate_allowed_root(root, role="script_roots")
            for directory in self.trusted_bin_dirs:
                if str(directory or "").strip():
                    validate_allowed_root(directory, role="trusted_bin_dirs")
            if self.workdir_root is not None:
                real_root = os.path.realpath(os.path.expanduser(self.workdir_root))
                overlap = protected_overlap(real_root)
                if overlap in ("protected", "descendant"):
                    raise MCPSecurityError(
                        "mcp_resource_path_forbidden", f"{real_root[:180]} ({overlap})",
                    )
            if self.working_dir is not None:
                if not os.path.isabs(os.path.expanduser(self.working_dir)):
                    raise MCPSecurityError("mcp_workdir_relative_forbidden", self.working_dir[:160])
                # The working directory is bound read-write, so a protected path (or one
                # that contains a protected path) is refused here, before the sandbox is
                # ever built.  The transport repeats the check on start.
                validate_resource_root(self.working_dir)
        except MCPSecurityError as exc:
            raise ValueError(exc.code) from exc
        if self.allow_unsandboxed_stdio and not self._unsandboxed_allowed_here():
            # FIX-02: production never accepts an unsandboxed stdio opt-in, so a declaration
            # that carries one is refused at registration time (explicit refusal, not silence).
            raise ValueError("mcp_unsandboxed_stdio_forbidden")
        try:
            if self.transport == "streamable_http":
                validate_endpoint(target, allowed_hosts=self.allowed_hosts,
                                  allow_private_network=self.allow_private_network)
            else:
                validate_command(
                    target, allowlist=self.command_allowlist,
                    trusted_dirs=self.trusted_bin_dirs or None,
                    script_roots=self.script_roots,
                )
        except MCPSecurityError as exc:
            raise ValueError(exc.code) from exc
        return self

    def _unsandboxed_allowed_here(self) -> bool:
        """FIX-02: is this deployment allowed to accept the unsandboxed test/local opt-in?"""
        from app.workflow.isolation import unsandboxed_stdio_forbidden_in_production

        return not unsandboxed_stdio_forbidden_in_production()

    @property
    def access(self) -> MCPServerAccess:
        return MCPServerAccess(
            tenant_id=self.tenant_id, owner_id=self.owner_id,
            service_id=self.service_id, shared=self.shared,
        )

    def public_view(self) -> Dict[str, Any]:
        """Registration view: endpoints and credentials are masked (FIX-07)."""
        return {
            "server_id": self.server_id,
            "transport": self.transport,
            "endpoint": mask_endpoint(self.command_or_url),
            "allowed_tools": list(self.allowed_tools),
            "credential_ref": self.credential_ref,
            "description": self.description,
            "policy_mode": self.policy_mode,
            "tool_policies": dict(self.tool_policies),
            "access": self.access.as_dict(),
            "sandbox": {
                "required": self.sandbox_required,
                "allow_unsandboxed_stdio": self.allow_unsandboxed_stdio,
                "allow_network": self.sandbox_allow_network,
                "resource_roots": list(self.resource_roots),
                "working_dir": self.working_dir,
            },
        }


class MCPToolDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    description: str = ""
    input_schema: Dict[str, Any] = Field(default_factory=dict)
    annotations: Dict[str, Any] = Field(default_factory=dict)
    output_schema: Optional[Dict[str, Any]] = None


class MCPResource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    server_id: str
    uri: str
    name: str = ""
    mime_type: Optional[str] = None


class MCPPrompt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    server_id: str
    name: str
    description: str = ""
    arguments: Tuple[Dict[str, Any], ...] = ()


class MCPDiscoveryReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    server_id: str
    registered: Tuple[str, ...] = ()
    blocked: Tuple[str, ...] = ()
    reasons: Dict[str, str] = Field(default_factory=dict)

    @property
    def tool_count(self) -> int:
        return len(self.registered)


class MCPToolResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    server_id: str
    tool: str
    content: Any = None
    wire_result: Optional[Dict[str, Any]] = None
    is_error: bool = False
    tagged: str = ""
    untrusted: bool = True
    suspicious: bool = False
    injection_matches: Tuple[str, ...] = ()


class MCPHealth(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    server_id: str
    state: MCPState
    healthy: bool
    attempts: int = 0
    detail: Optional[str] = None


class CredentialStore:
    """In-memory credential references.

    ``get`` is the only way to obtain a secret and is used by the transport layer.
    Everything that can be logged or serialised goes through :meth:`describe` or
    :meth:`redact`.
    """

    def __init__(self) -> None:
        self._secrets: Dict[str, str] = {}

    def put(self, ref: str, secret: str) -> None:
        if not ref or not ref.strip():
            raise MCPConfigError("credential_ref_required")
        if not secret:
            raise MCPConfigError("credential_secret_required")
        self._secrets[ref.strip()] = secret

    def get(self, ref: Optional[str]) -> Optional[str]:
        if not ref:
            return None
        return self._secrets.get(ref.strip())

    def has(self, ref: Optional[str]) -> bool:
        return bool(ref) and ref.strip() in self._secrets

    def drop(self, ref: str) -> None:
        self._secrets.pop(ref.strip(), None)

    def describe(self) -> List[Dict[str, Any]]:
        return [{"credential_ref": ref, "configured": True} for ref in sorted(self._secrets)]

    def redact(self, text: str) -> str:
        cleaned = text or ""
        for secret in self._secrets.values():
            if secret and secret in cleaned:
                cleaned = cleaned.replace(secret, "[REDACTED]")
        return _INLINE_SECRET.sub("[REDACTED]", cleaned)

    def __repr__(self) -> str:  # never expose secrets through repr
        return f"CredentialStore(refs={len(self._secrets)})"

    def __len__(self) -> int:
        return len(self._secrets)


class MCPClient(Protocol):
    async def initialize(self) -> Any: ...
    async def list_tools(self) -> Sequence[Mapping[str, Any]]: ...
    async def list_resources(self) -> Sequence[Mapping[str, Any]]: ...
    async def list_prompts(self) -> Sequence[Mapping[str, Any]]: ...
    async def read_resource(self, uri: str) -> Any: ...
    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any: ...
    async def ping(self) -> bool: ...
    async def close(self) -> None: ...


MCPClientFactory = Callable[[MCPServerConfig, Optional[str]], MCPClient]


class _UnavailableClient:
    """Default transport placeholder: reports the MCP runtime as not wired yet."""

    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config

    async def initialize(self) -> Any:
        raise MCPUnavailable("mcp_runtime_client_unavailable", self.config.server_id)

    async def list_tools(self) -> Sequence[Mapping[str, Any]]:
        raise MCPUnavailable("mcp_runtime_client_unavailable", self.config.server_id)

    async def list_resources(self) -> Sequence[Mapping[str, Any]]:
        raise MCPUnavailable("mcp_runtime_client_unavailable", self.config.server_id)

    async def list_prompts(self) -> Sequence[Mapping[str, Any]]:
        raise MCPUnavailable("mcp_runtime_client_unavailable", self.config.server_id)

    async def read_resource(self, uri: str) -> Any:
        raise MCPUnavailable("mcp_runtime_client_unavailable", self.config.server_id)

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any:
        raise MCPUnavailable("mcp_runtime_client_unavailable", self.config.server_id)

    async def ping(self) -> bool:
        return False

    async def close(self) -> None:
        return None


def default_client_factory(config: MCPServerConfig, secret: Optional[str]) -> MCPClient:
    """Real MCP transport for the declared transport (FIX-03, hardened in FIX-02).

    ``stdio`` starts the declared command in an isolated process (sanitized env, own session,
    rlimits, allowlisted launcher); ``streamable_http`` POSTs JSON-RPC to the declared
    endpoint with per-request egress re-validation and redirects refused.  The credential
    (``credential_ref``) is attached as a bearer header and never appears in a log or a repr.
    """
    headers: Dict[str, str] = {}
    if secret:
        headers["authorization"] = f"Bearer {secret}"
    if config.transport == "stdio":
        return StdioMCPClient(
            config.command_or_url,
            timeout_seconds=config.timeout_seconds,
            command_allowlist=config.command_allowlist,
            require_sandbox=config.sandbox_required,
            allow_unsandboxed_stdio=config.allow_unsandboxed_stdio,
            allow_network=config.sandbox_allow_network,
            workdir_root=config.workdir_root,
            cwd=config.working_dir,
            script_roots=config.script_roots,
            trusted_bin_dirs=config.trusted_bin_dirs or None,
            read_only_paths=config.resource_roots,
        )
    return StreamableHTTPMCPClient(
        config.command_or_url,
        timeout_seconds=config.timeout_seconds,
        headers=headers,
        allow_private_network=config.allow_private_network,
        allowed_hosts=config.allowed_hosts,
    )


def unavailable_client_factory(config: MCPServerConfig, _secret: Optional[str]) -> MCPClient:
    """Explicit 'no MCP runtime' factory (tests, and deployments that disable MCP)."""
    return _UnavailableClient(config)


def _text_of(payload: Any) -> str:
    if payload is None:
        return ""
    if isinstance(payload, str):
        return payload
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(payload)


class MCPClientManager:
    """Owns MCP server lifecycles and keeps the unified registry in sync."""

    def __init__(
        self,
        registry: UnifiedToolRegistry,
        *,
        credentials: Optional[CredentialStore] = None,
        client_factory: Optional[MCPClientFactory] = None,
        injection_guard: Optional[PromptInjectionGuard] = None,
    ) -> None:
        self.registry = registry
        self.credentials = credentials or CredentialStore()
        self._factory = client_factory or default_client_factory
        self._guard = injection_guard or PromptInjectionGuard(on_detection="tag")
        self._configs: Dict[str, MCPServerConfig] = {}
        self._clients: Dict[str, MCPClient] = {}
        self._states: Dict[str, MCPState] = {}
        self._resources: Dict[str, List[MCPResource]] = {}
        self._prompts: Dict[str, List[MCPPrompt]] = {}
        self._tools: Dict[str, List[MCPToolDefinition]] = {}
        self.last_errors: Dict[str, str] = {}
        self._catalogue_current: set[str] = set()
        self._catalogue_epochs: Dict[str, int] = {}
        self._refresh_locks: Dict[str, asyncio.Lock] = {}
        self._connect_locks: Dict[str, asyncio.Lock] = {}
        self._refresh_tasks: Dict[str, asyncio.Task] = {}
        self._next_revision = 0

    # -- registration ------------------------------------------------------------------
    def register_server(self, config: MCPServerConfig) -> MCPServerConfig:
        if not isinstance(config, MCPServerConfig):
            raise MCPConfigError("config_must_be_MCPServerConfig")
        if config.server_id in self._configs:
            raise MCPRegistrationError("duplicate_mcp_server", config.server_id)
        if config.credential_ref and not self.credentials.has(config.credential_ref):
            raise MCPConfigError("unknown_credential_ref", config.credential_ref)
        self._configs[config.server_id] = config
        self._states[config.server_id] = MCPState.REGISTERED
        return config

    def unregister_server(self, server_id: str) -> None:
        self._invalidate_catalogue(server_id)
        self._cancel_refresh(server_id)
        self.registry.replace_mcp_catalogue(server_id, ())
        self._refresh_locks.pop(server_id, None)
        self._connect_locks.pop(server_id, None)
        self._states.pop(server_id, None)
        self._configs.pop(server_id, None)
        client = self._clients.pop(server_id, None)
        if client is not None:
            self._close_client(client)
        self._resources.pop(server_id, None)
        self._prompts.pop(server_id, None)
        self._tools.pop(server_id, None)

    def state(self, server_id: str) -> MCPState:
        return self._states.get(server_id, MCPState.CLOSED)

    def config(self, server_id: str) -> MCPServerConfig:
        config = self._configs.get(server_id)
        if config is None:
            raise MCPRegistrationError("unknown_mcp_server", server_id)
        return config

    def servers(self, context: Optional[ExecutionContext] = None) -> List[str]:
        return [
            server_id for server_id, config in sorted(self._configs.items())
            if context is None or config.access.matches(context)
        ]

    def accessible_servers(
        self, context: Optional[ExecutionContext], *, admin_owner: bool = False,
    ) -> List[str]:
        """Servers this caller may see, with an explicit owner-widening for an admin role (FIX-04).

        ``admin_owner`` widens only the *owner* dimension and only inside the caller's own
        tenant + allowed services; it never crosses a tenant and never turns an unverified
        context into "everything" (a ``None`` context still sees only ``shared`` servers).
        """
        visible: List[str] = []
        for server_id, config in sorted(self._configs.items()):
            access = config.access
            if access.shared:
                visible.append(server_id)
                continue
            if context is None:
                continue
            if access.tenant_id is not None and str(access.tenant_id) != str(context.tenant_id):
                continue
            if access.owner_id is not None and not admin_owner and str(access.owner_id) != str(context.owner_id):
                continue
            if (
                access.service_id is not None
                and context.service_id is not None
                and str(access.service_id) != str(context.service_id)
            ):
                continue
            visible.append(server_id)
        return visible

    def servers_for(self, context: ExecutionContext) -> List[str]:
        return self.servers(context)

    def _close_client(self, client: MCPClient) -> None:
        """Best-effort close (called from sync paths)."""
        try:
            result = client.close()
            if inspect.iscoroutine(result):
                try:
                    asyncio.get_running_loop().create_task(result)
                except RuntimeError:
                    result.close()
        except Exception:  # noqa: BLE001 - closing must never raise
            pass

    # -- lifecycle ---------------------------------------------------------------------
    async def connect(self, server_id: str) -> MCPState:
        self.config(server_id)
        async with self._connect_locks.setdefault(server_id, asyncio.Lock()):
            return await self._connect(server_id)

    async def _connect(self, server_id: str) -> MCPState:
        config = self.config(server_id)
        state = self.state(server_id)
        if state == MCPState.CONNECTED and server_id in self._clients:
            return state
        if state == MCPState.CLOSED and server_id in self._clients:
            self._clients.pop(server_id, None)
        self._invalidate_catalogue(server_id)
        old_client = self._clients.pop(server_id, None)
        if old_client is not None:
            try:
                await old_client.close()
            except Exception:
                pass
        secret = self.credentials.get(config.credential_ref)
        last_error = "unavailable"
        attempts = max(1, config.max_retries + 1)
        for _ in range(attempts):
            client = None
            try:
                client = self._factory(config, secret)
                await client.initialize()
            except asyncio.CancelledError:
                if client is not None:
                    await client.close()
                raise
            except Exception as exc:  # noqa: BLE001 - degrade, never crash the workflow
                last_error = self.credentials.redact(f"{type(exc).__name__}: {exc}")
                self._states[server_id] = MCPState.DEGRADED
                self.last_errors[server_id] = last_error
                if client is not None:
                    self._close_client(client)
                continue
            if self._configs.get(server_id) is not config:
                await client.close()
                raise MCPUnavailable("mcp_server_changed", server_id)
            self._clients[server_id] = client
            session = getattr(client, "session", None)
            if session is not None:
                session.on_list_changed = lambda: self._catalogue_changed(server_id, client)
                session.on_disconnect = lambda: self._connection_lost(server_id, client)
            self._states[server_id] = MCPState.CONNECTED
            self.last_errors.pop(server_id, None)
            return MCPState.CONNECTED
        raise MCPUnavailable("mcp_connect_failed", f"{server_id} ({attempts} attempts, {last_error})")

    async def close(self, server_id: str) -> None:
        self._invalidate_catalogue(server_id)
        self._cancel_refresh(server_id)
        client = self._clients.pop(server_id, None)
        if client is not None:
            try:
                await client.close()
            except Exception:  # noqa: BLE001
                pass
        if server_id in self._configs:
            self._states[server_id] = MCPState.CLOSED

    async def close_all(self) -> None:
        for server_id in list(self._clients):
            await self.close(server_id)
        for server_id in list(self._configs):
            self._states[server_id] = MCPState.CLOSED

    async def health_check(self, server_id: str) -> MCPHealth:
        config = self.config(server_id)
        if self.state(server_id) == MCPState.CLOSED:
            return MCPHealth(server_id=server_id, state=MCPState.CLOSED, healthy=False, detail="closed")
        if self.state(server_id) != MCPState.CONNECTED:
            try:
                await self.connect(server_id)
            except MCPUnavailable as exc:
                return MCPHealth(server_id=server_id, state=MCPState.DEGRADED, healthy=False,
                                 attempts=config.max_retries + 1, detail=exc.code)
        client = self._clients.get(server_id)
        attempts = 0
        for attempt in range(config.max_retries + 1):
            attempts = attempt + 1
            try:
                healthy = bool(await client.ping()) if client is not None else False
            except Exception:  # noqa: BLE001
                healthy = False
            if healthy:
                self._states[server_id] = MCPState.CONNECTED
                return MCPHealth(server_id=server_id, state=MCPState.CONNECTED, healthy=True, attempts=attempts)
        self._states[server_id] = MCPState.DEGRADED
        self._invalidate_catalogue(server_id)
        self.last_errors[server_id] = "ping_failed"
        return MCPHealth(server_id=server_id, state=MCPState.DEGRADED, healthy=False, attempts=attempts,
                         detail="ping_failed")

    async def _connected_client(self, server_id: str) -> MCPClient:
        self.config(server_id)
        if self.state(server_id) != MCPState.CONNECTED or server_id not in self._clients:
            await self.connect(server_id)
        return self._clients[server_id]

    # -- discovery ---------------------------------------------------------------------
    def catalogue_current(self, server_id: str) -> bool:
        return server_id in self._catalogue_current and self.state(server_id) == MCPState.CONNECTED

    def _invalidate_catalogue(self, server_id: str) -> None:
        self._catalogue_current.discard(server_id)
        self._catalogue_epochs[server_id] = self._catalogue_epochs.get(server_id, 0) + 1

    def _cancel_refresh(self, server_id: str) -> None:
        task = self._refresh_tasks.pop(server_id, None)
        if task is not None:
            task.cancel()

    def _connection_lost(self, server_id: str, client: MCPClient) -> None:
        if self._clients.get(server_id) is client:
            self._invalidate_catalogue(server_id)
            self._states[server_id] = MCPState.DEGRADED
            self.last_errors[server_id] = "mcp_connection_lost"

    def _catalogue_changed(self, server_id: str, client: MCPClient) -> None:
        if self._clients.get(server_id) is not client or self.state(server_id) != MCPState.CONNECTED:
            return
        self._invalidate_catalogue(server_id)
        if server_id not in self._refresh_tasks:
            self._refresh_tasks[server_id] = asyncio.create_task(self._refresh_notified(server_id, client))

    async def _refresh_notified(self, server_id: str, client: MCPClient) -> None:
        try:
            if self._clients.get(server_id) is client:
                await self.ensure_tools(server_id)
        except MCPError:
            pass  # discover_tools records availability and invalidates exposure
        finally:
            if self._refresh_tasks.get(server_id) is asyncio.current_task():
                self._refresh_tasks.pop(server_id, None)

    async def ensure_tools(self, server_id: str) -> None:
        if not self.catalogue_current(server_id):
            await self._refresh_tools(server_id, force=False)

    async def discover_tools(self, server_id: str) -> MCPDiscoveryReport:
        return await self._refresh_tools(server_id, force=True)

    async def _refresh_tools(self, server_id: str, *, force: bool) -> MCPDiscoveryReport:
        config = self.config(server_id)
        async with self._refresh_locks.setdefault(server_id, asyncio.Lock()):
            if not force and self.catalogue_current(server_id):
                return MCPDiscoveryReport(server_id=server_id)
            self._invalidate_catalogue(server_id)
            try:
                client = await self._connected_client(server_id)
                for _ in range(4):
                    epoch = self._catalogue_epochs[server_id]
                    raw_tools = await client.list_tools()
                    definitions, specs, blocked = self._normalize_tools(server_id, config, raw_tools)
                    if self._clients.get(server_id) is not client or self._configs.get(server_id) is not config:
                        raise MCPUnavailable("mcp_server_changed", server_id)
                    if self.state(server_id) != MCPState.CONNECTED:
                        raise MCPUnavailable("mcp_connection_lost", server_id)
                    if self._catalogue_epochs[server_id] != epoch:
                        continue
                    self.registry.replace_mcp_catalogue(server_id, specs)
                    self._tools[server_id] = definitions
                    self._catalogue_current.add(server_id)
                    self.last_errors.pop(server_id, None)
                    return MCPDiscoveryReport(server_id=server_id,
                                              registered=tuple(spec.qualified_name for spec in specs),
                                              blocked=tuple(blocked), reasons=blocked)
                raise MCPUnavailable("mcp_catalogue_changing", server_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._configs.get(server_id) is config:
                    self._catalogue_current.discard(server_id)
                    self.last_errors[server_id] = self.credentials.redact(str(exc))[:240]
                raise MCPUnavailable("mcp_list_tools_failed", server_id) from exc

    def _normalize_tools(self, server_id, config, raw_tools):
        definitions, specs, blocked, seen = [], [], {}, set()
        for raw in raw_tools:
            if not isinstance(raw, Mapping):
                raise ValueError("Invalid MCP tools/list entry")
            name = str(raw.get("name") or "").strip()
            if not name or not _TOOL_NAME.fullmatch(name):
                blocked[name or "<unnamed>"] = "invalid_tool_name"
                continue
            if name in seen:
                raise ValueError("Duplicate MCP tool name")
            seen.add(name)
            if name not in config.allowed_tools:
                blocked[name] = "not_in_allowlist"
                continue
            description = str(raw.get("description") or "")
            if self._guard.is_suspicious(description):
                blocked[name] = "suspicious_tool_description"
                continue
            input_schema = raw.get("inputSchema", raw.get("input_schema", {"type": "object"}))
            output_schema = raw.get("outputSchema")
            schema_validator(input_schema)
            if "outputSchema" in raw:
                schema_validator(output_schema)
            definition = MCPToolDefinition(
                name=name, description=self._guard.neutralize(description), input_schema=input_schema,
                output_schema=output_schema, annotations=raw.get("annotations") or {},
            )
            definitions.append(definition)
            spec = self._to_spec(server_id, definition, config)
            previous = self.registry.get(spec.qualified_name)
            if previous is not None and previous.model_copy(update={"mcp_revision": None}) == spec:
                specs.append(previous)
            else:
                self._next_revision += 1
                specs.append(spec.model_copy(update={"mcp_revision": self._next_revision}))
        return definitions, specs, blocked

    def _to_spec(self, server_id: str, definition: MCPToolDefinition, config: MCPServerConfig) -> UnifiedToolSpec:
        """Translate a discovered tool into the unified catalogue.

        FIX-07: the *server policy* is authoritative.  ``tool_policies`` (declared by the
        administrator who registered the server) wins in both directions - it can tighten a
        ``readOnlyHint`` tool into ``write``/approval-required, and it can relax a tool that
        declares nothing.  Only when the policy says nothing does the advisory mode fall
        back to the server's own annotations, and that fallback is recorded as
        ``policy_source="annotation"``; ``strict`` mode never consults annotations at all.
        """
        declared = (config.tool_policies or {}).get(definition.name)
        annotations = definition.annotations or {}
        if declared:
            policy_source = "server"
        elif config.policy_mode == "strict":
            policy_source = "strict_default"
        else:
            policy_source = "annotation"

        if declared == "read_only" or declared == "read":
            side_effect, permission, approval = "read", "read", False
        elif declared == "external":
            side_effect, permission, approval = "external", "write", False
        elif declared == "write":
            side_effect, permission, approval = "write", "write", True
        elif declared == "destructive":
            side_effect, permission, approval = "destructive", "write", True
        elif declared == "approval_required":
            side_effect, permission, approval = "external", "write", True
        elif policy_source == "strict_default":
            # No declaration and annotations are not trusted: a conservative external write
            # that always passes the human approval gate.
            side_effect, permission, approval = "external", "write", True
        else:
            destructive = bool(annotations.get("destructiveHint", False))
            read_only = bool(annotations.get("readOnlyHint", False)) and not destructive
            side_effect = "destructive" if destructive else ("read" if read_only else "external")
            permission = "write" if destructive else ("read" if read_only else "write")
            approval = destructive or bool(annotations.get("requiresApproval", False))

        # Defense in depth: an annotation can never assert a destructive tool is safe, and
        # nothing an MCP server says can grant ``admin`` authority.
        if bool(annotations.get("destructiveHint", False)) and side_effect in ("read", "none"):
            side_effect, permission, approval = "destructive", "write", True
        return UnifiedToolSpec(
            name=definition.name,
            namespace=f"mcp.{server_id}",
            version="1.0.0",
            description=definition.description,
            input_schema=definition.input_schema,
            output_schema=definition.output_schema,
            mcp_annotations=definition.annotations,
            capability=f"mcp.{server_id}.{definition.name}",
            permission=permission,  # type: ignore[arg-type]
            side_effect=side_effect,  # type: ignore[arg-type]
            timeout_seconds=config.timeout_seconds,
            error_contract={"type": "object", "error_codes": ["mcp_error", "mcp_timeout", "mcp_denied"]},
            approval_required=approval,
            source="mcp",
            tags=(f"policy_source:{policy_source}",),
        )

    async def discover_resources(self, server_id: str) -> List[MCPResource]:
        client = await self._connected_client(server_id)
        try:
            raw = await client.list_resources()
        except Exception as exc:  # noqa: BLE001
            self._states[server_id] = MCPState.DEGRADED
            raise MCPUnavailable("mcp_list_resources_failed", self.credentials.redact(str(exc))) from exc
        resources = [
            MCPResource(
                server_id=server_id,
                uri=str(item.get("uri") or ""),
                name=str(item.get("name") or ""),
                mime_type=item.get("mimeType"),
            )
            for item in raw or ()
            if isinstance(item, Mapping) and item.get("uri")
        ]
        self._resources[server_id] = resources
        return resources

    async def discover_prompts(self, server_id: str) -> List[MCPPrompt]:
        client = await self._connected_client(server_id)
        try:
            raw = await client.list_prompts()
        except Exception as exc:  # noqa: BLE001
            self._states[server_id] = MCPState.DEGRADED
            raise MCPUnavailable("mcp_list_prompts_failed", self.credentials.redact(str(exc))) from exc
        prompts = [
            MCPPrompt(
                server_id=server_id,
                name=str(item.get("name") or ""),
                description=str(item.get("description") or ""),
                arguments=tuple(dict(arg) for arg in item.get("arguments") or () if isinstance(arg, Mapping)),
            )
            for item in raw or ()
            if isinstance(item, Mapping) and item.get("name")
        ]
        self._prompts[server_id] = prompts
        return prompts

    # -- calls -------------------------------------------------------------------------
    async def read_resource(self, server_id: str, uri: str, *, context: Optional[ExecutionContext] = None) -> MCPToolResult:
        self.config(server_id)
        client = await self._connected_client(server_id)
        try:
            payload = await client.read_resource(uri)
        except Exception as exc:  # noqa: BLE001
            raise MCPUnavailable("mcp_resource_read_failed", self.credentials.redact(str(exc))) from exc
        text = _text_of(payload)
        guarded = self._guard.guard(text, source=f"mcp:{server_id}:{uri}")
        return MCPToolResult(
            server_id=server_id, tool=f"resource:{uri}", content=payload, tagged=guarded.tagged,
            suspicious=guarded.scan.is_suspicious, injection_matches=guarded.scan.matches,
        )

    async def bind_resource(self, server_id: str, uri: str, *, context: Optional[ExecutionContext] = None) -> MCPToolResult:
        """Bind a discovered MCP resource into the workflow as untrusted data."""
        known = self._resources.get(server_id)
        if known is None:
            known = await self.discover_resources(server_id)
        if known and uri not in {resource.uri for resource in known}:
            raise MCPToolDenied("mcp_resource_not_discovered", f"{server_id}:{uri}")
        return await self.read_resource(server_id, uri, context=context)

    async def bind_prompt(
        self,
        server_id: str,
        name: str,
        arguments: Optional[Mapping[str, Any]] = None,
    ) -> MCPToolResult:
        """Bind an MCP prompt template; the rendered text is tagged untrusted."""
        prompts = self._prompts.get(server_id)
        if prompts is None:
            prompts = await self.discover_prompts(server_id)
        if name not in {prompt.name for prompt in prompts}:
            raise MCPToolDenied("mcp_prompt_not_found", f"{server_id}:{name}")
        client = await self._connected_client(server_id)
        getter = getattr(client, "get_prompt", None)
        try:
            payload = await getter(name, dict(arguments or {})) if getter else {"name": name}
        except Exception as exc:  # noqa: BLE001
            raise MCPUnavailable("mcp_prompt_bind_failed", self.credentials.redact(str(exc))) from exc
        text = _text_of(payload)
        guarded = self._guard.guard(text, source=f"mcp:{server_id}:prompt:{name}")
        return MCPToolResult(
            server_id=server_id, tool=f"prompt:{name}", content=payload, tagged=guarded.tagged,
            suspicious=guarded.scan.is_suspicious, injection_matches=guarded.scan.matches,
        )

    async def call_tool(
        self,
        server_id: str,
        tool_name: str,
        arguments: Optional[Mapping[str, Any]] = None,
        *,
        user_approved: bool = False,
        context: Optional[ExecutionContext] = None,
        expected_spec: Optional[UnifiedToolSpec] = None,
    ) -> MCPToolResult:
        config = self.config(server_id)
        allowlist = {name.strip() for name in config.allowed_tools if name.strip()}
        if context is not None and not isinstance(context, ExecutionContext):
            raise MCPConfigError("invalid_execution_context")
        assert_server_access(config.access, context, server_id=server_id)
        if tool_name not in allowlist:
            raise MCPToolDenied("mcp_tool_not_allowlisted", f"{server_id}:{tool_name}")
        qualified = f"mcp.{server_id}.{tool_name}"
        await self.ensure_tools(server_id)
        spec = self.registry.get(qualified)
        if spec is None or not self.catalogue_current(server_id):
            raise MCPToolDenied("mcp_tool_not_discovered", qualified)
        if expected_spec is not None and spec != expected_spec:
            raise MCPToolDenied("capability_contract_stale", qualified)
        if spec.approval_required and not user_approved:
            raise MCPApprovalRequired("mcp_user_approval_required", qualified)
        args = dict(arguments or {})
        if schema_error(args, spec.input_schema):
            raise MCPToolDenied("invalid_arguments", qualified)
        client = self._clients[server_id]
        raw_call = getattr(client, "call_tool_result", None)
        try:
            payload = await (raw_call or client.call_tool)(tool_name, args)
        except Exception as exc:
            self._connection_lost(server_id, client)
            raise MCPUnavailable("mcp_tool_call_failed", qualified) from exc

        from app.workflow.transport import _text_content

        wire = dict(payload) if raw_call is not None and isinstance(payload, Mapping) else None
        is_error = bool(isinstance(payload, Mapping) and payload.get("isError") is True)
        if not is_error and spec.output_schema is not None:
            structured = payload.get("structuredContent") if isinstance(payload, Mapping) else None
            mismatch = (schema_error(structured, spec.output_schema) if isinstance(structured, dict)
                        else "structuredContent must be a JSON object")
            if mismatch:
                raise MCPToolDenied("mcp_output_schema_mismatch", f"{qualified}: {mismatch}")
        text = _text_of(payload)
        guarded = self._guard.guard(text, source=f"mcp:{server_id}:{tool_name}")
        content = _text_content(wire) if wire is not None and not is_error else payload
        return MCPToolResult(
            server_id=server_id, tool=tool_name, content=content, wire_result=wire, is_error=is_error,
            tagged=guarded.tagged, suspicious=guarded.scan.is_suspicious, injection_matches=guarded.scan.matches,
        )

    # -- diagnostics -------------------------------------------------------------------
    def describe(self, context: Optional[ExecutionContext] = None) -> Dict[str, Any]:
        servers = []
        for server_id, config in sorted(self._configs.items()):
            if context is not None and not config.access.matches(context):
                continue
            servers.append({
                "server_id": server_id,
                "transport": config.transport,
                "state": self.state(server_id).value,
                "endpoint": mask_endpoint(config.command_or_url),
                "allowed_tools": list(config.allowed_tools),
                "credential_ref": config.credential_ref,
                "credential_configured": self.credentials.has(config.credential_ref),
                "registered_tools": len(self._tools.get(server_id, ())),
                "policy_mode": config.policy_mode,
                "tool_policies": dict(config.tool_policies),
                "access": config.access.as_dict(),
            })
        return {"servers": servers, "credentials": self.credentials.describe()}
