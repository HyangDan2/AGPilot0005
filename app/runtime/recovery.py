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
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DENIAL_CODES = {"forbidden", "permission_denied", "access_denied", "capability_denied"}
TARGET_KEYS = ("file_id", "document_id", "doc_id", "workspace_id", "artifact_id", "path")

RECOVERY: Dict[str, str] = {
    "index_not_ready": "read the original: workspace_read_file with mode=direct_parse",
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


def screen(traces: Sequence[Any], calls: Sequence[Any]) -> Tuple[List[Any], List[Dict[str, Any]]]:
    """Split ``calls`` into (to_execute, refused). ``refused`` items carry call, code, payload."""
    failed: Dict[str, Optional[str]] = {}
    denied: Dict[Tuple[str, str], str] = {}
    for trace in traces or ():
        if getattr(trace, "status", None) != "failed":
            continue
        args = getattr(trace, "arguments", None) or {}
        code = getattr(trace, "error_code", None)
        failed[fingerprint(trace.tool_name, args)] = code
        if code in DENIAL_CODES:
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
        if key in failed:
            previous = failed[key]
            refused.append({"call": call, "code": "repeated_failure", "payload": {
                "error": True, "code": "repeated_failure", "previous_code": previous,
                "message": "this exact call already failed in this run and was not repeated",
                "recovery": RECOVERY.get(previous or "", "change the arguments or report the failure"),
            }})
            continue
        execute.append(call)
    return execute, refused
