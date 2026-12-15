"""Conversation Workspace binding endpoints and run contract."""
import hashlib
from typing import Literal, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.adapters.document import AGToolsHttpAdapter
from app.core.auth import (
    ConversationWorkspace, ExecutionScope, current_execution_scope,
    current_run_conversation_id, require_authenticated_caller,
)
from app.core.attachment_registry import AttachmentUnavailable, registry as attachment_registry
from app.core.http_uploads import parse_multipart_upload
from app.core.session_attachments import ATTACHMENT_PREFIX, attachments_enabled, raw_attachment_id
from app.schemas.agent import AgentRunRequest
from app.workspace.contracts import ERROR_STATUS, WorkspaceError, WorkspaceErrorCode
from app.workspace.binding import (
    ConversationWorkspaceError,
    bind_conversation_workspace,
    check_workspace_binding,
    find_conversation_workspace,
)

router = APIRouter(prefix="/conversations", tags=["Conversations"])
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
# Multipart framing allowance on top of the file itself (Contract Lock §4).
MAX_ATTACHMENT_BODY_BYTES = MAX_ATTACHMENT_BYTES + 64 * 1024
MAX_TEXT_VIEW_CHARS = 40000


def _error(code: WorkspaceErrorCode, message: str = "", *, retryable: bool = False, **context) -> HTTPException:
    """FIX-07: one error body (``WorkspaceError``); the HTTP status always follows ``ERROR_STATUS``."""
    body = WorkspaceError(code=code, message=message, retryable=retryable, context=context)
    return HTTPException(ERROR_STATUS[code], body.model_dump(mode="json"))


def _not_found(attachment_id: str = "") -> HTTPException:
    return _error(WorkspaceErrorCode.FILE_NOT_FOUND, "attachment not found", attachment_id=attachment_id)


async def _attachment_scope(request: Request, conversation_id: str) -> ExecutionScope:
    scope = require_authenticated_caller(request)
    if not attachments_enabled(scope.service_id):
        raise _error(WorkspaceErrorCode.CAPABILITY_DENIED, "session attachments are not enabled for this service",
                     reason="session_attachments_disabled")
    binding = await run_in_threadpool(find_conversation_workspace, scope, conversation_id)
    if binding is None:
        raise HTTPException(404, "conversation_not_found")
    try:
        await run_in_threadpool(check_workspace_binding, scope, binding)
    except ConversationWorkspaceError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    return scope


_UPSTREAM_TEXT_REASONS = ("binary_content", "decode_failed")


def _upstream_reason(response: httpx.Response) -> Optional[str]:
    """The FIX-03 reason AGTools puts in front of its detail (``binary_content: ...``), if any."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    if isinstance(detail, str):
        head = detail.split(":", 1)[0].strip()
        if head in _UPSTREAM_TEXT_REASONS:
            return head
    return None


def _upstream_error(response: Optional[httpx.Response], exc: Optional[Exception] = None) -> HTTPException:
    """Map an AGTools outcome to the error contract (Contract Lock §16.7)."""
    if exc is not None:
        reason = "parser_timeout" if isinstance(exc, httpx.TimeoutException) else "parser_unavailable"
        return _error(WorkspaceErrorCode.PARSER_FAILED, "document service unreachable", retryable=True, reason=reason)
    status = response.status_code
    if status in (403, 404):
        return _not_found()
    if status == 413:
        return _error(WorkspaceErrorCode.FILE_TOO_LARGE, "file exceeds the document service limit")
    reason = _upstream_reason(response)
    if status == 415:
        return _error(WorkspaceErrorCode.UNSUPPORTED_MEDIA_TYPE, "the document service does not support this file",
                      reason=reason or "upstream_rejected", upstream_status=status)
    if status == 422 and reason == "decode_failed":
        # §4.3 / FIX-03: a text attachment that is not UTF-8, UTF-16 (BOM) or CP949
        return _error(WorkspaceErrorCode.TEXT_NOT_AVAILABLE, "the file is not readable text",
                      reason="decode_failed", upstream_status=status)
    if status in (400, 422):
        # §7.3: by AGTools status — a 400/422 input refusal is invalid_request, not a media type verdict.
        return _error(WorkspaceErrorCode.INVALID_REQUEST, "the document service refused this file",
                      reason="upstream_rejected", upstream_status=status)
    if status == 429:
        context = {"reason": "upstream_busy"}
        retry_after = response.headers.get("retry-after", "")
        if retry_after.isdigit():
            context["retry_after"] = int(retry_after)
        return _error(WorkspaceErrorCode.PARSER_FAILED, "document service is busy", retryable=True, **context)
    return _error(WorkspaceErrorCode.PARSER_FAILED, "document service failed", retryable=True,
                  reason="parser_unavailable", upstream_status=status)


async def _call_agtools(scope: ExecutionScope, conversation_id: str, operation, *args) -> httpx.Response:
    scope_token = current_execution_scope.set(scope)
    session_token = current_run_conversation_id.set(conversation_id)
    try:
        return await operation(*args)
    except httpx.HTTPError as exc:
        raise _upstream_error(None, exc) from exc
    except (RuntimeError, ValueError) as exc:
        raise _error(WorkspaceErrorCode.PARSER_FAILED, "document service is not configured", retryable=False,
                     reason="parser_not_configured") from exc
    finally:
        current_run_conversation_id.reset(session_token)
        current_execution_scope.reset(scope_token)


def _json(response: httpx.Response) -> dict:
    try:
        result = response.json()
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise _error(WorkspaceErrorCode.PARSER_FAILED, "invalid document service response", retryable=True,
                     reason="parser_unavailable")
    return result


async def _read_capped_body(request: Request) -> bytes:
    """Stream the request body and stop at the cap instead of buffering an unbounded upload."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_ATTACHMENT_BODY_BYTES:
        raise _error(WorkspaceErrorCode.FILE_TOO_LARGE, "attachment exceeds 20 MiB", limit_bytes=MAX_ATTACHMENT_BYTES)
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_ATTACHMENT_BODY_BYTES:
            raise _error(WorkspaceErrorCode.FILE_TOO_LARGE, "attachment exceeds 20 MiB",
                         limit_bytes=MAX_ATTACHMENT_BYTES)
        chunks.append(chunk)
    return b"".join(chunks)


async def _known_attachment(scope: ExecutionScope, conversation_id: str, attachment_id: str) -> dict:
    """The registry row, adopting a pre-registry upload that AGTools proves this conversation owns.

    The probe runs with the conversation's derived AGTools tenant, so only an upload of this
    exact scope can be adopted. An existing row (a deleted tombstone included) is never replaced.
    """
    try:
        raw_attachment_id(attachment_id)
    except ValueError as exc:
        raise _not_found(attachment_id) from exc
    store = attachment_registry()
    row = await run_in_threadpool(store.get, scope, conversation_id, attachment_id)
    if row is not None:
        return row
    response = await _call_agtools(scope, conversation_id, AGToolsHttpAdapter().read_attachment, attachment_id, "status")
    if response.status_code in (403, 404):
        raise _not_found(attachment_id)
    if response.status_code != 200:
        raise _upstream_error(response)
    status = _json(response)
    return await run_in_threadpool(
        lambda: store.adopt_legacy(scope, conversation_id, attachment_id,
                                   display_name=str(status.get("filename") or ""), parse_status=status.get("status")))


@router.post("/{conversation_id}/attachments", status_code=202, openapi_extra={"requestBody": {
    "required": True, "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": ["file"],
        "properties": {"file": {"type": "string", "format": "binary"}},
    }}},
}})
async def upload_session_attachment(conversation_id: str, request: Request):
    scope = await _attachment_scope(request, conversation_id)
    content_type = request.headers.get("content-type", "")
    if len(content_type) > 1024 or content_type.partition(";")[0].strip().lower() != "multipart/form-data":
        raise _error(WorkspaceErrorCode.UNSUPPORTED_MEDIA_TYPE, "multipart/form-data required",
                     reason="multipart_required")
    filename, mime, file, _ = parse_multipart_upload(content_type, await _read_capped_body(request), single_file=True)
    if not file:
        raise _error(WorkspaceErrorCode.INVALID_REQUEST, "attachment is empty", reason="empty_file")
    if len(file) > MAX_ATTACHMENT_BYTES:
        raise _error(WorkspaceErrorCode.FILE_TOO_LARGE, "attachment exceeds 20 MiB", limit_bytes=MAX_ATTACHMENT_BYTES)
    if not filename or len(filename) > 240 or any(c in filename for c in ("/", "\\", "\x00", "\r", "\n")):
        raise _error(WorkspaceErrorCode.INVALID_PATH, "invalid attachment filename")
    store = attachment_registry()
    mime = mime or "application/octet-stream"
    row_id = await run_in_threadpool(lambda: store.begin_upload(
        scope, conversation_id, display_name=filename, size_bytes=len(file), detected_type=mime,
        sha256=hashlib.sha256(file).hexdigest()))
    try:
        response = await _call_agtools(scope, conversation_id, AGToolsHttpAdapter().upload_attachment,
                                       filename, file, mime)
    except HTTPException as exc:
        # The request may have reached AGTools: without an ID the document cannot be traced.
        await run_in_threadpool(store.fail_upload, row_id, "interrupted", "transport_error")
        raise exc
    if response.status_code >= 400:
        await run_in_threadpool(store.fail_upload, row_id, "rejected", f"upstream_{response.status_code}")
        raise _upstream_error(response)
    result = _json(response)
    identifier = result.get("document_id")
    try:
        if not isinstance(identifier, str):
            raise ValueError("missing_document_id")
        raw_attachment_id(ATTACHMENT_PREFIX + identifier)
        row = await run_in_threadpool(lambda: store.finish_upload(
            row_id, upstream_document_id=identifier, parse_status=result.get("status")))
    except ValueError as exc:
        await run_in_threadpool(store.fail_upload, row_id, "interrupted", str(exc))
        raise _error(WorkspaceErrorCode.PARSER_FAILED, "invalid document service response", retryable=True,
                     reason="parser_unavailable") from exc
    return {"document_id": row["attachment_id"], "status": row["parse_status"], "filename": filename,
            "attachment": row}


@router.get("/{conversation_id}/attachments")
async def list_session_attachments(conversation_id: str, request: Request, include_deleted: bool = False):
    """Every upload of this conversation, whatever its state (management view, not a read)."""
    scope = await _attachment_scope(request, conversation_id)
    store = attachment_registry()
    items = await run_in_threadpool(lambda: store.list(scope, conversation_id, include_deleted=include_deleted))
    for item in items:
        if item["lifecycle"] == "active" and item["upload_state"] == "stored" and item["parse_status"] in ("queued", "processing"):
            try:
                response = await _call_agtools(scope, conversation_id, AGToolsHttpAdapter().read_attachment,
                                               item["attachment_id"], "status")
            except HTTPException:
                continue  # status stays as last known; listing never fails an upload
            if response.status_code == 200:
                status = _json(response).get("status")
                if isinstance(status, str) and status != item["parse_status"]:
                    await run_in_threadpool(store.set_parse_status, scope, conversation_id, item["attachment_id"], status)
    items = await run_in_threadpool(lambda: store.list(scope, conversation_id, include_deleted=include_deleted))
    return {"conversation_id": conversation_id, "attachments": items}


class AttachmentLifecycleRequest(BaseModel):
    lifecycle: Literal["active", "detached"]


@router.patch("/{conversation_id}/attachments/{attachment_id}")
async def update_session_attachment(
    conversation_id: str, attachment_id: str, body: AttachmentLifecycleRequest, request: Request,
):
    """Detach (no further reads in this conversation) or reactivate an attachment."""
    scope = await _attachment_scope(request, conversation_id)
    await _known_attachment(scope, conversation_id, attachment_id)
    try:
        row = await run_in_threadpool(attachment_registry().set_lifecycle, scope, conversation_id, attachment_id,
                                      body.lifecycle)
    except LookupError as exc:
        raise _not_found(attachment_id) from exc
    except PermissionError as exc:
        raise _error(WorkspaceErrorCode.STALE_REFERENCE, "attachment was deleted", reason="attachment_deleted",
                     attachment_id=attachment_id) from exc
    return {"attachment": row}


@router.delete("/{conversation_id}/attachments/{attachment_id}")
async def delete_session_attachment(conversation_id: str, attachment_id: str, request: Request):
    """Revoke at once, then physically delete in AGTools (repeat the call to retry).

    ``physical_delete`` is ``completed`` only when AGTools verified every owned item gone.
    """
    scope = await _attachment_scope(request, conversation_id)
    row = await _known_attachment(scope, conversation_id, attachment_id)
    store = attachment_registry()
    row = await run_in_threadpool(store.mark_deleted, scope, conversation_id, attachment_id)
    if row["physical_delete"] == "completed":
        return JSONResponse(status_code=200, content={"attachment": row})
    try:
        response = await _call_agtools(scope, conversation_id, AGToolsHttpAdapter().delete_attachment, attachment_id)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        row = await run_in_threadpool(lambda: store.record_physical_delete(
            scope, conversation_id, attachment_id, "failed", {"reason": (detail.get("context") or {}).get("reason")}))
        return JSONResponse(status_code=202, content={"attachment": row, "retryable": True})
    body = {}
    try:
        body = response.json() if response.content else {}
    except ValueError:
        body = {}
    verification = body.get("verification") if isinstance(body, dict) else None
    if response.status_code == 200 and isinstance(verification, dict) and verification.get("complete") is True:
        state, status_code = "completed", 200
    elif response.status_code == 404:
        # AGTools hides documents of other scopes as 404 and has no record of this ID for this
        # scope: nothing verifiable is left to delete, but it is not reported as verified either.
        state, status_code = "failed", 202
        verification = {"reason": "upstream_not_found"}
    elif response.status_code == 202:
        state, status_code = "pending", 202
    else:
        state, status_code = "failed", 202
    detail = {"upstream_status": response.status_code, "verification": verification,
              "reason": body.get("reason") if isinstance(body, dict) else None}
    row = await run_in_threadpool(lambda: store.record_physical_delete(scope, conversation_id, attachment_id, state, detail))
    content = {"attachment": row}
    if state != "completed":
        content["retryable"] = True
    return JSONResponse(status_code=status_code, content=content)


@router.get("/{conversation_id}/attachments/{attachment_id}/original")
async def read_attachment_original(
    conversation_id: str, attachment_id: str, request: Request,
    revision: int = Query(1, ge=1), sha256: Optional[str] = Query(None, pattern=r"^[a-f0-9]{64}$"),
):
    scope = await _attachment_scope(request, conversation_id)
    await _known_attachment(scope, conversation_id, attachment_id)
    store = attachment_registry()

    def readable() -> dict:
        try:
            row = store.require_readable(scope, conversation_id, attachment_id)
        except AttachmentUnavailable as exc:
            raise _error(WorkspaceErrorCode.STALE_REFERENCE, reason=exc.reason) from exc
        if row is None:
            raise _not_found(attachment_id)
        return row

    row = await run_in_threadpool(readable)
    if revision != 1 or (sha256 and row["sha256"] and row["sha256"] != sha256):
        raise _error(WorkspaceErrorCode.STALE_REFERENCE, reason="attachment_identity_changed")
    response = await _call_agtools(scope, conversation_id, AGToolsHttpAdapter().read_attachment,
                                   attachment_id, "original")
    if response.status_code == 409:
        raise _error(WorkspaceErrorCode.STALE_REFERENCE, reason="attachment_integrity_mismatch")
    if response.status_code != 200:
        raise _upstream_error(response)
    content = response.content
    digest = hashlib.sha256(content).hexdigest()
    if (not content or len(content) > MAX_ATTACHMENT_BYTES or response.headers.get("X-Content-SHA256") != digest
            or response.headers.get("X-Document-Revision") != "1" or (sha256 and digest != sha256)):
        raise _error(WorkspaceErrorCode.STALE_REFERENCE, reason="attachment_integrity_mismatch")
    if not row["sha256"] and row["origin"] == "legacy":
        await run_in_threadpool(store.bind_legacy_original, scope, conversation_id, attachment_id, digest, len(content))
    await _attachment_scope(request, conversation_id)
    current = await run_in_threadpool(readable)
    if current["sha256"] != digest or current["size_bytes"] != len(content):
        raise _error(WorkspaceErrorCode.STALE_REFERENCE, reason="attachment_integrity_mismatch")
    from app.canvas.export import build_content_disposition

    return Response(content, media_type="application/octet-stream", headers={
        "Content-Disposition": build_content_disposition(current["display_name"] or "attachment"),
        "X-Content-SHA256": digest, "X-Document-Revision": "1", "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/{conversation_id}/attachments/{attachment_id}/{view}")
async def read_session_attachment(
    conversation_id: str, attachment_id: str, view: Literal["status", "text", "outline"], request: Request,
):
    scope = await _attachment_scope(request, conversation_id)
    await _known_attachment(scope, conversation_id, attachment_id)
    store = attachment_registry()
    try:
        await run_in_threadpool(store.require_readable, scope, conversation_id, attachment_id)
    except AttachmentUnavailable as exc:
        raise _error(WorkspaceErrorCode.STALE_REFERENCE, "attachment is not readable in this conversation",
                     reason=exc.reason, attachment_id=attachment_id) from exc
    response = await _call_agtools(scope, conversation_id, AGToolsHttpAdapter().read_attachment, attachment_id, view)
    if response.status_code == 409:
        raise _error(WorkspaceErrorCode.INDEX_NOT_READY, "attachment is still being parsed", retryable=True,
                     attachment_id=attachment_id)
    if response.status_code != 200:
        if view != "status" and response.status_code == 404:
            # AGTools answers 404 for "not parsed yet" as well; ask its status before calling it gone.
            status_response = await _call_agtools(scope, conversation_id, AGToolsHttpAdapter().read_attachment,
                                                  attachment_id, "status")
            if status_response.status_code == 200:
                status = _json(status_response).get("status")
                await run_in_threadpool(store.set_parse_status, scope, conversation_id, attachment_id, str(status))
                if status in ("queued", "processing"):
                    raise _error(WorkspaceErrorCode.INDEX_NOT_READY, "attachment is still being parsed",
                                 retryable=True, attachment_id=attachment_id, parse_status=status)
                if status == "failed":
                    raise _error(WorkspaceErrorCode.PARSER_FAILED, "attachment could not be parsed",
                                 retryable=False, reason="parse_failed", attachment_id=attachment_id)
        raise _upstream_error(response)
    result = _json(response)
    if view == "status" and isinstance(result.get("status"), str):
        await run_in_threadpool(store.set_parse_status, scope, conversation_id, attachment_id, result["status"])
    fields = {"status": ("status", "page_count", "section_count"), "outline": ("sections",), "text": ("text",)}
    data = {field: result[field] for field in fields[view] if field in result}
    if view == "text" and isinstance(data.get("text"), str):
        data["text"] = data["text"][:MAX_TEXT_VIEW_CHARS]
    return {"document_id": attachment_id, **data}


class ConversationWorkspaceRequest(BaseModel):
    workspace_id: Optional[str]


@router.put("/{conversation_id}/workspace")
async def set_conversation_workspace(
    conversation_id: str, body: ConversationWorkspaceRequest, request: Request,
) -> ConversationWorkspace:
    scope = require_authenticated_caller(request)
    try:
        previous = find_conversation_workspace(scope, conversation_id)
        bound = await run_in_threadpool(bind_conversation_workspace, scope, conversation_id, body.workspace_id)
        if previous is not None and previous.workspace_id != bound.workspace_id:
            from app.runtime.queue import get_session_queue

            get_session_queue().cancel_session_queue(
                scope=scope, session_id=conversation_id, reason="workspace_rebound",
            )
        return bound
    except ConversationWorkspaceError as exc:
        raise HTTPException(exc.status, exc.code) from exc


def resolve_run_binding(req: AgentRunRequest, scope: ExecutionScope) -> AgentRunRequest:
    try:
        conversation_id = (req.conversation_id or "").strip()
        if req.bind_workspace and not conversation_id:
            raise ConversationWorkspaceError("conversation_id_required", 422)
        binding = find_conversation_workspace(scope, conversation_id)
        field_given = "workspace_id" in req.model_fields_set
        workspace_id = req.workspace_id.strip() if req.workspace_id is not None else None
        if binding is not None:
            if field_given and workspace_id != binding.workspace_id:
                raise ConversationWorkspaceError("conversation_workspace_conflict", 409)
            check_workspace_binding(scope, binding)
        elif req.bind_workspace:
            if not field_given:
                raise ConversationWorkspaceError("workspace_binding_value_required", 422)
            binding = bind_conversation_workspace(scope, conversation_id, workspace_id)
        if binding is None:
            return req
        return req.model_copy(update={
            "bind_workspace": True, "conversation_id": binding.conversation_id, "workspace_id": binding.workspace_id,
        })
    except ConversationWorkspaceError as exc:
        raise HTTPException(exc.status, exc.code) from exc
