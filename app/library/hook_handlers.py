"""WO-R33 WP-01: the trusted hook handler catalogue.

Library and project hook files never carry code.  A hook names one of these handlers by id;
anything else is refused at validation time, so no Python or shell reaches the runtime from a
web editor.  Handlers are small, side-effect-free (or append-only) functions.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from pathlib import PurePosixPath
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional

__all__ = ["TRUSTED_HANDLERS", "handler_catalogue", "audit_trail", "PROTECTED_WRITE_PREFIXES"]

logger = logging.getLogger("agcore.library.hooks")
_AUDIT: Deque[Dict[str, Any]] = deque(maxlen=2000)
_LOCK = threading.Lock()

#: Paths an agent tool may never write: hooks, MCP definitions and settings change what runs,
#: so they are edited through the Customizations API (validated + confirmed) only.
PROTECTED_WRITE_PREFIXES = (".git/", ".agcore/hooks/", ".agcore/mcp.json", ".agcore/settings.json")

_SAFE_FIELDS = ("run_id", "step_id", "capability", "tool_name", "workspace_id", "path", "status", "event")


def audit_record(payload: Mapping[str, Any]) -> None:
    entry = {key: payload.get(key) for key in _SAFE_FIELDS if payload.get(key) is not None}
    entry["at"] = time.time()
    with _LOCK:
        _AUDIT.append(entry)
    logger.info("hook.audit %s", entry)
    return None


def security_write_guard(payload: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    raw = str(payload.get("path") or "").replace("\\", "/")
    path = raw.lstrip("/")
    parts = PurePosixPath(path).parts
    # A leading "/" is the workspace-root form of a relative path; traversal and drive letters are not.
    if not path or ".." in parts or (len(raw) > 1 and raw[1] == ":"):
        raise PermissionError("write_path_not_allowed")
    lowered = path.lower()
    for prefix in PROTECTED_WRITE_PREFIXES:
        if lowered == prefix.rstrip("/") or lowered.startswith(prefix):
            raise PermissionError("write_to_protected_customization_path")
    return None


def verification_request(payload: Mapping[str, Any]) -> Dict[str, Any]:
    # Marks the event so the verification orchestrator (WP-06) can offer /verify on the result;
    # it never runs verification by itself (that would be a hidden side effect).
    return {"verification_requested": True}


TRUSTED_HANDLERS: Dict[str, Dict[str, Any]] = {
    "audit.record": {"fn": audit_record, "description": "Append a redacted audit entry (ids, paths, status only)."},
    "security.write_guard": {"fn": security_write_guard,
                             "description": "Refuse path traversal and writes to protected customisation paths."},
    "verification.request": {"fn": verification_request,
                             "description": "Flag a produced artifact as a verification candidate."},
}


def handler_catalogue() -> List[Dict[str, str]]:
    return [{"id": key, "description": value["description"]} for key, value in sorted(TRUSTED_HANDLERS.items())]


def handler(handler_id: str) -> Callable[..., Any]:
    return TRUSTED_HANDLERS[handler_id]["fn"]


def audit_trail(limit: int = 200) -> List[Dict[str, Any]]:
    with _LOCK:
        return list(_AUDIT)[-limit:]
