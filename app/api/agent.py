"""Agent Execution and Tracing REST API Endpoints."""
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from typing import Any, List, Literal, Mapping, Optional
from starlette.concurrency import run_in_threadpool
from app.adapters.document import document_adapter
from app.api.conversations import resolve_run_binding
from app.core.auth import (
    current_execution_scope,
    current_run_conversation_id,
    require_authenticated_caller,
)
from app.runtime.event_bus import EventReplayExpiredError
from app.core.session_attachments import ATTACHMENT_RUN_PREFIX, attachments_enabled, is_session_attachment
from app.runtime.runner import runner, DocumentReferenceError, SOURCE_RUN_PREFIX
from app.gateway.client import gateway_client, gateway_for_service
from app.schemas.agent import AgentRunRequest, AgentRunResponse, ClarificationReplyRequest, QueueEnqueueRequest
from app.tracing.store import get_trajectory_logger
import hashlib
import json
import re
import time
import logging

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent", tags=["Agent"])

_SERVER_FEEDBACK_REWARD = {
    "thumbs_up": 1.0,
    "thumbs_down": -1.0,
}


class RunFeedbackRequest(BaseModel):
    feedback_type: Literal["thumbs_up", "thumbs_down", "delayed_eval"]
    reward_signal: Optional[float] = Field(default=None, ge=-1.0, le=1.0)
    decision_id: Optional[str] = None
    trajectory_id: Optional[str] = None


class RunApprovalRequest(BaseModel):
    """A2-03: Authenticated human approval / denial payload for paused agent runs."""

    decision: Literal["approve", "deny"] = "approve"
    approval_token: Optional[Any] = None
    approval_tokens: Optional[dict[str, Any]] = None
    tool_name: Optional[str] = None
    expected_approval_id: Optional[str] = None
    expected_args_hash: Optional[str] = None
    expected_contract_revision: Optional[str] = None
    expected_target_revision: Optional[int] = None
    reason: Optional[str] = None


class RunSteeringRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=8000)


def require_run_session(session, request: Request) -> None:
    state = session.state
    if (state.sources or any(is_session_attachment(ref) for ref in state.context_refs)) and (
        not state.conversation_id or request.query_params.get("conversation_id") != state.conversation_id
    ):
        raise HTTPException(404, "SESSION_NOT_FOUND")


def require_attachment_telemetry_session(run_id: str, request: Request) -> None:
    if run_id.startswith((ATTACHMENT_RUN_PREFIX, SOURCE_RUN_PREFIX)):
        session = runner.get_session(run_id)
        if session is None:
            raise HTTPException(404, "SESSION_NOT_FOUND")
        require_run_session(session, request)

def _pin_error(code, message: str, **context):
    from app.workspace.contracts import ERROR_STATUS, WorkspaceError

    error = WorkspaceError(code=code, message=message, context=context)
    return HTTPException(ERROR_STATUS[error.code], error.model_dump(mode="json"))


def _validate_reference_pins(req: AgentRunRequest, scope) -> None:
    """WO-B01-S02 U2.2 (Contract Lock §5): refuse a pin before the run, never read around it."""
    from app.knowledge.references import is_workspace_reference_id
    from app.workspace.contracts import WorkspaceErrorCode
    from app.workspace.manager import WorkspaceFailure

    seen: dict = {}
    for pin in req.reference_pins:
        if pin.id in seen and seen[pin.id] != pin.revision:
            raise _pin_error(WorkspaceErrorCode.INVALID_REQUEST, "the same reference is pinned twice",
                             reason="conflicting_pins", id=pin.id)
        seen[pin.id] = pin.revision
        if pin.id not in req.context_refs:
            raise _pin_error(WorkspaceErrorCode.INVALID_REQUEST, "a pin must name a reference of this run",
                             reason="pin_without_reference", id=pin.id)
    for pin_id, revision in seen.items():
        if is_session_attachment(pin_id):
            if revision != 1:  # attachments are immutable: one upload, one revision
                raise _pin_error(WorkspaceErrorCode.REVISION_CONFLICT, "attachments have a single revision",
                                 file_id=pin_id, expected_revision=revision, current_revision=1)
            continue
        if not is_workspace_reference_id(pin_id) or not (req.workspace_id or "").strip():
            raise _pin_error(WorkspaceErrorCode.FILE_NOT_FOUND, "pinned reference is not in this scope", file_id=pin_id)
        from app.workspace.runtime import get_runtime

        try:
            identity = get_runtime().manager.get_file_metadata(req.workspace_id, pin_id, scope)
        except WorkspaceFailure as exc:
            if exc.error.code in (WorkspaceErrorCode.FILE_NOT_FOUND, WorkspaceErrorCode.FORBIDDEN,
                                  WorkspaceErrorCode.WORKSPACE_NOT_FOUND):
                raise _pin_error(WorkspaceErrorCode.FILE_NOT_FOUND, "pinned reference is not in this scope",
                                 file_id=pin_id) from exc
            raise HTTPException(exc.status_code, exc.error.model_dump(mode="json")) from exc
        if int(identity.revision) != revision:
            raise _pin_error(WorkspaceErrorCode.REVISION_CONFLICT, "the file changed after it was selected",
                             file_id=pin_id, expected_revision=revision, current_revision=int(identity.revision))


async def _apply_conversation_sync(req: AgentRunRequest, scope) -> Optional[JSONResponse]:
    """WO-R34 WP-01: store the new turn in the server archive (idempotent) before the run starts.

    A conflict or a missing history is answered with 409 and nothing is run; an exact retry of a
    turn that already has a stored reply returns that reply instead of generating it again.
    """

    if req.sync is None:
        return None
    from app.runtime import conversation_archive as ca
    from app.runtime.conversation_state import scope_key

    if not ca.sync_enabled():
        raise HTTPException(409, {"code": "sync_disabled"})
    key = scope_key(scope.tenant_id, scope.owner_id, scope.service_id, (req.conversation_id or "").strip() or None)
    if key is None:
        raise HTTPException(422, "sync_conversation_required")
    store = ca.archive()
    sync = req.sync.model_dump()
    try:
        payload = req.model_dump(mode='json', exclude={'sync', 'history', 'stream'})
        payload['assistant_message_id'] = req.sync.assistant_message_id
        request_hash = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                                 separators=(',', ':')).encode('utf-8')).hexdigest()
        result = await run_in_threadpool(store.sync_turn, key, sync, req.message, request_hash=request_hash)
    except ca.SyncError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    if req.sync.migration_complete:
        await run_in_threadpool(store.mark_migration_complete, key)
    assistant = result.get("assistant")
    if result["replayed"] and assistant and assistant.get("status") == "complete":
        return JSONResponse({"replayed": True, "conversation": {"user_message_id": result["message_id"],
                             "branch_id": result["branch_id"], **{k: assistant[k] for k in ("message_id", "server_seq")}},
                             "answer": assistant["content"]})
    if result['replayed']:
        if result.get('run_id'):
            return JSONResponse({'replayed': True, 'run_id': result['run_id'], 'status': 'existing_run'}, status_code=202)
        # A process may have ended after dispatch, before the run ID was recorded.
        raise HTTPException(409, {'code': 'execution_outcome_unknown', 'message_id': result['message_id']})
    req._archive_ref = {"key": list(key), "branch_id": result["branch_id"], "message_id": result["message_id"],
                        "assistant_message_id": req.sync.assistant_message_id}
    return None


async def _bind_conversation_execution(req: AgentRunRequest, run_id: str) -> None:
    ref = req._archive_ref
    if ref is not None:
        from app.runtime import conversation_archive as ca

        await run_in_threadpool(ca.archive().bind_execution, ref['key'], ref['branch_id'], ref['message_id'], run_id)


MAX_HISTORY_TRANSPORT_BYTES = 512 * 1024  # DoS transport ceiling; semantic windowing uses provider context budget



_STATUS_CONTRACT_KEYS = ("model_label", "reasoning_effort", "context_tokens", "max_output_tokens", "version", "revision")


@router.get("/status")
async def agent_execution_status(request: Request):
    """WO-B01-INT04-HF02-R1 C2: agent-execution readiness for the caller's service.

    Read-only; it executes nothing. Three verdicts are kept apart:
    * ``health`` — this AGCore process answered.
    * ``model`` — the model runtime's own verdict, via ``get_route_status()``. That is the Server
      Gateway ``/internal/{route}/status``, or the Desktop Provider Adapter ``/ready`` + ``/limits``.
    * ``agent`` — AGCore's verdict: the caller's route is configured and its model is ready.
    The top level keeps the existing ``/status`` schema (``ready``, ``model_label``,
    ``reasoning_available``, ``reasoning_effort``) that the shared frontend reads.
    """
    scope = require_authenticated_caller(request)
    client = gateway_for_service(scope.service_id, gateway_client)
    route = (client.route or "").strip()
    data: dict = {}
    if not route:
        model = {"ready": False, "reason": "gateway_route_not_configured"}
    else:
        status = await client.get_route_status(route)
        if status.get("ok"):
            data = status.get("data") or {}
            model_ready = data.get("ready") is True
            model = {"ready": model_ready, "reason": None if model_ready else (data.get("reason") or "model_not_ready")}
            if data.get("readiness_source"):
                model["source"] = data["readiness_source"]
        else:
            code = int(status.get("status_code") or 503)
            model = {"ready": False, "reason": "model_runtime_unavailable" if code >= 500 else "model_runtime_rejected",
                     "status_code": code}
    agent = {"ready": model["ready"], "reason": None if model["ready"] else model["reason"]}
    payload = {
        "ready": agent["ready"],
        "reason": agent["reason"],
        "route": route or None,
        **{key: data.get(key) for key in _STATUS_CONTRACT_KEYS},
        "checks": {
            "health": {"ok": True, "gateway_connected": not client.mock_mode},
            "model": model,
            "agent": agent,
        },
    }
    if isinstance(data.get("reasoning_available"), bool):
        payload["reasoning_available"] = data["reasoning_available"]
    return payload


@router.post("/runs")
async def create_agent_run(req: AgentRunRequest, request: Request):
    """Initiates an agent run session with verified Caller ExecutionScope (FIX-201 / FIX-202)."""
    scope = require_authenticated_caller(request)
    service_id = scope.service_id
    owner = scope.owner_id
    if any(m.get('role') not in ('user', 'assistant') or set(m) - {'role', 'content'} for m in req.history):
        raise HTTPException(422, 'invalid_task_history')
    if len(json.dumps(req.history, ensure_ascii=False).encode()) > MAX_HISTORY_TRANSPORT_BYTES:
        raise HTTPException(413, 'history_transport_limit_exceeded')

    if req.conversation_id or req.bind_workspace:
        req = await run_in_threadpool(resolve_run_binding, req, scope)
    replay = await _apply_conversation_sync(req, scope)
    if replay is not None:
        return replay
    explicit_attachments = [ref.id for ref in req.source_refs if ref.kind == "session_attachment"]
    if any(not is_session_attachment(ref) for ref in explicit_attachments):
        raise HTTPException(422, "invalid_attachment_reference")
    if req.source_refs:
        if not req.bind_workspace or not req.conversation_id:
            raise HTTPException(422, "source_conversation_required")
        if any(ref.kind == "workspace_file" for ref in req.source_refs) and not req.workspace_id:
            raise HTTPException(422, "source_workspace_required")
        req = req.model_copy(update={
            "context_refs": list(dict.fromkeys([*req.context_refs, *explicit_attachments])),
        })
    workspace_active = bool((req.workspace_id or "").strip())
    managed_attachments = [ref for ref in req.context_refs if is_session_attachment(ref)]
    if managed_attachments:
        if not attachments_enabled(service_id):
            raise HTTPException(403, "session_attachments_disabled")
        if not req.bind_workspace or not req.conversation_id:
            raise HTTPException(422, "attachment_conversation_required")
        if req.session_id is not None and req.session_id != req.conversation_id:
            raise HTTPException(409, "attachment_conversation_conflict")
        # WO-B01-S02 U2.1: a detached or deleted attachment is refused before the run starts, so
        # no tool of this run can be authorised for it (the dispatcher admits only run refs).
        from app.core.attachment_registry import registry as attachment_registry
        from app.workspace.contracts import ERROR_STATUS, WorkspaceError, WorkspaceErrorCode

        refused = await run_in_threadpool(
            attachment_registry().readable_ids, scope, req.conversation_id, managed_attachments
        )
        if refused:
            error = WorkspaceError(
                code=WorkspaceErrorCode.STALE_REFERENCE,
                message="attachment is not readable in this conversation",
                context={"reason": "attachment_revoked", "attachments": refused},
            )
            raise HTTPException(ERROR_STATUS[error.code], error.model_dump(mode="json"))
        req = req.model_copy(update={"session_id": req.conversation_id})
    # WO-R36-PRE-FINAL: Single Entry -> AgentRunner + Autonomous Harness (zero execution_mode authority split).
    if workspace_active:
        # Keep the Workspace executor and admit only conversation-scoped attachments and the
        # Workspace files the client selected for this turn (WO-R21-ADD-01).
        from app.knowledge.references import is_workspace_reference_id

        admitted = managed_attachments + [
            ref for ref in req.context_refs if is_workspace_reference_id(ref)
        ]
        req = req.model_copy(update={"context_refs": list(dict.fromkeys(admitted)), "analysis_refs": []})
    # HOTFIX-08B compatibility: an explicit ``source_refs`` declaration is the same request as
    # carrying those ids in ``context_refs``, which is the unified reference channel R2.1
    # resolves (workspace ids are verified against the binding, attachments against the
    # conversation).  Without this bridge an 08B client would be silently ignored.
    if req.source_refs:
        declared = [ref.id for ref in req.source_refs if getattr(ref, "id", None)]
        req = req.model_copy(update={"context_refs": list(dict.fromkeys([*req.context_refs, *declared]))})
    if req.reference_pins:
        await run_in_threadpool(_validate_reference_pins, req, scope)
    # WO-R36-PRE STEP 1 (FIX-04): Always construct the shared OmniRuntimeBridge so Product API
    # runs receive the identical OmniToolRuntime (exclusive_definitions=True), Skills, Rules,
    # Hooks, ApprovalAuthority, ExecutionLedger, and AGTools/MCP discovery.
    from app.workflow.omni import get_omni_bridge

    from app.core.runtime_config import ProviderContractUnavailableError
    from app.runtime.runner import HarnessInitializationError
    from app.library.workflows import WorkflowInputError

    try:
        # CLOSE-03 A4 (U04): run initialization reads the Workspace control plane and SQLite; it runs in the
        # thread pool so it never blocks the event loop (other streams, heartbeats, first SSE of other runs).
        try:
            bridge = await run_in_threadpool(get_omni_bridge, create=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("run_initialization_failed stage=omni_bridge", exc_info=True)
            raise HarnessInitializationError("omni_bridge_error") from exc
        if bridge is None:
            raise HarnessInitializationError("omni_bridge_unavailable")
        try:
            shared_services = await run_in_threadpool(bridge.shared_services, req, scope)
        except WorkflowInputError as exc:
            raise HTTPException(422, detail={"code": exc.code}) from exc
        except Exception as exc:  # noqa: BLE001
            logger.warning("run_initialization_failed stage=shared_services", exc_info=True)
            raise HarnessInitializationError("shared_services_error") from exc
        if shared_services is None or getattr(shared_services, "tool_runtime", None) is None:
            raise HarnessInitializationError("omni_tool_runtime_unavailable")
        try:
            await bridge.dispatch_session_start(req, scope)
        except RuntimeError as exc:
            raise HarnessInitializationError("session_start_hook_blocked") from exc
        await shared_services.prepare()
        session = await runner.create_run(
            req, service_id=service_id, owner_id=owner, caller_scope=scope,
            shared_services=shared_services,
            required_artifacts=[item.model_dump() for item in req.required_artifacts],
        )
    except HarnessInitializationError as exc:
        raise HTTPException(
            503,
            detail={"code": "harness_initialization_failed", "message": str(exc)},
        ) from exc
    except DocumentReferenceError as exc:
        # WO-B01-S02 U2.4 (Contract Lock §7.3): canonical WorkspaceError, status = ERROR_STATUS.
        from app.runtime.runner import canonical_reference_error

        error = canonical_reference_error(exc)
        raise HTTPException(status_code=error.http_status, detail=error.model_dump(mode="json")) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except ProviderContractUnavailableError as exc:
        raise HTTPException(status_code=503, detail=exc.code) from exc
    except RuntimeError as exc:
        if str(exc) == "active_run_limit_exceeded":
            raise HTTPException(status_code=429, detail="active_run_limit_exceeded") from exc
        raise
    await _bind_conversation_execution(req, session.state.run_id)
    await runner.start_run(session)
    
    if req.stream:
        return StreamingResponse(
            runner.stream_events(session.state.run_id),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )
        
    return JSONResponse(
        status_code=202,
        content={
            "run_id": session.state.run_id,
            "agent_id": req.agent_id,
            "session_id": session.state.session_id,
            "status": session.state.status,
            "created_at": session.created_at,
        },
    )

@router.get("/runs/{run_id}", response_model=AgentRunResponse)
async def get_agent_run(run_id: str, request: Request):
    """Retrieves current run status, final answer, and execution traces."""
    scope = require_authenticated_caller(request)
    session, lookup_err = runner.lookup_session(
        run_id,
        owner_id=scope.owner_id,
        service_id=scope.service_id,
        tenant_id=scope.tenant_id,
        is_admin=scope.is_admin,
        caller_scope=scope,
    )
    if lookup_err == "SESSION_EXPIRED":
        return JSONResponse(status_code=410, content={"error_code": "SESSION_EXPIRED", "detail": "Session has expired."})
    if not session:
        raise HTTPException(status_code=404, detail="SESSION_NOT_FOUND")
        
    require_run_session(session, request)
    state = session.state
    status = state.status
    # The graph terminates before the runner runs verify_actual_delivery(), records approval pause
    # revisions, persists the reply, and publishes the terminal/pause event; never expose
    # completed/partial/awaiting_approval before the event bus has published that transition.
    if status in ("completed", "partial") and not session.event_bus.is_finalized:
        status = "running"
    elif status == "awaiting_approval" and getattr(session.event_bus, "_paused_seq", None) is None:
        status = "running"
    coverage = state.evidence.for_report() if state.evidence is not None else None
    learning_candidates = []
    learning_pending = False
    if state.delegate is not None and state.workspace_id is not None:
        from app.library.learning import LearningError, get_skill_learning

        learning_pending = session.event_bus.is_finalized and not session.terminal.is_set()
        service = get_skill_learning()
        for item in service.list(state.workspace_id, scope.owner_id):
            if item.get("policy") != "s05" or item.get("run_id") != state.run_id:
                continue
            try:
                proposal = service.get_scoped(item["proposal_id"], scope, workspace_id=state.workspace_id)
            except LearningError:
                continue
            learning_candidates.append({key: proposal[key] for key in ("proposal_id", "kind", "status", "revision")})
    return AgentRunResponse(
        run_id=state.run_id,
        root_run_id=state.root_run_id,
        parent_run_id=state.parent_run_id,
        children=list(session.children.values()),
        workflow_status=state.shared_context.get("workflow_status"),
        learning_candidates=learning_candidates,
        learning_pending=learning_pending,
        agent_id="general-agent",
        session_id=state.session_id,
        status=status,
        canonical_outcome=runner.canonical_outcome(state),
        termination_reason=state.termination_reason,
        pending_clarification=state.pending_clarification,
        pending_approval=(dict(session.pending_approval_payload) if status == "awaiting_approval" and session.pending_approval_payload else None),
        approval_decisions=[dict(item) for item in getattr(session, "approval_decisions", [])],
        format_verification=state.format_verification,
        answer=state.final_answer if status != "running" or state.archive_ref is None else None,
        model_label=state.model_label if status in ("completed", "partial") else None,
        sources=_sources_from_references(state),
        traces=state.traces,
        usage={
            **state.usage,
            "steps": state.step_count,
            "tool_calls": state.tool_call_count,
            "duration_seconds": round(session.finished_at - session.created_at, 2) if session.finished_at else None,
        },
        created_at=session.created_at,
        finished_at=session.finished_at,
        error=state.error,
        requested_refs=state.references.requested_citation_refs if state.references is not None else [],
        available_refs=state.references.available_citation_refs if state.references is not None else [],
        unresolved_refs=[item.model_dump(mode="json") for item in state.references.unresolved] if state.references else [],
        missing_references=coverage.get("missing_references", []) if coverage else [],
        partial_reasons={
            **(coverage.get("reasons", {}) if coverage else {}),
            **state.verification_partial_reasons,
            **({"output_format_mismatch": "; ".join(state.format_verification.get("errors") or [])}
               if state.format_verification and not state.format_verification.get("ok") else {}),
            # WO-R3.1 WO-03: runtime claim checks surface as partial reasons.
            **{check["code"]: "the answer claimed a result this run did not verify" for check in state.claim_checks},
        },
        evidence_coverage=coverage,
        synthesis_budget=(coverage.get("budget") if coverage else None),
        model_usage=(state.context_report or {}).get("model_usage", []),
        document_coverage=state.document_coverage.report(),
        task_state=state.task_state,
    )


def _sources_from_references(state: Any) -> List[Any]:
    """Project the unified references onto the 08B ``sources`` list (one contract, two views)."""
    from app.schemas.agent import SourceResult

    resolution = getattr(state, "references", None)
    if resolution is None:
        return list(getattr(state, "sources", []) or [])
    projected: List[Any] = []
    # FIX-05: R2.1 names the field ``requested_refs``; reading a non-existent ``requested``
    # made every 08B client see an empty ``sources`` list after the integration merge.
    requested = list(
        getattr(resolution, "requested_refs", None)
        or getattr(resolution, "requested", None)
        or ()
    )
    for reference in requested:
        available = str(getattr(reference, "availability", "")) == "available"
        projected.append(SourceResult(
            kind=str(getattr(getattr(reference, "source_type", ""), "value", reference.source_type)),
            id=str(reference.document_id),
            title=str(reference.name or reference.document_id),
            status="available" if available else "missing",
            reason=None if available else str(getattr(reference, "availability", "missing")),
        ))
    return projected

def _declared_source_view(sources: Any) -> List[Any]:
    """Project declared workflow sources onto the agent ``sources`` contract (FIX-05).

    The workflow keeps a declaration exactly as the client sent it; the agent schema is the
    08B source view, so the declaration is projected field by field instead of being passed
    through raw (a declaration may use ``source_type``/``name`` or carry no ``status``).
    Nothing is invented: a source is ``available`` unless the declaration said otherwise --
    what the run actually covered is reported by ``evidence_coverage``.
    """
    from app.schemas.agent import SourceResult

    projected: List[Any] = []
    for item in sources or ():
        if isinstance(item, SourceResult):
            projected.append(item)
            continue
        if not isinstance(item, Mapping):
            continue
        raw_kind = str(item.get("kind") or item.get("source_type") or "workspace_file").strip().lower()
        kind = "session_attachment" if raw_kind in ("session_attachment", "attachment") else "workspace_file"
        identifier = str(item.get("id") or item.get("file_id") or item.get("document_id") or "")
        status = "missing" if str(item.get("status") or "").lower() == "missing" else "available"
        projected.append(SourceResult.model_construct(
            kind=kind,
            id=identifier,
            title=str(item.get("title") or item.get("name") or identifier),
            status=status,
            reason=item.get("reason"),
        ))
    return projected


@router.get("/runs/{run_id}/events")
async def get_agent_events(run_id: str, request: Request):
    """Streams SSE events for a specific run with Last-Event-ID replay and HTTP 410 expiration."""
    scope = require_authenticated_caller(request)
    session, lookup_err = runner.lookup_session(
        run_id,
        owner_id=scope.owner_id,
        service_id=scope.service_id,
        tenant_id=scope.tenant_id,
        is_admin=scope.is_admin,
        caller_scope=scope,
    )
    if lookup_err == "SESSION_EXPIRED":
        return JSONResponse(status_code=410, content={"error_code": "SESSION_EXPIRED", "detail": "Session has expired."})
    if not session:
        raise HTTPException(status_code=404, detail="SESSION_NOT_FOUND")

    require_run_session(session, request)
    last_event_id = request.headers.get("Last-Event-ID") or request.query_params.get("last_event_id")
    # HF-05: Atomically validate cursor + snapshot replay + register subscriber BEFORE StreamingResponse!
    try:
        stream_gen = runner.open_event_stream(run_id, last_event_id=last_event_id)
    except EventReplayExpiredError:
        return JSONResponse(
            status_code=410,
            content={"error_code": "event_replay_expired", "detail": "Requested event cursor is no longer retained."},
        )
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid_event_cursor")

    return StreamingResponse(
        stream_gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )

@router.post("/runs/{run_id}/approval/renew")
async def renew_agent_run_approval(run_id: str, request: Request):
    """CLOSE-02 A3-b (PO D4): ask for a new approval card after the previous one expired.

    The call is re-validated and parked again with a new approval id and TTL; nothing executes here.
    """
    from app.workflow.safety import classify_principal

    scope = require_authenticated_caller(request)
    if classify_principal(scope) != "user":
        raise HTTPException(status_code=403, detail="approval_requires_user_principal")
    from app.runtime.runner import NOT_RESUMABLE_MESSAGE, NOT_RESUMABLE_REASON

    session = runner.get_session(run_id)
    if session is None:
        # ADDENDUM 01 AD-5 A3-b: the paused checkpoint did not survive (e.g. app restart). Nothing is
        # executed or revealed; the client shows "start a new request" and keeps the turn as needs_input.
        return JSONResponse(status_code=410, content={
            "run_id": run_id, "status": "needs_input", "reason": NOT_RESUMABLE_REASON,
            "message": NOT_RESUMABLE_MESSAGE, "pending_approval": None})
    require_run_session(session, request)
    try:
        updated = await runner.renew_approval(run_id, scope)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse(status_code=200, content={
        "run_id": run_id, "status": updated.state.status,
        "pending_approval": updated.pending_approval_payload,
        "stream_url": f"/api/v1/agent/runs/{run_id}/events",
        **({"reason": NOT_RESUMABLE_REASON, "message": NOT_RESUMABLE_MESSAGE}
           if updated.state.termination_reason == NOT_RESUMABLE_REASON else {}),
    })


@router.post("/runs/{run_id}/approve")
async def approve_agent_run(run_id: str, body: RunApprovalRequest, request: Request):
    """A2-03: Authenticated human approval / denial endpoint for paused agent runs.

    Returns JSON with the updated run status and SSE ``stream_url`` so clients
    can resubscribe/replay on the exact same ``run_id``.
    """
    from app.workflow.safety import ApprovalError, classify_principal

    scope = require_authenticated_caller(request)
    if classify_principal(scope) != "user":
        raise HTTPException(status_code=403, detail="approval_requires_user_principal")
    session = runner.get_session(run_id)
    if session is None:
        raise HTTPException(status_code=404, detail="SESSION_NOT_FOUND")
    require_run_session(session, request)

    if body.decision == "deny":
        try:
            updated = await runner.deny_approval(
                run_id, caller_scope=scope, reason=body.reason, expected_approval_id=body.expected_approval_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return JSONResponse(
            status_code=200,
            content={
                "run_id": run_id,
                "status": updated.state.status,
                "decision": "deny",
                "stream_url": f"/api/v1/agent/runs/{run_id}/events",
            },
        )

    # Approve path: build tokens map (or mint server-signed human token when omitted by human principal)
    tokens: dict[str, Any] = dict(body.approval_tokens or {})
    shared = session.state.shared_runtime
    pending = getattr(shared, "pending_approval", None) if shared is not None else None
    if body.approval_token is not None:
        target_tool = body.tool_name or (pending.tool_name if pending is not None else "")
        if target_tool:
            tokens[target_tool] = body.approval_token
    elif not tokens and pending is not None and shared is not None and getattr(shared, "approvals", None) is not None:
        principal_kind = classify_principal(scope)
        if principal_kind != "user":
            raise HTTPException(status_code=403, detail="approval_requires_user_principal")
        # Scope check before minting a token so cross-tenant callers cannot mint tokens
        if (
            getattr(scope, "tenant_id", None) != session.state.tenant_id
            or getattr(scope, "owner_id", None) != session.state.owner_id
            or getattr(scope, "service_id", None) != session.state.service_id
        ):
            raise HTTPException(status_code=403, detail="resume_scope_mismatch")
        decision = shared.policy_for(pending.tool_name, arguments=pending.arguments)
        minted = shared.approvals.issue_user_approval(
            shared.context,
            approved_by=scope.owner_id,
            run_id=shared.execution_id or session.state.run_id,
            capability=decision.capability,
            args_hash=pending.args_hash,
            principal_kind="user",
        )
        tokens[pending.tool_name] = minted

    try:
        resumed = await runner.resume_run(
            run_id,
            approval_tokens=tokens,
            caller_scope=scope,
            expected_args_hash=body.expected_args_hash,
            expected_contract_revision=body.expected_contract_revision,
            expected_target_revision=body.expected_target_revision,
            expected_approval_id=body.expected_approval_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (PermissionError, ApprovalError) as exc:
        code = getattr(exc, "code", None) or str(exc)
        raise HTTPException(status_code=403, detail=code) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return JSONResponse(
        status_code=200,
        content={
            "run_id": run_id,
            "status": resumed.state.status,
            "decision": "approve",
            "stream_url": f"/api/v1/agent/runs/{run_id}/events",
        },
    )


@router.post("/runs/{run_id}/steer", status_code=202)
async def steer_agent_run(run_id: str, body: RunSteeringRequest, request: Request):
    """Queue a human instruction for the next safe boundary of the existing run."""
    scope = require_authenticated_caller(request)
    session = runner.get_session(run_id)
    if session is None:
        raise HTTPException(404, "SESSION_NOT_FOUND")
    require_run_session(session, request)
    try:
        return await runner.queue_steering(session, scope, body.instruction)
    except PermissionError as exc:
        raise HTTPException(404, "SESSION_NOT_FOUND") from exc
    except ValueError as exc:
        code = str(exc)
        raise HTTPException(422 if code == "empty_instruction" else 409, code) from exc


@router.post("/runs/{run_id}/cancel")
async def cancel_agent_run(run_id: str, request: Request):
    """Cancels an in-progress agent run."""
    scope = require_authenticated_caller(request)
    session, lookup_err = runner.lookup_session(
        run_id,
        owner_id=scope.owner_id,
        service_id=scope.service_id,
        tenant_id=scope.tenant_id,
        is_admin=scope.is_admin,
        caller_scope=scope,
    )
    if lookup_err == "SESSION_EXPIRED":
        return JSONResponse(status_code=410, content={"error_code": "SESSION_EXPIRED", "detail": "Session has expired."})
    if not session:
        raise HTTPException(status_code=404, detail="SESSION_NOT_FOUND")
    require_run_session(session, request)
    success = await runner.cancel_run(run_id)
    if not success:
        raise HTTPException(status_code=400, detail="Cannot cancel run (already finished or not found).")
    return {"run_id": run_id, "status": "cancelled", "message": "Run cancelled."}


@router.post("/runs/{run_id}/feedback", status_code=201)
async def submit_run_feedback(run_id: str, body: RunFeedbackRequest, request: Request):
    """R1-FIX-02 / FIX-R1-03: Verified owner & referential-integrity FeedbackEvent ingestion."""
    scope = require_authenticated_caller(request)
    if not re.fullmatch(r"run-[A-Za-z0-9_-]{4,64}", run_id):
        raise HTTPException(status_code=422, detail="invalid_run_id")
    require_attachment_telemetry_session(run_id, request)

    tlogger = get_trajectory_logger()
    meta = tlogger.store.get_run_metadata(run_id)
    session = runner.get_session(run_id)

    # 1. Run existence check (no arbitrary event creation for non-existent runs)
    if meta is None and session is None:
        raise HTTPException(status_code=404, detail="run_not_found")

    run_owner = (meta or {}).get("owner_id") or (session.state.owner_id if session else None)
    run_service = (meta or {}).get("service_id") or (session.state.service_id if session else None)
    run_tenant = (meta or {}).get("tenant_id") or (session.state.tenant_id if session else None)
    actual_trajectory_id = (meta or {}).get("trajectory_id") or f"traj-{run_id}"
    known_decisions = (meta or {}).get("decision_ids") or set()

    # 2. Ownership, tenant & service scope verification (FIX-204 / HF-02 / ADD-01)
    if not scope.can_access_tenant(run_tenant) or not scope.can_access_service(run_service):
        raise HTTPException(status_code=403, detail="forbidden")
    if not scope.is_admin:
        if not run_owner or not run_service:
            raise HTTPException(status_code=403, detail="unowned_run_admin_only")
        if run_owner != scope.owner_id or run_service != scope.service_id:
            raise HTTPException(status_code=403, detail="forbidden")

    # 3. Referential integrity: trajectory_id and decision_id must belong to this run
    if body.trajectory_id is not None and body.trajectory_id != actual_trajectory_id:
        raise HTTPException(status_code=422, detail="trajectory_run_mismatch")
    if body.decision_id is not None and body.decision_id not in known_decisions:
        raise HTTPException(status_code=422, detail="decision_not_found_in_trajectory")

    # 4. Server-side reward normalization (users cannot assign arbitrary reward weights)
    if body.feedback_type in _SERVER_FEEDBACK_REWARD:
        normalized_reward = _SERVER_FEEDBACK_REWARD[body.feedback_type]
    else:
        if not scope.is_admin:
            raise HTTPException(status_code=403, detail="delayed_eval_requires_admin")
        if body.reward_signal is None:
            raise HTTPException(status_code=422, detail="reward_signal_required")
        normalized_reward = float(body.reward_signal)

    # 5. FIX-208 A/B: Direct atomic DB commit in worker thread (bypasses async queue, enforces DB UNIQUE index)
    import asyncio
    from app.tracing.events import FeedbackEvent, TRAJECTORY_SCHEMA_VERSION
    from app.tracing.store import DuplicateFeedbackError

    ev = FeedbackEvent(
        event_id=tlogger.new_id("fb-evt"),
        schema_version=TRAJECTORY_SCHEMA_VERSION,
        trajectory_id=actual_trajectory_id,
        run_id=run_id,
        decision_id=body.decision_id,
        feedback_type=body.feedback_type,
        reward_signal=normalized_reward,
        timestamp=tlogger.clock.now_epoch(),
    )
    try:
        await asyncio.to_thread(
            tlogger.store.append_feedback_atomic,
            ev,
            owner_id=scope.owner_id,
            service_id=scope.service_id,
            tenant_id=scope.tenant_id,
        )
    except DuplicateFeedbackError:
        raise HTTPException(status_code=409, detail="duplicate_feedback")
    except Exception:
        raise HTTPException(status_code=503, detail="feedback_persistence_unavailable")

    return {
        "event_id": ev.event_id,
        "trajectory_id": ev.trajectory_id,
        "run_id": ev.run_id,
        "decision_id": ev.decision_id,
        "feedback_type": ev.feedback_type,
        "reward_signal": ev.reward_signal,
        "timestamp": ev.timestamp,
    }


@router.get("/runs/{run_id}/trajectory")
async def get_run_trajectory(run_id: str, request: Request):
    """R1-FIX-02 / HF-02: Tenant + Owner isolated trajectory reconstruction with explicit Admin tenant scope."""
    scope = require_authenticated_caller(request)
    if not re.fullmatch(r"run-[A-Za-z0-9_-]{4,64}", run_id):
        raise HTTPException(status_code=422, detail="invalid_run_id")
    require_attachment_telemetry_session(run_id, request)

    tlogger = get_trajectory_logger()
    meta = tlogger.store.get_run_metadata(run_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="trajectory_not_found")

    if not scope.can_access_tenant(meta.get("tenant_id")) or not scope.can_access_service(meta.get("service_id")):
        raise HTTPException(status_code=403, detail="forbidden")
    if not scope.is_admin:
        if not meta.get("owner_id") or not meta.get("service_id"):
            raise HTTPException(status_code=403, detail="unowned_trajectory_admin_only")
        if meta.get("service_id") == "hd2ai-public":
            raise HTTPException(status_code=403, detail="forbidden")
        if meta.get("owner_id") != scope.owner_id or meta.get("service_id") != scope.service_id:
            raise HTTPException(status_code=403, detail="forbidden")

    return tlogger.store.reconstruct_trajectory(run_id=run_id)


@router.get("/agents")
async def list_agents(request: Request):
    """Lists registered agents and the raw registry inventory (names only; not the caller's runnable set).

    HF03 WP-A (H06): authenticated like every other catalogue view; the caller-visible, policy- and
    scope-filtered catalogue is ``GET /api/v1/commands`` (``catalogue``).
    """
    from app.workflow.omni import get_omni_bridge

    require_authenticated_caller(request)

    bridge = get_omni_bridge()
    specs = bridge.registry.list_specs() if bridge.registry is not None else []
    return {
        "agents": [
            {
                "id": "general-agent",
                "name": "General Assistant Agent",
                "description": "다양한 도구를 활용할 수 있는 범용 에이전트",
                "allowed_tools": [s.qualified_name for s in specs],
                "inventory": "registered",
                "capabilities": ["agent.run"],
            }
        ]
    }


# -- WO-B01-S05-UAT-HF01: Persistent Session Message Queue (WP-C/D) & Explicit Clarification (WP-H) --

@router.post("/sessions/{session_id}/queue", status_code=202)
async def enqueue_session_message(session_id: str, body: QueueEnqueueRequest, request: Request):
    from app.runtime.queue import MAX_PENDING_PER_SESSION, QueueError, get_session_queue

    scope = require_authenticated_caller(request)
    queue = get_session_queue()
    try:
        item, created = queue.enqueue(
            scope=scope,
            session_id=session_id,
            client_request_id=body.client_request_id,
            message=body.message,
            workspace_id=body.workspace_id,
            context_refs=body.context_refs,
            workflow=body.workflow,
            skill_selection=body.skill_selection,
            definition_revision=body.definition_revision,
        )
    except QueueError as exc:
        raise HTTPException(
            status_code=exc.status,
            detail={"code": exc.code, "message": str(exc), "retryable": False, "context": exc.context},
        ) from exc

    # If session is idle and queue is runnable, admit immediately via Sole AgentRunner
    if created and not runner.has_active_root_run(scope=scope, session_id=session_id):
        admitted = await runner.admit_next_queued(scope, session_id)
        if admitted and admitted.get("queue_item_id") == item["queue_item_id"]:
            item = admitted
    return {"item": item, "created": created, "max_pending": MAX_PENDING_PER_SESSION}


@router.get("/sessions/{session_id}/queue")
async def list_session_queue(session_id: str, request: Request, include_terminal: bool = False):
    from app.runtime.queue import MAX_PENDING_PER_SESSION, get_session_queue

    scope = require_authenticated_caller(request)
    items = get_session_queue().list_session(scope=scope, session_id=session_id, include_terminal=include_terminal)
    return {
        "session_id": session_id,
        "items": items,
        "max_pending": MAX_PENDING_PER_SESSION,
        "active_root_run": runner.has_active_root_run(scope=scope, session_id=session_id),
    }


@router.post("/sessions/{session_id}/queue/resume")
async def resume_session_queue(session_id: str, request: Request):
    from app.runtime.queue import get_session_queue

    scope = require_authenticated_caller(request)
    resumed = get_session_queue().resume_session(scope=scope, session_id=session_id)
    admitted = None
    if not runner.has_active_root_run(scope=scope, session_id=session_id):
        admitted = await runner.admit_next_queued(scope, session_id)
    return {"session_id": session_id, "resumed": resumed, "admitted": admitted}


@router.delete("/sessions/{session_id}/queue/{queue_item_id}")
async def delete_session_queue_item(session_id: str, queue_item_id: str, request: Request):
    from app.runtime.queue import QueueError, get_session_queue

    scope = require_authenticated_caller(request)
    try:
        removed = get_session_queue().remove_item(scope=scope, session_id=session_id, queue_item_id=queue_item_id)
        return {"item": removed}
    except QueueError as exc:
        raise HTTPException(
            status_code=exc.status,
            detail={"code": exc.code, "message": str(exc), "retryable": False, "context": exc.context},
        ) from exc


@router.delete("/sessions/{session_id}/queue")
async def clear_session_queue(session_id: str, request: Request):
    from app.runtime.queue import get_session_queue

    scope = require_authenticated_caller(request)
    cancelled = get_session_queue().cancel_session_queue(scope=scope, session_id=session_id, reason="session_deleted")
    return {"session_id": session_id, "cancelled": cancelled}


@router.post("/runs/{run_id}/clarify")
async def reply_run_clarification(run_id: str, body: ClarificationReplyRequest, request: Request):
    scope = require_authenticated_caller(request)
    try:
        session = await runner.reply_clarification(
            run_id,
            caller_scope=scope,
            reply_to_clarification_id=body.reply_to_clarification_id,
            answer=body.answer,
        )
        return {
            "run_id": session.state.run_id,
            "status": session.state.status,
            "reply_to_clarification_id": body.reply_to_clarification_id,
        }
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "run_not_found", "message": str(exc), "retryable": False, "context": {}}) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": str(exc), "message": str(exc), "retryable": False, "context": {}}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={"code": str(exc), "message": str(exc), "retryable": False, "context": {}}) from exc
