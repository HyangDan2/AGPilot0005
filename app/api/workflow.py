"""R3 Workflow REST + SSE API.

Base: ``/api/v1/agent/workflows``.

Identity is never read from the body: every endpoint resolves the caller through
:func:`app.core.auth.require_authenticated_caller`, and a run is only visible to the
tenant/owner/service that created it (``_authorize_run``).  A run that belongs to someone
else answers ``404 workflow_run_not_found`` — the same answer as a run that does not
exist, so the endpoint cannot be used to probe for other tenants' runs.

Errors use the structured envelope shared with the R2-W workspace / Canvas contract::

    {"detail": {"code": "...", "message": "...", "retryable": false, "context": {...}}}
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
import uuid
from typing import Any, Dict, List, Literal, Optional, Sequence

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.config import settings
from app.core.auth import ExecutionScope, require_admin_caller, require_authenticated_caller
from app.schemas.events import SSEEvent
from app.workflow import build_workflow_stack
from app.workflow.capability_scope import ScopedCapabilityIndex
from app.workflow.checkpoint import (
    CheckpointError,
    WorkflowCheckpoint,
    WorkflowCheckpointStore,
    default_checkpoint_path,
)
from app.workflow.events_journal import EVENT_REPLAY_EXPIRED, EventReplayExpired
from app.workflow.isolation import require_mcp_admin
from app.workflow.ledger import default_ledger_path
from app.workflow.mcp import MCPConfigError, MCPError, MCPRegistrationError, MCPServerConfig
from app.workflow.office_adapter import OFFICE_CAPABILITIES, OfficeAdapterError, get_office_adapter
from app.workflow.planner import PlannerError, PlannerRequest
from app.workflow.runtime import (
    WorkflowRunRequest,
    WorkflowRuntime,
    WorkflowRuntimeError,
)
from app.workflow.safety import (
    ApprovalError,
    ExecutionContext,
    ScopeViolation,
    classify_principal,
    ensure_human_approver,
)
from app.workflow.scope import (
    ExecutionScopeAuthority,
    R2WorkspaceResolver,
    ToolAccessPolicy,
    WorkspaceToolPolicy,
)
from app.workflow.transport import MCPTransportError

__all__ = [
    "router",
    "WorkflowService",
    "get_workflow_service",
    "peek_workflow_service",
    "reset_workflow_service",
    "set_workflow_service",
]


def _http(status_code: int, code: str, message: str, **context: Any) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, "retryable": False, "context": context},
    )


def _require_mcp_admin(scope: ExecutionScope) -> None:
    """MCP management gate, answered as the contract's 403 envelope (WP-10 / QP-11).

    ``require_mcp_admin`` raises :class:`ScopeViolation`; letting it escape an endpoint would
    become a bare 500, so every management route maps it to ``403 mcp_admin_required`` here.
    """
    try:
        require_mcp_admin(scope)
    except ScopeViolation as exc:
        raise _http(403, exc.code, str(exc)) from exc


def _load_run_checkpoint(store: WorkflowCheckpointStore, run_id: str) -> Optional[WorkflowCheckpoint]:
    """Read one checkpoint, mapping an unreadable payload to the typed envelope (QP-17).

    A row whose ``payload`` no longer decodes is neither a missing run (404) nor a server
    crash (bare 500): it is ``422 checkpoint_corrupted`` so a recovery UI can branch on the
    code and the original bytes stay untouched for an operator to inspect.
    """
    try:
        return store.load_raw(run_id)
    except CheckpointError as exc:
        if exc.code == "checkpoint_corrupted":
            raise _http(
                422, "checkpoint_corrupted", f"checkpoint of {run_id} cannot be read",
                run_id=run_id, recovery="restore_from_backup_or_abandon_run",
            ) from exc
        raise


# --------------------------------------------------------------------------------------
# Request models
# --------------------------------------------------------------------------------------
class PlanRequestBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    query: str = ""
    context: Dict[str, Any] = Field(default_factory=dict)
    budget: Dict[str, Any] = Field(default_factory=dict)
    execution_mode: Literal["auto", "direct", "workflow"] = "auto"
    available_capabilities: List[str] = Field(default_factory=list)


class RunRequestBody(WorkflowRunRequest):
    model_config = ConfigDict(extra="ignore")

    stream: bool = False


class ResumeBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    approval: Optional[Dict[str, Any]] = None


class ApproveBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # Deprecated input: kept only so an old client does not break.  The approver is always
    # the authenticated caller (FIX-06); a value that disagrees is refused.
    approved_by: Optional[str] = None
    ttl_seconds: int = 300


class RecoveryBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: Literal["retry", "abandon"]


class RejectBody(BaseModel):
    """A human answer to a pending approval gate (FIX-05).

    ``approval_id`` is optional and only narrows the decision to the gate the caller saw
    (a mismatch is refused).  ``reason`` is recorded, never executed.
    """

    model_config = ConfigDict(extra="ignore")

    approval_id: Optional[str] = None
    reason: Optional[str] = None
    note: Optional[str] = None


class MCPServerBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    server_id: str
    transport: Literal["stdio", "streamable_http"] = "streamable_http"
    command_or_url: str
    allowed_tools: List[str] = Field(default_factory=list)
    timeout_seconds: float = 15.0
    max_retries: int = 2
    credential_ref: Optional[str] = None
    description: str = ""
    connect: bool = True
    # -- FIX-07: server policy is declared by the administrator, not by the server
    tool_policies: Dict[str, str] = Field(default_factory=dict)
    policy_mode: Literal["advisory", "strict"] = "strict"
    shared: bool = False
    allowed_hosts: List[str] = Field(default_factory=list)
    command_allowlist: List[str] = Field(default_factory=list)
    allow_private_network: bool = False
    # FIX-02: extra read-only resource roots for a sandboxed stdio child (never a host root).
    resource_roots: List[str] = Field(default_factory=list)
    # FIX-05: the (absolute) directory the child runs in.  Bound read-write into the
    # sandbox, so a protected path is refused at registration.
    working_dir: Optional[str] = None


# --------------------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------------------
def _office_service_roots() -> Dict[str, str]:
    """Per-service HTTP roots for the R3 office adapter (WO-INT-01).

    ``AGCORE_R3_OFFICE_AGCORE_URL`` and ``AGCORE_R3_OFFICE_AGTOOLS_URL`` name the root of each
    owning service.  When neither is set the legacy single root (``AGCORE_AGTOOLS_BASE_URL``)
    is used unchanged, so an existing deployment keeps its FIX-08 behaviour.
    """
    roots: Dict[str, str] = {}
    for service, env_key in (
        ("agcore", "AGCORE_R3_OFFICE_AGCORE_URL"),
        ("agtools", "AGCORE_R3_OFFICE_AGTOOLS_URL"),
    ):
        value = (os.environ.get(env_key) or "").strip()
        if value:
            roots[service] = value
    return roots


def _office_service_tokens() -> Dict[str, str]:
    """Per-service credentials for the R3 office adapter (WO-INT-02 / WP-01).

    ``AGCORE_R3_OFFICE_AGCORE_TOKEN`` and ``AGCORE_R3_OFFICE_AGTOOLS_TOKEN``: AGCore and
    AGTools are separate services with separate secrets, and each call carries only the
    credential of the service that owns the capability.  When neither is set the adapter keeps
    the pre-WP-01 behaviour (no credential header) for the legacy single-root deployment.
    """
    tokens: Dict[str, str] = {}
    for service, env_key in (
        ("agcore", "AGCORE_R3_OFFICE_AGCORE_TOKEN"),
        ("agtools", "AGCORE_R3_OFFICE_AGTOOLS_TOKEN"),
    ):
        value = (os.environ.get(env_key) or "").strip()
        if value:
            tokens[service] = value
    return tokens


def _default_office_adapter() -> Any:
    """The office adapter chosen by ``AGCORE_R3_OFFICE_ADAPTER`` (``mock`` | ``runtime``).

    A misconfigured runtime adapter degrades to ``None`` instead of answering capability
    calls with fake data: a step that needs it then fails with ``mcp_unavailable``-style
    evidence instead of a silent mock result.
    """
    kind = (os.environ.get("AGCORE_R3_OFFICE_ADAPTER") or "mock").strip().lower()
    service_roots = _office_service_roots()
    try:
        return get_office_adapter(
            kind,
            environment=settings.ENVIRONMENT,
            base_url=(os.environ.get("AGCORE_AGTOOLS_BASE_URL") or "").strip() or None,
            service_roots=service_roots or None,
            service_tokens=_office_service_tokens() or None,
        )
    except OfficeAdapterError:
        return None


_DEFAULT_OFFICE = object()


class WorkflowService:
    """Owns one runtime + checkpoint store for the API process."""

    def __init__(
        self,
        *,
        runtime: Optional[WorkflowRuntime] = None,
        office: Any = _DEFAULT_OFFICE,
        checkpoint_path: Optional[str] = None,
        checkpoint_backend: str = "sqlite",
        workspace_root: Optional[str] = None,
        scope_authority: Optional[ExecutionScopeAuthority] = None,
        tool_policy: Optional[ToolAccessPolicy] = None,
        workspace_policy: Optional[WorkspaceToolPolicy] = None,
        ledger_path: Optional[str] = None,
        ledger_backend: str = "sqlite",
        gateway: Optional[Any] = None,
        enable_llm_planner: Optional[bool] = None,
    ) -> None:
        # FIX-01: server-side attribution for conversation/workspace (replaceable in tests).
        self.scope_authority = scope_authority or ExecutionScopeAuthority(R2WorkspaceResolver())
        self.tool_policy = tool_policy or ToolAccessPolicy()
        # FIX-02 P0: workspace/canvas capabilities are fail-closed unless the feature is on
        # for the service and the binding can be verified right now.
        self.workspace_policy = workspace_policy or WorkspaceToolPolicy()
        self.last_scope_evidence: Dict[str, Any] = {}
        self.library = None
        if runtime is not None:
            self.runtime = runtime
            self.office = runtime.office
            # An injected runtime still gets the service's policy gates (FIX-01 / FIX-02 / FIX-08).
            if getattr(runtime, "tool_policy", None) is None:
                runtime.tool_policy = self.tool_policy
            if getattr(runtime, "workspace_policy", None) is None:
                runtime.workspace_policy = self.workspace_policy
            return
        self.office = _default_office_adapter() if office is _DEFAULT_OFFICE else office
        stack = build_workflow_stack(
            workspace_root=workspace_root,
            ledger_path=ledger_path or str(default_ledger_path()),
            ledger_backend=ledger_backend,  # type: ignore[arg-type]
            gateway=gateway,
            enable_llm_planner=enable_llm_planner,
        )
        store = WorkflowCheckpointStore(
            checkpoint_path or str(default_checkpoint_path()), backend=checkpoint_backend,  # type: ignore[arg-type]
        )
        self.runtime = WorkflowRuntime(
            registry=stack.registry,
            skills=stack.skills,
            rules=stack.rules,
            hooks=stack.hooks,
            mcp=stack.mcp,
            office=self.office,
            store=store,
            approvals=stack.safety["approvals"],
            ledger=stack.safety["idempotency"],
            execution_ledger=stack.safety.get("execution_ledger"),
            run_guard=stack.safety.get("run_guard"),
            tool_policy=self.tool_policy,
            workspace_policy=self.workspace_policy,
            planner=stack.planner,
            max_steps=stack.budget.max_step_budget,
            max_tool_calls=stack.budget.max_tool_calls,
            max_context_tokens=stack.budget.max_context_tokens,
            workspace_root=workspace_root,
        )
        # WO-R33 WP-01: the effective Built-in Library (Git + approved overlay) feeds the shared
        # skills / hooks / rules; published edits re-apply without a restart.
        self.library = None
        if os.environ.get("AGCORE_LIBRARY_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off"):
            from app.library.runtime import LibraryRuntime, get_library_store

            self.library = LibraryRuntime(get_library_store(), skills=stack.skills, hooks=stack.hooks)
            self.runtime.library = self.library
        # WO-R33 WP-06: ``artifact.verify`` is a real capability of this runtime (read-only, no correction).
        if os.environ.get("AGCORE_VERIFICATION_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off"):
            from app.api.verification import register_artifact_verify

            register_artifact_verify(stack.registry)

    # -- scope helpers ----------------------------------------------------------------
    def execution_context(self, scope: ExecutionScope, request: WorkflowRunRequest) -> ExecutionContext:
        """Build the run's execution context from the credential + server-side binding.

        The body never contributes tenant/owner/role (FIX-01): an attempt to set them is
        refused with ``body_scope_overrides_forbidden`` before anything executes.
        """
        try:
            resolved, _evidence = self.scope_authority.resolve(scope, request.context or {})
        except ScopeViolation as exc:
            raise _http(403, exc.code, str(exc)) from exc
        except ValueError as exc:
            raise _http(400, "invalid_scope", str(exc)) from exc
        self.last_scope_evidence = dict(_evidence.as_dict())
        return resolved

    def authorize_run(self, run_id: str, scope: ExecutionScope) -> WorkflowCheckpoint:
        checkpoint = _load_run_checkpoint(self.runtime.store, run_id)
        if checkpoint is None:
            raise _http(404, "workflow_run_not_found", f"no workflow run {run_id}")
        stored = checkpoint.scope or {}
        same_owner = (
            str(stored.get("tenant_id")) == str(scope.tenant_id)
            and str(stored.get("owner_id")) == str(scope.owner_id)
        )
        admin_transfer = scope.is_admin and scope.can_access_tenant(stored.get("tenant_id"))
        if not (same_owner or admin_transfer):
            raise _http(404, "workflow_run_not_found", f"no workflow run {run_id}")
        if stored.get("service_id") and not scope.can_access_service(stored.get("service_id")):
            raise _http(404, "workflow_run_not_found", f"no workflow run {run_id}")
        return checkpoint

    def run_context(self, scope: ExecutionScope, checkpoint: WorkflowCheckpoint) -> ExecutionContext:
        """Rebuild the run's execution context and re-verify its scope (WP-10 / FIX-01).

        Beyond comparing the stored dimensions, the workspace/conversation binding is
        re-resolved against the *current* server-side state, so a revoked workspace or a
        released conversation blocks the resume instead of inheriting an old decision.
        """
        stored = checkpoint.scope or {}
        admin_transfer = scope.is_admin and str(stored.get("tenant_id")) != str(scope.tenant_id)
        identity = (
            (str(stored.get("tenant_id")), str(stored.get("owner_id")), stored.get("service_id"))
            if admin_transfer else None
        )
        try:
            resolved, _evidence = self.scope_authority.revalidate(scope, stored, identity=identity)
        except ScopeViolation as exc:
            raise _http(404, "workflow_run_not_found", str(exc)) from exc
        except ValueError as exc:
            raise _http(404, "workflow_run_not_found", str(exc)) from exc
        return resolved

    # -- capability catalogue (FIX-08) --------------------------------------------------
    def office_availability(self) -> Dict[str, Dict[str, Any]]:
        office = self.runtime.office
        if office is None:
            return {
                capability: {
                    "capability": capability, "status": "unavailable", "adapter": "none",
                    "detail": "office_adapter_not_configured",
                }
                for capability in OFFICE_CAPABILITIES
            }
        return office.availability_report()

    # -- scoped capability discovery (FIX-04) ------------------------------------------
    def capability_index(self) -> ScopedCapabilityIndex:
        """The filter every capability surface goes through (never the raw registry)."""
        return ScopedCapabilityIndex(
            registry=self.runtime.registry,
            mcp=self.runtime.mcp,
            office=self.runtime.office,
            tool_policy=self.tool_policy,
        )

    def scoped_catalogue(self, scope: ExecutionScope, *, context: Optional[ExecutionContext] = None) -> Dict[str, Any]:
        """Tools + capabilities this caller may see; a missing scope is a refusal."""
        if context is None:
            try:
                context = self.execution_context(scope, WorkflowRunRequest(context={}))
            except HTTPException:
                raise _http(403, "execution_scope_unavailable", "the caller scope could not be verified")
        index = self.capability_index()
        tools = index.tool_envelopes(context, scope=scope)
        return {
            "scope": index.describe(context, scope=scope),
            "tools": tools,
            "capabilities": index.permitted_capabilities(context, scope=scope),
            "masked": True,
        }

    def filter_capabilities(
        self,
        scope: ExecutionScope,
        requested: Sequence[str],
        *,
        context: Optional[ExecutionContext] = None,
    ) -> List[str]:
        """Refuse a capability the caller does not hold instead of executing it (FIX-04)."""
        if not requested:
            return []
        if context is None:
            context = self.execution_context(scope, WorkflowRunRequest(context={}))
        allowed, refused = self.capability_index().filter_requested(requested, context, scope=scope)
        if refused:
            raise _http(
                403, "capability_not_permitted",
                f"capability not permitted for this scope: {', '.join(sorted(refused))}",
                refused=sorted(refused), permitted=sorted(allowed),
            )
        return allowed


def _clean(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


_SERVICE: Optional[WorkflowService] = None
_SERVICE_LOCK = threading.Lock()


def get_workflow_service() -> WorkflowService:
    global _SERVICE
    if _SERVICE is None:
        with _SERVICE_LOCK:
            if _SERVICE is None:
                _SERVICE = WorkflowService()
    return _SERVICE


def peek_workflow_service() -> Optional[WorkflowService]:
    """The already-wired service, or ``None`` - never constructs one (FIX-04)."""
    return _SERVICE


def set_workflow_service(service: Optional[WorkflowService]) -> None:
    global _SERVICE
    _SERVICE = service


def reset_workflow_service() -> None:
    global _SERVICE
    _SERVICE = None


# --------------------------------------------------------------------------------------
# Router
# --------------------------------------------------------------------------------------
router = APIRouter(
    prefix="/agent/workflows",
    tags=["R3 Workflows"],
    dependencies=[Depends(require_authenticated_caller)],
)


def _service() -> WorkflowService:
    return get_workflow_service()


#: Roles that may stand in for a human approval (mirrors the Canvas approval boundary).
_INTERACTIVE_ROLES = frozenset({"user", "owner", "admin", "admiral"})


def _is_interactive_principal(scope: ExecutionScope) -> bool:
    """FIX-02 P1: a Human Approval needs a *human* principal, not merely a user-ish role.

    A service credential / API key / bot may carry ``role="admin"`` and still is a machine;
    :func:`classify_principal` looks at the credential kind and auth source as well.
    """
    if not getattr(scope, "authenticated", False):
        return False
    return classify_principal(scope) == "user" and str(scope.role or "").lower() in _INTERACTIVE_ROLES


def _sse(payload: Dict[str, Any]) -> str:
    event = str(payload.get("event") or "workflow.started")
    run_id = str(payload.get("run_id") or "-")
    data = {key: value for key, value in payload.items() if key not in ("event", "run_id")}
    event_id = str(payload.get("event_id") or f"evt_{uuid.uuid4().hex[:16]}")
    try:
        frame = SSEEvent(
            run_id=run_id, event_id=event_id, event=event,  # type: ignore[arg-type]
            status=str(payload.get("status") or "running"), data=data,
        )
        body = frame.to_sse()
        # ``id:`` is what a browser sends back as Last-Event-ID on a reconnect (FIX-05).
        return f"id: {event_id}\n{body}"
    except Exception:  # noqa: BLE001 - unknown event names still reach the client
        body = {"run_id": run_id, "event_id": event_id, "status": payload.get("status"), **data}
        return f"id: {event_id}\nevent: {event}\ndata: {json.dumps(body, ensure_ascii=False, default=str)}\n\n"


@router.post("/plan")
async def plan_workflow(
    body: PlanRequestBody,
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """Route decision + plan without executing anything (fast path lives here)."""
    service = _service()
    context = None
    try:
        context = service.execution_context(scope, WorkflowRunRequest(context=dict(body.context or {})))
    except HTTPException:
        context = None
    # FIX-04: the planner prompt may only list capabilities this scope can execute.
    available = service.filter_capabilities(
        scope, list(body.available_capabilities or ()), context=context,
    ) if body.available_capabilities else []
    request = PlannerRequest(
        query=body.query,
        context=body.context,
        budget=body.budget,
        execution_mode=body.execution_mode,
        available_capabilities=tuple(available),
    )
    try:
        decision = await service.runtime.planner.aplan(request)
    except PlannerError as exc:
        raise _http(422, exc.code, str(exc)) from exc
    planner = service.runtime.planner
    return JSONResponse(
        status_code=200,
        content={
            **decision.explain(),
            "planner_source": planner.last_plan_source,
            "planner_error": planner.last_llm_error,
            "fast_path": {
                "model_calls": planner.model_calls,
                "skill_loads": planner.skill_loads,
                "graph_runs": service.runtime.graph_runs,
            },
        },
    )


@router.post("/runs")
async def create_run(
    body: RunRequestBody,
    scope: ExecutionScope = Depends(require_authenticated_caller),
):
    """Start a run; ``stream=true`` returns the nine ``workflow.*`` events as SSE."""
    service = _service()
    request = WorkflowRunRequest(**body.model_dump(exclude={"stream"}))
    context = service.execution_context(scope, request)
    # FIX-04: a run may only execute capabilities its scope holds; the request is filtered
    # (and refused when it names one it does not) before the planner ever sees it.
    if request.capabilities:
        request = request.model_copy(
            update={"capabilities": tuple(service.filter_capabilities(
                scope, list(request.capabilities), context=context,
            ))}
        )
    if not body.stream:
        try:
            result = await service.runtime.start(request, context)
        except WorkflowRuntimeError as exc:
            raise _http(exc.http_status, exc.code, exc.detail) from exc
        except ScopeViolation as exc:
            raise _http(403, exc.code, str(exc)) from exc
        status_code = 202 if result.status in ("awaiting_approval", "recovery_required") else 200
        return JSONResponse(status_code=status_code, content=result.model_dump(mode="json"))

    async def event_stream():
        queue: asyncio.Queue = asyncio.Queue()

        async def sink(event: Dict[str, Any]) -> None:
            await queue.put(event)

        async def runner() -> None:
            try:
                await service.runtime.start(request, context, emit=sink)
            except Exception as exc:  # noqa: BLE001 - report, never break the stream
                await queue.put(
                    {
                        "event": "workflow.failed", "run_id": request.run_id or "-",
                        "status": "failed", "error": {"code": type(exc).__name__, "message": str(exc)[:500]},
                    }
                )
            finally:
                await queue.put(None)

        task = asyncio.create_task(runner())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield _sse(item)
        finally:
            with contextlib.suppress(Exception):
                await task

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/runs/{run_id}")
async def get_run(
    run_id: str,
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    service = _service()
    checkpoint = service.authorize_run(run_id, scope)
    context = service.run_context(scope, checkpoint)
    try:
        payload = service.runtime.get(run_id, context=context)
    except ScopeViolation as exc:
        raise _http(404, "workflow_run_not_found", str(exc)) from exc
    return JSONResponse(status_code=200, content=payload)


@router.post("/runs/{run_id}/resume")
async def resume_run(
    run_id: str,
    body: ResumeBody,
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    service = _service()
    checkpoint = service.authorize_run(run_id, scope)
    context = service.run_context(scope, checkpoint)
    try:
        result = await service.runtime.resume(run_id, context, approval=body.approval)
    except ApprovalError as exc:
        raise _http(403, exc.code, str(exc)) from exc
    except ScopeViolation as exc:
        raise _http(404, "workflow_run_not_found", str(exc)) from exc
    except WorkflowRuntimeError as exc:
        raise _http(exc.http_status, exc.code, exc.detail) from exc
    return JSONResponse(status_code=200, content=result.model_dump(mode="json"))


@router.post("/runs/{run_id}/recovery")
async def resolve_recovery(
    run_id: str,
    body: RecoveryBody,
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """FIX-02: explicitly leave a ``recovery_required`` hold (an uncertain side effect).

    ``retry`` re-arms a side effect that may already have happened, so the decision is a
    **human** one (FIX-02 P1): a machine credential / API key / bot is refused even with an
    admin role.  ``abandon`` is equally human-only - both close an ambiguity a person owns.
    """
    service = _service()
    try:
        ensure_human_approver(scope)
    except ApprovalError as exc:
        raise _http(403, exc.code, str(exc)) from exc
    checkpoint = service.authorize_run(run_id, scope)
    context = service.run_context(scope, checkpoint)
    try:
        updated = await service.runtime.resolve_recovery(
            run_id, context, action=body.action, resolved_by=scope.owner_id,
        )
    except ScopeViolation as exc:
        raise _http(404, "workflow_run_not_found", str(exc)) from exc
    except WorkflowRuntimeError as exc:
        raise _http(exc.http_status, exc.code, exc.detail) from exc
    return JSONResponse(
        status_code=200,
        content={
            "run_id": run_id,
            "checkpoint": updated.public_view(),
            "next": (
                "POST /agent/workflows/runs/{run_id}/resume"
                if body.action == "retry" else "run is failed; no side effect was repeated"
            ),
        },
    )


@router.post("/runs/{run_id}/approve")
async def approve_run(
    run_id: str,
    body: ApproveBody,
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """Issue a one-time approval token bound to this run/step/arguments (FIX-06).

    The approver is the authenticated caller.  A machine principal (``service``/``tool``/
    ``system``) can never approve on a user's behalf, and a body that names a different
    approver is refused instead of silently trusted.
    """
    service = _service()
    if not _is_interactive_principal(scope):
        raise _http(
            403, "approval_requires_user_principal",
            f"principal={classify_principal(scope)} role={scope.role}",
        )
    checkpoint = service.authorize_run(run_id, scope)
    context = service.run_context(scope, checkpoint)
    try:
        token = await service.runtime.approve(
            run_id, context, approved_by=scope.owner_id, ttl_seconds=body.ttl_seconds,
            principal_kind=classify_principal(scope),
        )
    except ApprovalError as exc:
        raise _http(403, exc.code, str(exc)) from exc
    except ScopeViolation as exc:
        raise _http(404, "workflow_run_not_found", str(exc)) from exc
    except WorkflowRuntimeError as exc:
        raise _http(exc.http_status, exc.code, exc.detail) from exc
    return JSONResponse(
        status_code=200,
        content={
            "run_id": run_id,
            "approval": token.model_dump(mode="json"),
            "approved_by_source": "authenticated_scope",
            "next": "POST /agent/workflows/runs/{run_id}/resume with {\"approval\": <token>}",
        },
    )


@router.post("/runs/{run_id}/reject")
async def reject_run(
    run_id: str,
    body: RejectBody,
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """Refuse the pending approval gate - a decision, not a cancellation (FIX-05).

    Only a human principal may answer a gate (the same rule as ``/approve``).  The pending
    step is recorded as failed with ``approval_rejected``, nothing executes, the gate is
    cleared and the run ends ``failed`` with that code.  ``cancel`` remains the way to stop
    a run for any other reason (they are different decisions and map to different client
    states).  ``202`` + ``{accepted: true}`` matches the ``r3-wf/v1`` approval submission
    contract; the outcome is also published on the run stream.
    """
    service = _service()
    if not _is_interactive_principal(scope):
        raise _http(
            403, "approval_requires_user_principal",
            f"principal={classify_principal(scope)} role={scope.role}",
        )
    checkpoint = service.authorize_run(run_id, scope)
    context = service.run_context(scope, checkpoint)
    try:
        updated = await service.runtime.reject(
            run_id, context,
            approval_id=body.approval_id,
            rejected_by=scope.owner_id,
            reason=(body.reason or body.note or "approval_rejected"),
        )
    except ApprovalError as exc:
        raise _http(403, exc.code, str(exc)) from exc
    except ScopeViolation as exc:
        raise _http(404, "workflow_run_not_found", str(exc)) from exc
    except WorkflowRuntimeError as exc:
        raise _http(exc.http_status, exc.code, exc.detail) from exc
    rejection = (updated.metadata or {}).get("rejection") or {}
    return JSONResponse(
        status_code=202,
        content={
            "run_id": run_id,
            "approval_id": checkpoint.pending_approval_id,
            "accepted": True,
            "status": updated.status,
            "code": "approval_rejected",
            "step_id": rejection.get("step_id"),
            "checkpoint": updated.public_view(),
        },
    )


@router.get("/runs/{run_id}/events")
async def replay_run_events(
    run_id: str,
    request: Request,
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
    after: Optional[str] = Query(default=None, description="same meaning as Last-Event-ID"),
    wait_seconds: float = Query(default=600.0, ge=1.0, le=1800.0),
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> Response:
    """Replay a run's workflow events from ``Last-Event-ID``, then follow it live (FIX-05).

    The client that lost its stream reconnects here with the last ``id:`` it saw; the
    endpoint answers with every later event (``id:`` + monotonic ``seq``) and keeps the
    connection open with heartbeats while the run is alive.  ``410 event_replay_expired``
    means this process cannot serve that position (restart/eviction) - the client then
    falls back to the run snapshot instead of inventing a history.  A run of another
    tenant answers ``404`` exactly like a missing run.
    """
    service = _service()
    checkpoint = service.authorize_run(run_id, scope)
    service.run_context(scope, checkpoint)
    journal = service.runtime.events
    since = last_event_id or after
    try:
        backlog = journal.since(run_id, since)
    except EventReplayExpired as exc:
        raise _http(
            410, "event_replay_expired", str(exc),
            snapshot=f"/agent/workflows/runs/{run_id}",
        ) from exc

    async def event_stream():
        queue, unsubscribe = journal.subscribe(run_id)
        try:
            for entry in backlog:
                yield entry.to_sse()
                if entry.terminal:
                    return
            deadline = asyncio.get_event_loop().time() + float(wait_seconds)
            while True:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    # Stop following; the client keeps its snapshot and can poll GET /runs.
                    yield ": heartbeat\n\n"
                    return
                try:
                    entry = await asyncio.wait_for(queue.get(), timeout=min(15.0, remaining))
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
                    stored = _load_run_checkpoint(service.runtime.store, run_id)
                    if stored is not None and stored.is_terminal:
                        # The run ended without a terminal event reaching the journal -
                        # say so instead of holding the connection open forever.
                        last = journal.last(run_id)
                        if last is None or not last.terminal:
                            return
                    continue
                yield entry.to_sse()
                if entry.terminal:
                    return
        finally:
            unsubscribe()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/runs/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    service = _service()
    checkpoint = service.authorize_run(run_id, scope)
    context = service.run_context(scope, checkpoint)
    try:
        updated = await service.runtime.cancel(run_id, context)
    except ScopeViolation as exc:
        raise _http(404, "workflow_run_not_found", str(exc)) from exc
    except WorkflowRuntimeError as exc:
        raise _http(exc.http_status, exc.code, exc.detail) from exc
    return JSONResponse(status_code=200, content={"run_id": run_id, "checkpoint": updated.public_view()})


@router.get("/tools")
async def list_tools(
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """The tools and capabilities **this caller** may use (FIX-04).

    The registry is never listed raw: another tenant's MCP server, another owner's
    integration and a service this credential cannot use are all absent, and a scope that
    cannot be verified gets an empty catalogue with an explicit refusal instead.
    """
    service = _service()
    runtime = service.runtime
    context = None
    try:
        context = service.execution_context(scope, WorkflowRunRequest(context={}))
    except HTTPException:
        raise _http(403, "execution_scope_unavailable", "the caller scope could not be verified")
    catalogue = service.scoped_catalogue(scope, context=context)
    mcp_view = runtime.mcp.describe(context) if runtime.mcp is not None else {"servers": []}
    index = service.capability_index()
    return JSONResponse(
        status_code=200,
        content={
            "registry": index.registry_summary(context, scope=scope),
            "tools": catalogue["tools"],
            "capabilities": catalogue["capabilities"],
            "scope": catalogue["scope"],
            "office_capabilities": list(runtime.office.capabilities) if runtime.office is not None else [],
            # FIX-08: a capability the runtime cannot serve is reported as unavailable
            # instead of being silently answered by a stand-in implementation.
            "office_availability": service.office_availability(),
            # FIX-07/FIX-04: only servers this caller may see are described, endpoints masked.
            "mcp": mcp_view,
        },
    )


@router.get("/skills")
async def list_skills(
    query: Optional[str] = Query(default=None),
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    service = _service()
    runtime = service.runtime
    summaries = runtime.skills.discover_skills(query=query) if runtime.skills is not None else []
    return JSONResponse(
        status_code=200,
        content={
            "skills": [summary.model_dump(mode="json") for summary in summaries],
            "loaded": runtime.skills.loaded_skill_count() if runtime.skills is not None else 0,
        },
    )


@router.post("/mcp/servers")
async def register_mcp_server(
    body: MCPServerBody,
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """Register (and optionally connect) an MCP server — administrator only (FIX-07)."""
    _require_mcp_admin(scope)
    service = _service()
    runtime = service.runtime
    if runtime.mcp is None:
        raise _http(503, "mcp_unavailable", "MCP manager is not configured")
    try:
        config = MCPServerConfig(
            server_id=body.server_id,
            transport=body.transport,
            command_or_url=body.command_or_url,
            allowed_tools=tuple(body.allowed_tools),
            timeout_seconds=body.timeout_seconds,
            max_retries=body.max_retries,
            credential_ref=body.credential_ref,
            description=body.description,
            # The server belongs to the registering administrator's scope unless shared.
            tenant_id=None if body.shared else scope.tenant_id,
            owner_id=None if body.shared else scope.owner_id,
            service_id=None if body.shared else (scope.service_id or None),
            shared=body.shared,
            tool_policies=dict(body.tool_policies),
            policy_mode=body.policy_mode,
            allowed_hosts=tuple(body.allowed_hosts),
            command_allowlist=tuple(body.command_allowlist),
            allow_private_network=body.allow_private_network,
            resource_roots=tuple(body.resource_roots),
            working_dir=body.working_dir,
        )
        runtime.mcp.register_server(config)
    except MCPRegistrationError as exc:
        raise _http(409, "mcp_server_exists", str(exc)) from exc
    except MCPConfigError as exc:
        raise _http(400, "mcp_config_invalid", str(exc)) from exc
    except (ValueError, TypeError) as exc:
        raise _http(400, "mcp_config_invalid", str(exc)) from exc

    report: Dict[str, Any] = {
        "server_id": config.server_id,
        "state": runtime.mcp.state(config.server_id).value,
        "policy_mode": config.policy_mode,
        "access": config.access.as_dict(),
    }
    if body.connect:
        try:
            await runtime.mcp.connect(config.server_id)
            discovery = await runtime.mcp.discover_tools(config.server_id)
            report.update(
                {
                    "state": runtime.mcp.state(config.server_id).value,
                    "registered_tools": list(discovery.registered),
                    "blocked_tools": list(discovery.blocked),
                    "reasons": dict(discovery.reasons),
                }
            )
        except (MCPError, MCPTransportError) as exc:
            report.update({"state": runtime.mcp.state(config.server_id).value, "error": str(exc)})
            return JSONResponse(status_code=202, content=report)
    return JSONResponse(status_code=201, content=report)


@router.get("/mcp/servers")
async def list_mcp_servers(
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """List the servers visible to this caller (their own + shared), endpoints masked."""
    service = _service()
    runtime = service.runtime
    if runtime.mcp is None:
        return JSONResponse(status_code=200, content={"servers": []})
    try:
        context = service.execution_context(scope, WorkflowRunRequest(context={}))
    except HTTPException:
        context = None
    return JSONResponse(status_code=200, content=runtime.mcp.describe(context))


@router.delete("/mcp/servers/{server_id}")
async def delete_mcp_server(
    server_id: str,
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """Remove a server and close its transport — administrator only (FIX-07).

    WP-10 / QP-12: the administrator role alone is not enough to remove *any* server.  The
    target must be one this caller can see (tenant + owner + service scope, or shared), so
    an administrator of one owner cannot delete another owner's registration.  A server
    outside the caller's scope answers 404 ``mcp_server_not_found`` — the same answer as a
    server that does not exist, so the endpoint cannot be used to probe for it.
    """
    _require_mcp_admin(scope)
    service = _service()
    runtime = service.runtime
    if runtime.mcp is None:
        raise _http(503, "mcp_unavailable", "MCP manager is not configured")
    context = service.execution_context(scope, WorkflowRunRequest(context={}))
    if server_id not in runtime.mcp.accessible_servers(context):
        raise _http(404, "mcp_server_not_found", server_id)
    await runtime.mcp.close(server_id)
    specs = [
        spec.qualified_name for spec in (runtime.registry.list_specs() if runtime.registry else [])
        if spec.qualified_name.startswith(f"mcp.{server_id}.")
    ]
    if runtime.registry is not None:
        for name in specs:
            runtime.registry.unregister(name)
    runtime.mcp.unregister_server(server_id)
    return JSONResponse(status_code=200, content={"server_id": server_id, "removed_tools": specs})
