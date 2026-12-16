"""Bounded failure recovery for tool calls (WO-UAT-01 WP-05).

The model decides what to call next, but two transitions are enforced here, deterministically:

1. **No identical retry.** A call whose tool name and arguments equal a call that already failed
   in this run is not executed again; the model gets ``repeated_failure`` with the original code
   and the recovery the original error suggested. A recovery therefore always means *different*
   arguments (``mode=direct_parse``, a fresh read without the stale cursor, vision, ...).
2. **No way around a permission denial.** After ``forbidden`` / ``permission_denied`` /
   ``access_denied`` / ``capability_denied`` on a target (file, document, workspace), every later
   call naming that target - through any tool - is refused with ``access_denied_stop``.

The recovery table is the contract the error codes promise (see the reader module).
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DENIAL_CODES = {"forbidden", "permission_denied", "access_denied", "capability_denied"}
RETRYABLE_CODES = {"tool_timeout", "upstream_timeout", "temporarily_unavailable", "index_not_ready", "stale_reference", "transient_backend", "rate_limited"}
_IDENTICAL_READ_RETRY = {"tool_timeout", "upstream_timeout", "temporarily_unavailable"}
_AMBIGUOUS = {"tool_timeout", "upstream_timeout", "execution_error"}
TARGET_KEYS = ("file_id", "document_id", "doc_id", "workspace_id", "artifact_id", "path")

RECOVERY: Dict[str, str] = {
    "index_not_ready": "read the original: workspace_read_file with mode=auto (raw text or direct_parse)",
    "no_search_results": "read the document directly instead of concluding it lacks the content",
    "text_not_available": "the page has no text layer: use the vision capability for that page",
    "stale_reference": "the file changed: read it again from the start without the old cursor",
    "cursor_invalid": "read again without the cursor (or with a cursor from this file's latest read)",
    "parser_failed": "try mode=indexed_chunks if the index is ready; otherwise report the failure",
    "vision_unavailable": "say plainly that the image was not analysed; do not describe it",
    # U2.6 FC-04: the document exists; only the named section does not (spreadsheet sheets are sections)
    "section_not_found": "this document has no such section: list its sections with document.get_outline, "
                         "then read one that exists (do not reuse this section_id)",
}


HINT_LIMIT = 2  # WO-B01-S02 U2.6 PRE-GATE FIX-02: recovery hints per identical failing request in one run
STOP_CODE = "recovery_limit_exceeded"
# Failures the contract never lets a retry fix: the first one is final (fail-closed, no second hint).
NONRECOVERABLE_CODES = DENIAL_CODES | {
    "access_denied_stop", "revision_conflict", "content_conflict", "scope_mismatch", "path_outside_allowed_root",
    "symlink_escape", "file_not_found", "not_found", "reference_not_found", "attachment_not_found",
    "attachment_deleted", "attachment_detached", "workspace_not_found", "workspace_closed",
}


def _canonical_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _canonical_value(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(v) for v in value]
    if isinstance(value, str):
        return value.strip()
    return value


def fingerprint(name: str, arguments: Any) -> str:
    """Identity of a request: canonical capability + normalised arguments (key order, namespace spelling,
    null-valued keys and surrounding whitespace do not make a different request)."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (TypeError, ValueError):
            pass
    try:
        canonical = json.dumps(_canonical_value(arguments or {}), sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        canonical = repr(arguments)
    return (_capability(name) or str(name or "")) + "\x00" + canonical


def _targets(arguments: Dict[str, Any]) -> Iterable[Tuple[str, str]]:
    for key in TARGET_KEYS:
        value = (arguments or {}).get(key)
        if isinstance(value, str) and value:
            # workspace_id alone is a container, not a target; it only counts with nothing narrower
            if key == "workspace_id" and any((arguments or {}).get(k) for k in TARGET_KEYS if k != "workspace_id"):
                continue
            yield key, value


def _workspace_write(name: str) -> bool:
    from app.workspace.tools import WorkspaceToolAdapter

    spec = WorkspaceToolAdapter.tool_spec(name)
    return bool(spec and spec.get("side_effects") not in (None, "none"))


def result_class(code: Optional[str], content: str = "") -> str:
    if code in DENIAL_CODES or code == "access_denied_stop":
        return "permission_denied"
    if code in RETRYABLE_CODES:
        return "retryable_error"
    if code in ("invalid_arguments", "invalid_request", "cursor_invalid", "section_not_found"):
        return "invalid_argument"
    if code in ("artifact_verification_required", "verification_failed"):
        return "verification_failed"
    if code in ("vision_unavailable", "capability_unavailable", "tool_not_found"):
        return "capability_unavailable"
    if code == "no_search_results":
        return "insufficient_evidence"
    if code:
        return "permanent_error"
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        return "success"
    if isinstance(data, dict):
        result = data.get('result') if isinstance(data.get('result'), dict) else data
        if result.get('no_search_results') or result.get('status') == 'insufficient_documents':
            return "insufficient_evidence"
        if result.get('status') == 'partial' or result.get('truncated'):
            return "partial"
    return "success"


def _capability(name: str) -> str:
    """HF02-B2 (WO-B01-S02 U2.4): compare by canonical capability, not by the bare name."""
    from app.gateway.wire import to_wire_name

    name = str(name or "")
    if name.startswith("builtin."):  # HF02 FIX-03: pre-HF02 spelling of the same capability
        name = name[len("builtin."):]
    try:
        return to_wire_name(name)
    except Exception:  # noqa: BLE001 - an unknown name matches nothing
        return ""


def _read_file_name(like: str) -> str:
    """``workspace_read_file`` in the naming style of ``like`` (canonical ``workspace.read_file``)."""
    return "workspace.read_file" if "." in (like or "") else "workspace_read_file"


def _visible(candidates: Sequence[str], like: str, visible: Optional[Iterable[str]]) -> List[str]:
    """``candidates`` (canonical names) the model was actually offered, in the naming style of ``like``."""
    offered = {_capability(item) for item in (visible or ())}
    dotted = "." in (like or "")
    return [c if dotted else c.replace(".", "_") for c in candidates if _capability(c) in offered]


def recovery_suggestion(trace, context: Optional[Dict[str, Any]] = None,
                        visible: Optional[Iterable[str]] = None) -> Optional[Dict[str, Any]]:
    """A recovery *suggestion* for the model (FIX-02). The system never turns it into a call: the model
    decides whether to recover, with which tool, target and arguments.

    U2.6-HF01: ``context`` is the failure's canonical context and ``visible`` the tool names the model was
    offered; a suggestion names only offered tools (none offered -> no tool suggestion)."""
    if trace is None or getattr(trace, "status", None) != "failed":
        return None
    code, name, args = trace.error_code, trace.tool_name, dict(trace.arguments or {})
    capability = _capability(name)
    reason = str((context or {}).get("reason") or "")
    if code == "invalid_request" and reason == "reference_type_mismatch" \
            and (context or {}).get("reference_type") == "session_attachment":
        tools = _visible(("document.search", "document.get_outline", "document.read_chunk"), name, visible)
        if tools:
            return {"tools": tools, "change": "this id is a session attachment: read it with a document tool, "
                                              "giving the same id as doc_id"}
        return None
    if code == "invalid_request" and reason == "reference_type_mismatch" \
            and (context or {}).get("reference_type") == "workspace_file":
        # CLOSE-02 U02-c: symmetric to the attachment case above.
        tools = _visible(("workspace.read_file", "workspace.retrieve"), name, visible)
        if tools:
            return {"tools": tools, "change": "this id is a workspace file: read it with workspace_read_file, giving "
                                              "the same id as file_id (or its path)"}
        return None
    if code == "invalid_request" and reason == "chunk_not_found" and capability.startswith("document_"):
        tools = _visible(("document.search",), name, visible)
        if tools:
            return {"tools": tools, "change": "use a chunk_id returned for this document (results[].chunk_id of a "
                                              "search); an outline section_id is not a chunk_id"}
        return None
    if code == "text_not_available" and reason == "no_text_layer" and capability.startswith("document_"):
        return {"change": "this document has no text layer: say its text could not be read and do not describe "
                          "its content"}
    if code == "index_not_ready" and capability in {"workspace_read_file", "workspace_retrieve"}:
        return {"tool": _read_file_name(name), "change": "read the original with mode=auto"}
    if code in {"stale_reference", "cursor_invalid"} and args.get("cursor"):
        return {"tool": name, "change": "drop the cursor and read from the start"}
    if code == "section_not_found" and capability.startswith("document_"):
        return {"tool": "document.get_outline" if "." in str(name) else "document_get_outline",
                "change": "list the sections, then read an existing section_id"}
    if code in _AMBIGUOUS and _workspace_write(capability):
        return {"tool": _read_file_name(name), "change": "read the latest revision before any other write"}
    return None


def failure_counts(traces: Sequence[Any]) -> Dict[str, Tuple[int, Optional[str]]]:
    """Consecutive failures per request fingerprint in this run (a success resets the count)."""
    counts: Dict[str, Tuple[int, Optional[str]]] = {}
    for trace in traces or ():
        key = fingerprint(trace.tool_name, getattr(trace, "arguments", None) or {})
        if getattr(trace, "status", None) == "failed":
            previous = counts.get(key, (0, None))
            code = getattr(trace, "error_code", None)
            # a refusal keeps the original cause, so the hint and the stop report name it
            cause = previous[1] if code in ("repeated_failure", STOP_CODE) and previous[1] else code
            counts[key] = (previous[0] + 1, cause)
        else:
            counts.pop(key, None)
    return counts


def recovery_block(code: Optional[str], count: int, suggestion: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The model-facing recovery hint for the ``count``-th identical failure (1 or 2)."""
    final = code in NONRECOVERABLE_CODES or count >= HINT_LIMIT
    block: Dict[str, Any] = {
        "hint": ("this failure is not recoverable by retrying; report it to the user"
                 if code in NONRECOVERABLE_CODES else RECOVERY.get(code or "", "change the arguments or report the failure")),
        "attempt": count,
        "hint_limit": HINT_LIMIT,
        "final": final,
        "on_repeat": "the run stops without another call" if final else "one more hint, then the run stops",
    }
    if suggestion and code not in NONRECOVERABLE_CODES:
        block["suggestion"] = suggestion
    return block


def workspace_target(arguments: dict, scope) -> tuple[str, str] | None:
    workspace = arguments.get('workspace_id')
    if scope is None or not isinstance(workspace, str) or not workspace:
        return None
    locator = {k: arguments[k] for k in ('file_id', 'path') if isinstance(arguments.get(k), str) and arguments[k]}
    if not locator:
        return None
    from app.workspace.manager import WorkspaceFailure
    from app.workspace.runtime import get_runtime
    from app.workspace.tools import resolve_file

    try:
        return workspace, resolve_file(get_runtime().manager, workspace, scope, **locator).file_id
    except WorkspaceFailure:
        return None


def screen(traces: Sequence[Any], calls: Sequence[Any], *, scope=None, identities=None) -> Tuple[List[Any], List[Dict[str, Any]]]:
    """Split ``calls`` into (to_execute, refused). ``refused`` items carry call, code, payload."""
    counts = failure_counts(traces)
    retried_in_batch: set = set()
    retry_enabled = os.environ.get("AGCORE_RESULT_AWARE_RECOVERY_ENABLED", "").lower() in {"1", "true", "yes"}
    denied: Dict[Tuple[str, str], str] = {}
    denied_resources = {}
    unresolved_writes = set()
    unresolved_resources = set()
    unresolved_workspaces = set()
    batch_writes = set()
    for trace in traces or ():
        args = getattr(trace, "arguments", None) or {}
        if getattr(trace, "status", None) != "failed":
            continue
        code = getattr(trace, "error_code", None)
        identity = getattr(trace, '_workspace_target', None)
        if code in _AMBIGUOUS and _workspace_write(trace.tool_name):
            unresolved_writes.update((args.get('workspace_id'), item) for item in _targets(args))
            if identity:
                unresolved_resources.add(identity)
            elif args.get('workspace_id'):
                unresolved_workspaces.add(args['workspace_id'])
        if code in DENIAL_CODES:
            if identity:
                denied_resources[identity] = code
            for target in _targets(args):
                denied[target] = code

    execute, refused = [], []
    for call in calls:
        name = call.function.name
        try:
            raw = call.function.arguments
            args = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except (TypeError, ValueError):
            execute.append(call)  # the dispatcher reports malformed arguments itself
            continue
        workspace = args.get('workspace_id') if isinstance(args, dict) else None
        identity = workspace_target(args, scope) if workspace else None
        if identities is not None and identity is not None:
            identities[call.id] = identity
        if identity in denied_resources:
            refused.append({'call': call, 'code': 'access_denied_stop', 'payload': {
                'error': True, 'code': 'access_denied_stop', 'previous_code': denied_resources[identity]}})
            continue
        hit = next((t for t in _targets(args if isinstance(args, dict) else {}) if t in denied), None)
        if hit is not None:
            refused.append({"call": call, "code": "access_denied_stop", "payload": {
                "error": True, "code": "access_denied_stop", "previous_code": denied[hit],
                "message": "access to this target was denied earlier in this run; do not try another tool "
                           "or path for it. Tell the user it is not accessible.",
                "target": {hit[0]: hit[1]},
            }})
            continue
        key = fingerprint(name, args)
        write = bool(workspace) and _workspace_write(name)
        write_identity = identity or (workspace, ('path', args['path'].casefold()) if write and isinstance(args.get('path'),str) else None)
        if write and (workspace in unresolved_workspaces or identity in unresolved_resources or any(
            (workspace, item) in unresolved_writes for item in _targets(args)
        )):
            refused.append({"call":call, "code":"write_outcome_unconfirmed", "payload":{
                "error":True, "code":"write_outcome_unconfirmed", "message":"A previous write may have completed. "
                "Read the latest revision or report the unconfirmed outcome before another write."}})
            continue
        count, previous = counts.get(key, (0, None))
        if key in retried_in_batch:
            # the same request is already being retried in this batch: not a new attempt, not dispatched twice
            refused.append({"call": call, "code": "repeated_failure", "payload": {
                "error": True, "code": "repeated_failure", "previous_code": previous,
                "message": "an identical call is already being retried in this batch"}})
            continue
        if count >= HINT_LIMIT or (count and previous in NONRECOVERABLE_CODES):
            # FIX-02 §2.3: the limit is spent; nothing more is dispatched and the run stops.
            refused.append({"call": call, "code": STOP_CODE, "terminal": True, "payload": {
                "error": True, "code": STOP_CODE, "previous_code": previous, "attempts": count + 1,
                "message": "this request already failed and its recovery hints are spent; the run stops",
            }})
            continue
        if count:
            if (
                (retry_enabled and not write and previous in _IDENTICAL_READ_RETRY)
                or (not write and previous in {"transient_backend", "rate_limited"})
            ):
                execute.append(call)  # one transport-level retry; if it fails, its trace counts as attempt 2
                retried_in_batch.add(key)
                continue
            refused.append({"call": call, "code": "repeated_failure", "payload": {
                "error": True, "code": "repeated_failure", "previous_code": previous,
                "message": "this exact call already failed in this run and was not repeated",
                "recovery": recovery_block(previous, count + 1),
            }})
            counts[key] = (count + 1, previous)
            continue
        if write and write_identity in batch_writes:
            refused.append({'call': call, 'code': 'duplicate_batch_write', 'payload': {
                'error': True, 'code': 'duplicate_batch_write'}})
            continue
        if write:
            batch_writes.add(write_identity)
        execute.append(call)
    return execute, refused
