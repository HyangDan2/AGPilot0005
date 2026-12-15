"""WO-B01-S05-UAT-HF01 (WP-F) · Strict User-Facing Output Projection Allowlist.

Prevents structured internal configuration, runtime metadata, credentials, or
verification/memory config dicts from leaking through user-facing SSE events or
API DTOs without censoring normal prose explanations or legitimate tool results.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

FORBIDDEN_INTERNAL_KEYS = frozenset({
    "verification_config",
    "memory_config",
    "internal_config",
    "internal_settings",
    "system_prompt",
    "raw_system_prompt",
    "raw_config",
    "proxy_secret",
    "trusted_proxy_secret",
    "loopback_token",
    "dta_token",
    "agtools_token",
    "api_key",
    "secret_key",
    "authorization",
    "provider_credentials",
    "tool_policy_raw",
    "env_vars",
})

ALLOWED_SSE_EVENTS = frozenset({
    "run.started",
    "run.thinking",
    "run.delta",
    "run.tool_call",
    "run.tool_result",
    "run.awaiting_approval",
    "run.awaiting_clarification",
    "run.steering",
    "run.task_state",
    "run.child",
    "run.workflow",
    "run.completed",
    "run.failed",
    "run.cancelled",
    "canvas.artifact.created",
    "canvas.artifact.updated",
    "canvas.artifact.deleted",
})


def strip_internal_metadata(value: Any, *, _depth: int = 0) -> Any:
    """Recursively remove forbidden internal configuration keys from structured dicts."""
    if _depth > 12:
        return value
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in value.items():
            if str(k).lower() in FORBIDDEN_INTERNAL_KEYS:
                continue
            cleaned[k] = strip_internal_metadata(v, _depth=_depth + 1)
        return cleaned
    if isinstance(value, list):
        return [strip_internal_metadata(item, _depth=_depth + 1) for item in value]
    return value


def sanitize_public_sse_payload(event_name: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Apply strict allowlist filtering to user-facing SSE event payloads.

    Returns None if the event type is not on the approved user-facing allowlist.
    """
    if event_name not in ALLOWED_SSE_EVENTS:
        return None
    if not isinstance(data, dict):
        return {}
    return strip_internal_metadata(data)
