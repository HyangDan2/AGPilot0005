"""Exact tool-result bytes in the existing conversation archive."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid

from app.core.attachment_registry import AttachmentUnavailable, registry as attachments
from app.core.session_attachments import attachments_enabled
from app.runtime.conversation_archive import archive
from app.runtime.task_state import active_task_run
from app.workflow.authorization import RuleViolation
from app.workflow.omni_tools import OmniToolError
from app.workspace.binding import ConversationWorkspaceError, check_workspace_binding, find_conversation_workspace
from app.workspace.manager import WorkspaceFailure
from app.workspace.runtime import get_runtime

RESTORE = "system.evidence_restore"
OFFLOAD_BYTES = 16 * 1024
STORAGE_ERRORS = (OSError, sqlite3.Error, ValueError, WorkspaceFailure, ConversationWorkspaceError, RuleViolation)


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _key(state) -> tuple[str, ...] | None:
    scope = state.execution_scope
    if scope is None or not scope.authenticated or not all((scope.tenant_id, scope.owner_id, scope.service_id)):
        return None
    return (scope.tenant_id, scope.owner_id, scope.service_id, state.conversation_id or "",
            state.workspace_id or "", (state.archive_ref or {}).get("branch_id", "main")
            if state.conversation_id else state.run_id)


def _dependencies(state, ids: list[str]) -> dict:
    scope = state.execution_scope
    binding = find_conversation_workspace(scope, state.conversation_id)
    if (binding.workspace_id if binding else None) != state.workspace_id or (state.workspace_bound and not binding):
        raise ValueError("evidence_scope_changed")
    if binding:
        check_workspace_binding(scope, binding)
    files = []
    if state.workspace_id:
        # Conservatively track the admitted workspace inventory, including unpinned tool inputs.
        manager = get_runtime().manager
        files = sorted([f.file_id, f.revision, f.content_hash, f.path]
                       for f in manager.list_files(state.workspace_id, scope, recursive=True))
        heads = {row[0]: row[1:3] for row in files}
        for file_id, pin in state.reference_pins.items():
            if heads.get(file_id) != [pin["revision"], pin.get("content_hash")]:
                raise ValueError("evidence_revision_changed")
    snapshot = {}
    if ids and (not binding or not attachments_enabled(scope.service_id)):
        raise ValueError("evidence_attachment_scope_changed")
    for attachment_id in ids:
        row = attachments().require_readable(scope, state.conversation_id, attachment_id)
        if not row or not row["sha256"]:
            raise ValueError("evidence_attachment_unverified")
        snapshot[attachment_id] = row["sha256"]
    return {"workspace": _digest(json.dumps(files, ensure_ascii=False).encode()), "attachments": snapshot}


def snapshot(state, ids: list[str]) -> dict | None:
    if _key(state) is None:
        return None
    try:
        return _dependencies(state, ids)
    except STORAGE_ERRORS:
        return None


def _contract(spec) -> str:
    encoded = json.dumps(spec.model_dump(mode="json"), sort_keys=True, ensure_ascii=False).encode()
    return _digest(encoded)


def _receipt(metadata: dict) -> dict:
    return {key: metadata[key] for key in ("reference", "sha256", "revision", "size_bytes", "tool", "tool_call_id")}


def persist(state, result, before: dict | None) -> dict | None:
    key = _key(state)
    if key is None or result.is_error or result.name == RESTORE or len(result.content) < OFFLOAD_BYTES // 4:
        return None
    original = result.content.encode("utf-8")
    if len(original) < OFFLOAD_BYTES:
        return None
    runtime = state.shared_runtime
    spec = runtime.registry.get(result.name) if runtime and runtime.registry else None
    try:
        if before is None or spec is None or _dependencies(state, list(before["attachments"])) != before:
            return None
        metadata = {
            "reference": "ev-" + uuid.uuid4().hex,
            "sha256": _digest(original),
            "revision": 1,
            "size_bytes": len(original),
            "tool": result.name,
            "tool_call_id": result.tool_call_id,
            "run_id": state.run_id,
            "contract": _contract(spec),
            "dependencies": before,
        }
        archive().store_tool_evidence(key, (state.archive_ref or {}).get("message_id", ""), metadata, original)
        return _receipt(metadata)
    except STORAGE_ERRORS:
        return None


def recent(state) -> list[dict]:
    key = _key(state)
    if key is None:
        return []
    try:
        return [_receipt(metadata) for metadata, _ in archive().tool_evidence(
            key, turn_id=(state.archive_ref or {}).get("message_id", ""),
        )]
    except STORAGE_ERRORS:
        return []


def restore_evidence(reference: str, revision: int, sha256: str, offset: int = 0, limit: int = 4000) -> dict:
    state = active_task_run.get()
    key = _key(state) if state else None
    runtime = state.shared_runtime if state else None
    if key is None or runtime is None or not reference:
        raise OmniToolError("evidence_unavailable", "A verified agent scope is required.")
    try:
        rows = archive().tool_evidence(key, reference, turn_id=(state.archive_ref or {}).get("message_id", ""))
        if not rows:
            raise ValueError("unknown evidence")
        metadata, payload = rows[0]
        if revision != metadata["revision"] or sha256 != metadata["sha256"]:
            raise ValueError("stale evidence reference")
        spec = runtime.evidence_source(metadata["tool"])
        if spec is None or _contract(spec) != metadata["contract"]:
            raise ValueError("source capability unavailable")
        expected = metadata["dependencies"]
        if _dependencies(state, list(expected["attachments"])) != expected:
            raise ValueError("source scope or revision changed")
        if len(payload) != metadata["size_bytes"] or _digest(payload) != sha256:
            raise ValueError("invalid evidence bytes")
        text = payload.decode("utf-8")
        if not 0 <= offset <= len(text) or not 1 <= limit <= 4000:
            raise ValueError("invalid evidence range")
    except STORAGE_ERRORS as exc:
        raise OmniToolError("evidence_unavailable", "The original evidence cannot be restored in this scope.") from exc
    end = min(len(text), offset + limit)
    return {"evidence": _receipt(metadata), "offset": offset, "next_offset": end if end < len(text) else None,
            "text": text[offset:end]}


def project(messages, receipts, *, retain_latest_slice: bool = True):
    """Retain the original internal evidence and expose only durable receipts to prompts."""
    by_call = {(item["tool_call_id"], item["sha256"]): item for item in receipts}
    latest = next((message for message in reversed(messages) if message.tool_calls), None)
    active_calls = {call.id for call in latest.tool_calls} if latest and retain_latest_slice else set()
    output = []
    for message in messages:
        if message.role != "tool" or not message.content:
            output.append(message)
            continue
        receipt = (by_call.get((message.tool_call_id, _digest(message.content.encode("utf-8"))))
                   if len(message.content) >= OFFLOAD_BYTES // 4 else None)
        if message.name == RESTORE and message.tool_call_id not in active_calls:
            try:
                restored = json.loads(message.content)
                receipt = restored.get("evidence") if isinstance(restored, dict) else None
            except ValueError:
                pass
        if receipt:
            message = message.model_copy(update={"content": json.dumps({"original_evidence": receipt})})
        output.append(message)
    return output
