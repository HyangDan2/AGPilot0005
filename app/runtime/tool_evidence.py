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
    # FIX-08 §4.3: a session attachment is verified by its own owner/conversation scope and hash.
    # A workspace binding is not required (and never widens workspace-file access).
    if ids and (not state.conversation_id or not attachments_enabled(scope.service_id)):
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
    keys = ("reference", "sha256", "revision", "size_bytes", "tool", "tool_call_id", "document")
    return {key: metadata[key] for key in keys if key in metadata}


def document_receipt(name, content):
    if name not in {"workspace.read_file", "workspace_read_file", "document.read_section", "document.read_chunk"}:
        return None
    try:
        result = json.loads(content)
    except (TypeError, ValueError):
        return None
    if not isinstance(result, dict):
        return None
    result = result.get("result", result)
    if not isinstance(result, dict):
        return None
    text = result.get("text") or result.get("content")
    target = result.get("file_id") or result.get("doc_id") or result.get("document_id")
    if not isinstance(text, str) or not text or not target:
        return None
    return {"id": target, "revision": result.get("revision"), "content_hash": result.get("content_hash"),
            "range": result.get("range") or result.get("returned_char_range") or result.get("source"),
            "next_cursor": result.get("next_cursor"), "next_offset_chars": result.get("next_offset_chars"),
            "characters": len(text), "excerpt": text[:160]}


def persist(state, result, before: dict | None) -> dict | None:
    key = _key(state)
    if key is None or result.is_error or result.name == RESTORE:
        return None
    document = document_receipt(result.name, result.content)
    if document is None and len(result.content) < OFFLOAD_BYTES // 4:
        return None
    original = result.content.encode("utf-8")
    if document is None and len(original) < OFFLOAD_BYTES:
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
            **({"document": document} if document is not None else {}),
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
    reason = "The original evidence cannot be restored in this scope."
    try:
        rows = archive().tool_evidence(key, reference, turn_id=(state.archive_ref or {}).get("message_id", ""))
        if not rows:
            reason = ("The original evidence cannot be restored in this scope: unknown reference. "
                      "Use only a reference listed in the current evidence receipts.")
            raise ValueError("unknown evidence")
        metadata, payload = rows[0]
        if revision != metadata["revision"] or sha256 != metadata["sha256"]:
            reason = ("The original evidence cannot be restored in this scope: revision/sha256 do not match "
                      f"the receipt (current revision={metadata['revision']}, sha256={metadata['sha256']}).")
            raise ValueError("stale evidence reference")
        spec = runtime.evidence_source(metadata["tool"])
        if spec is None or _contract(spec) != metadata["contract"]:
            raise ValueError("source capability unavailable")
        expected = metadata["dependencies"]
        if _dependencies(state, list(expected["attachments"])) != expected:
            reason = ("The original evidence cannot be restored in this scope: its source file, attachment "
                      "or workspace changed after it was recorded. Read the current source instead.")
            raise ValueError("source scope or revision changed")
        if len(payload) != metadata["size_bytes"] or _digest(payload) != sha256:
            raise ValueError("invalid evidence bytes")
        text = payload.decode("utf-8")
        if not 0 <= offset <= len(text) or not 1 <= limit <= 4000:
            reason = (f"The original evidence cannot be restored in this scope: invalid range; offset must be "
                      f"0..{len(text)} and limit 1..4000.")
            raise ValueError("invalid evidence range")
    except STORAGE_ERRORS as exc:
        raise OmniToolError("evidence_unavailable", reason) from exc
    end = min(len(text), offset + limit)
    held = _guard_progress(state, reference, offset, end)
    if held is not None:
        # Not a failure: the text is already in the conversation, so no bytes are sent again.
        return {"evidence": _receipt(metadata), "offset": offset, "already_in_context": True,
                "held_by_tool_call_id": held, "next_offset": end if end < len(text) else None}
    return {"evidence": _receipt(metadata), "offset": offset, "next_offset": end if end < len(text) else None,
            "text": text[offset:end]}


# FIX-08: an identical range may be fetched again only once it has left the prompt; a range that
# keeps being requested without progress is bounded instead of looping until the budget runs out.
MAX_SAME_RANGE_RESTORES = 3


def _restore_body(message):
    if message.role != "tool" or message.name != RESTORE or not message.content:
        return None
    try:
        body = json.loads(message.content)
    except ValueError:
        return None
    if not isinstance(body, dict) or not isinstance(body.get("evidence"), dict) or "text" not in body:
        return None
    return body


def restore_calls_with_text(messages) -> list[str]:
    """tool_call_ids of restored slices whose text is present in this (final, sent) prompt."""
    return [m.tool_call_id for m in messages or () if _restore_body(m) is not None]


def _restored_ranges(messages) -> dict[tuple[str, int, int], str]:
    found = {}
    for message in messages or ():
        body = _restore_body(message)
        if body is None:
            continue
        start = int(body.get("offset") or 0)
        found[(body["evidence"].get("reference"), start, start + len(body.get("text") or ""))] = message.tool_call_id
    return found


def _guard_progress(state, reference: str, offset: int, end: int) -> str | None:
    """Returns the tool_call_id already holding this range in the prompt, else records the restore.

    CLOSE-04 F01: "in the prompt" means in the last prompt the provider actually received
    (``evidence_prompt.restore_calls_in_prompt``), not merely in the run's message history, so a slice
    removed by compaction can be restored again. A request whose whole range is already in that prompt
    (same or narrower/shifted sub-range) sends no bytes, and repeating it without progress is bounded.
    """
    report = state.context_report if isinstance(state.context_report, dict) else None
    if report is None:
        return None
    progress = report.setdefault("evidence_restores", {})
    entry = progress.setdefault(reference, {"ranges": {}, "next_offset": None})
    span = f"{offset}:{end}"
    count = int(entry["ranges"].get(span, 0))
    prompt = report.get("evidence_prompt") or {}
    if "restore_calls_in_prompt" in prompt:
        visible = set(prompt.get("restore_calls_in_prompt") or ())
        in_prompt = lambda call_id: call_id in visible  # noqa: E731
    else:  # before the first recorded model call: projection report only (legacy)
        offloaded = set(prompt.get("offloaded_restore_calls") or ())
        in_prompt = lambda call_id: call_id not in offloaded  # noqa: E731
    held = next((call_id for (ref, start, stop), call_id in _restored_ranges(state.messages).items()
                 if ref == reference and start <= offset and end <= stop and in_prompt(call_id)), None)
    if held is not None:
        stalled = int(entry.get("stalled", 0)) + 1
        entry["stalled"] = stalled
        if stalled > MAX_SAME_RANGE_RESTORES:
            raise OmniToolError(
                "evidence_restore_no_progress",
                f"Range {span} of {reference} is already in the conversation (tool call {held}) and was "
                f"requested {stalled} times without progress. Use that text, or continue from next_offset "
                f"{entry.get('next_offset')}.",
                context={"effect": "not_applied", "held_by_tool_call_id": held}, retryable=True)
        return held
    if count >= MAX_SAME_RANGE_RESTORES:
        raise OmniToolError("evidence_restore_no_progress",
                            f"Range {span} of {reference} was already restored {count} times without progress.")
    entry["ranges"][span] = count + 1
    entry["next_offset"] = max(int(entry.get("next_offset") or 0), end)
    return None


def _restore_stub(content: str):
    try:
        restored = json.loads(content)
    except ValueError:
        return None
    receipt = restored.get("evidence") if isinstance(restored, dict) else None
    if not isinstance(receipt, dict):
        return None
    start = int(restored.get("offset") or 0)
    # Keep the pagination position so a later page continues instead of restarting.
    return {"original_evidence": receipt, "restored_range": [start, start + len(restored.get("text") or "")],
            "next_offset": restored.get("next_offset")}


def receipts_in_prompt(messages):
    references = set()
    for message in messages:
        if message.role != "tool" or not (message.content or "").startswith('{"original_evidence"'):
            continue
        try:
            value = json.loads(message.content)
        except ValueError:
            continue
        receipt = value.get("original_evidence")
        if isinstance(receipt, dict) and isinstance(receipt.get("reference"), str):
            references.add(receipt["reference"])
    return references


def document_calls_in_prompt(messages, receipts):
    originals = {item["tool_call_id"]: item["sha256"] for item in receipts if item.get("document") is not None}
    return {message.tool_call_id for message in messages
            if message.role == "tool" and message.content and message.tool_call_id in originals
            and _digest(message.content.encode("utf-8")) == originals[message.tool_call_id]}


def project(messages, receipts, *, retain_latest_slice: bool = True, fits=None, report: dict | None = None,
            consumed_calls: set[str] | None = None):
    """Expose durable receipts instead of large tool results only when the prompt needs the room.

    ``fits`` (FIX-08) is a predicate over a candidate prompt. Without it every candidate is offloaded
    (legacy behaviour). With it, originals are kept while the prompt fits; under pressure the oldest
    originals are offloaded first, then older restored slices; the latest call's slice is kept.
    """
    by_call = {(item["tool_call_id"], item["sha256"]): item for item in receipts}
    latest = next((message for message in reversed(messages) if message.tool_calls), None)
    active_calls = {call.id for call in latest.tool_calls} if latest and retain_latest_slice else set()
    originals, slices, consumed = [], [], []
    receipt_calls = {receipt["tool_call_id"] for receipt in receipts}
    for index, message in enumerate(messages):
        if message.role != "tool" or not message.content:
            continue
        receipt = (by_call.get((message.tool_call_id, _digest(message.content.encode("utf-8"))))
                   if message.tool_call_id in receipt_calls else None)
        if receipt:
            item = (index, {"original_evidence": receipt}, receipt)
            if receipt.get("document") is not None and consumed_calls is not None:
                if message.tool_call_id in consumed_calls:
                    consumed.append(item)
            else:
                originals.append(item)
        elif message.name == RESTORE and message.tool_call_id not in active_calls:
            stub = _restore_stub(message.content)
            if stub:
                slices.append((index, stub, None))
    output = list(messages)
    offloaded_receipts, offloaded_restores = [], []

    def apply(item):
        index, stub, receipt = item
        output[index] = output[index].model_copy(update={"content": json.dumps(stub, ensure_ascii=False)})
        if receipt is not None:
            offloaded_receipts.append(receipt)
        else:
            offloaded_restores.append(output[index].tool_call_id)

    for item in consumed:
        apply(item)
    if fits is None:
        for item in originals + slices:
            apply(item)
    elif not fits(output):
        for item in originals + slices:
            apply(item)
            if fits(output):
                break
    if report is not None:
        retained = {(m.tool_call_id, _digest(m.content.encode("utf-8"))) for m in output
                    if m.role == "tool" and m.content and m.tool_call_id in receipt_calls}
        report["offloaded_references"] = [r["reference"] for r in offloaded_receipts]
        report["offloaded_restore_calls"] = offloaded_restores
        report["hidden_receipts"] = [r for r in receipts if (r["tool_call_id"], r["sha256"]) not in retained]
    return output
