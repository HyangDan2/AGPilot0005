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
}


def fingerprint(name: str, arguments: Any) -> str:
    try:
        canonical = json.dumps(arguments or {}, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        canonical = repr(arguments)
    return name + "\x00" + canonical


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
    if code in ("invalid_arguments", "invalid_request", "cursor_invalid"):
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

    try:
        return to_wire_name(str(name or ""))
    except Exception:  # noqa: BLE001 - an unknown name matches nothing
        return ""


def _read_file_name(like: str) -> str:
    """``workspace_read_file`` in the naming style of ``like`` (canonical ``workspace.read_file``)."""
    return "workspace.read_file" if "." in (like or "") else "workspace_read_file"


def recovery_read(trace):
    """Derive a read-only recovery proposal from a previously validated call's scope."""
    if trace is None or trace.status != 'failed':
        return None
    code, name, args = trace.error_code, trace.tool_name, dict(trace.arguments or {})
    capability = _capability(name)
    if code == 'index_not_ready' and capability in {'workspace_read_file','workspace_retrieve'}:
        lookup = {k:args[k] for k in ('workspace_id','file_id','path') if args.get(k)}
        return (_read_file_name(name),{**lookup,'mode':'auto'}) if lookup.get('workspace_id') and len(lookup)>1 else None
    if code in {'stale_reference','cursor_invalid'} and capability == 'workspace_read_file' and args.get('cursor'):
        args.pop('cursor')
        return (name,args)
    if code in _AMBIGUOUS and _workspace_write(capability):
        locator = {k:args[k] for k in ('workspace_id','file_id','path') if args.get(k)}
        return (_read_file_name(name),{**locator,'mode':'auto'}) if locator.get('workspace_id') and len(locator)>1 else None
    if code in _IDENTICAL_READ_RETRY and not _workspace_write(capability) and os.environ.get('AGCORE_RESULT_AWARE_RECOVERY_ENABLED','').lower() in {'1','true','yes'}:
        return name,args
    return None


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
    failed: Dict[str, Optional[str]] = {}
    attempts: Dict[str, int] = {}
    retry_enabled = os.environ.get("AGCORE_RESULT_AWARE_RECOVERY_ENABLED", "").lower() in {"1", "true", "yes"}
    denied: Dict[Tuple[str, str], str] = {}
    denied_resources = {}
    unresolved_writes = set()
    unresolved_resources = set()
    unresolved_workspaces = set()
    batch_writes = set()
    for trace in traces or ():
        args = getattr(trace, "arguments", None) or {}
        key = fingerprint(trace.tool_name, args)
        attempts[key] = attempts.get(key, 0) + 1
        if getattr(trace, "status", None) != "failed":
            continue
        code = getattr(trace, "error_code", None)
        failed[key] = code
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
        if key in failed:
            previous = failed[key]
            if (
                (retry_enabled and not write and previous in _IDENTICAL_READ_RETRY)
                or (not write and previous in {"transient_backend", "rate_limited"})
            ) and attempts[key] == 1:
                attempts[key] += 1
                execute.append(call)
                continue
            refused.append({"call": call, "code": "repeated_failure", "payload": {
                "error": True, "code": "repeated_failure", "previous_code": previous,
                "message": "this exact call already failed in this run and was not repeated",
                "recovery": RECOVERY.get(previous or "", "change the arguments or report the failure"),
            }})
            continue
        if write and write_identity in batch_writes:
            refused.append({'call': call, 'code': 'duplicate_batch_write', 'payload': {
                'error': True, 'code': 'duplicate_batch_write'}})
            continue
        if write:
            batch_writes.add(write_identity)
        execute.append(call)
    return execute, refused
