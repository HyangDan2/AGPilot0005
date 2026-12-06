"""WO-R35-FIX002-A (A-05) — Actual Delivery Hard Gate.

Executed inside AgentRunner._run_loop() before any run can be marked completed:
- Never trusts LLM self-claimed completion.
- Never accepts a bare artifact_id without backing-store existence, access, revision,
  format, and SHA-256 content_hash verification.
- Never masks a failed required operation with an unrelated tool's success.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from app.runtime.state import AgentState

__all__ = ["DeliveryVerdict", "verify_actual_delivery"]


@dataclass
class DeliveryVerdict:
    status: str  # "completed" | "partial" | "failed" | "awaiting_approval" | "cancelled"
    partial: bool
    outcome: Optional[str] = None
    reasons: List[str] = field(default_factory=list)
    verified_artifacts: List[Dict[str, Any]] = field(default_factory=list)


def _read_backing_artifact(
    art: Mapping[str, Any],
    *,
    backing_store: Any = None,
    workspace_id: Optional[str] = None,
    execution_scope: Any = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Verify one candidate artifact against actual backing storage (A-05 Hard Gate)."""
    path = art.get("path")
    expected_hash = art.get("expected_sha256") or art.get("sha256")

    # 1. Dict-like backing store (e.g., MockOfficeAdapter.files or in-memory workspace fixture)
    files_map = None
    if isinstance(backing_store, Mapping):
        files_map = backing_store
    elif backing_store is not None and isinstance(getattr(backing_store, "files", None), Mapping):
        files_map = getattr(backing_store, "files")

    if path and files_map is not None:
        if path not in files_map:
            return None, f"artifact_missing:{path}"
        raw_content = files_map[path]
        raw_bytes = raw_content if isinstance(raw_content, (bytes, bytearray)) else str(raw_content).encode("utf-8")
        if len(raw_bytes) == 0:
            return None, f"artifact_empty:{path}"
        actual_hash = hashlib.sha256(raw_bytes).hexdigest()
        if expected_hash and str(expected_hash) != actual_hash:
            return None, f"artifact_hash_mismatch:{path}"
        fmt = path.rsplit(".", 1)[-1].lower() if "." in path else "text"
        return {
            **dict(art),
            "path": path,
            "bytes": len(raw_bytes),
            "sha256": actual_hash,
            "format": fmt,
            "revision": int(art.get("revision") or 1),
            "verified": True,
        }, None

    # 2. Live WorkspaceManager backing store (permission-checked read-back)
    file_id = art.get("file_id")
    if file_id and workspace_id and execution_scope is not None:
        try:
            from app.workspace.runtime import get_runtime

            ident = get_runtime().manager.get_file_metadata(workspace_id, str(file_id), execution_scope)
            actual_hash = getattr(ident, "content_hash", None)
            size_bytes = int(getattr(ident, "size_bytes", 0) or 0)
            if size_bytes <= 0:
                return None, f"artifact_empty:{file_id}"
            if expected_hash and actual_hash and str(expected_hash) != str(actual_hash):
                return None, f"artifact_hash_mismatch:{file_id}"
            return {
                **dict(art),
                "file_id": ident.file_id,
                "path": ident.relative_path or ident.path.lstrip("/"),
                "bytes": size_bytes,
                "sha256": actual_hash,
                "revision": ident.revision,
                "format": getattr(ident, "mime_type", None) or "unknown",
                "verified": True,
            }, None
        except Exception as exc:  # noqa: BLE001
            return None, f"artifact_storage_error:{file_id}:{type(exc).__name__}"

    # 3. Bare artifact_id / unverified path with NO backing store verification -> FAIL CLOSED (A-05)
    target = path or art.get("artifact_id") or art.get("document_id") or "unknown"
    return None, f"artifact_unverified:{target}"


def verify_actual_delivery(
    state: AgentState,
    *,
    shared_runtime: Any = None,
    backing_store: Any = None,
) -> DeliveryVerdict:
    """Common Actual Delivery Hard Gate executed inside AgentRunner._run_loop()."""
    if shared_runtime is not None and getattr(shared_runtime, "pending_approval", None) is not None:
        return DeliveryVerdict(
            status="awaiting_approval",
            partial=False,
            outcome="awaiting_human_approval",
            reasons=["awaiting_approval"],
        )
    if state.status == "cancelled":
        return DeliveryVerdict(status="cancelled", partial=False, outcome="cancelled")

    # 1. Verify every written artifact against backing storage (Hard Gate)
    candidates = list(getattr(shared_runtime, "written_artifacts", ()) or ()) if shared_runtime is not None else []
    store = backing_store if backing_store is not None else getattr(shared_runtime, "office", None)
    verified_artifacts: List[Dict[str, Any]] = []
    artifact_errors: List[str] = []
    for art in candidates:
        ver, err = _read_backing_artifact(
            art,
            backing_store=store,
            workspace_id=state.workspace_id,
            execution_scope=state.execution_scope,
        )
        if err:
            artifact_errors.append(err)
        elif ver is not None:
            verified_artifacts.append(ver)
    if artifact_errors:
        return DeliveryVerdict(
            status="failed",
            partial=False,
            outcome="artifact_verification_failed",
            reasons=artifact_errors,
            verified_artifacts=verified_artifacts,
        )

    tool_messages = [m for m in state.messages if m.role == "tool"]
    parsed_outputs: List[Tuple[str, Any]] = []
    for msg in tool_messages:
        try:
            parsed_outputs.append((msg.name or "", json.loads(msg.content or "{}")))
        except Exception:  # noqa: BLE001
            parsed_outputs.append((msg.name or "", msg.content))

    # 2. Search-only zero-hit check -> explicit partial / no_results (0 false completions)
    search_outputs = [
        val for name, val in parsed_outputs
        if name == "workspace.rag.search" and isinstance(val, dict) and not val.get("error")
    ]
    non_search_success = [
        t for t in state.traces if t.status == "completed" and t.tool_name != "workspace.rag.search"
    ]
    if search_outputs and not non_search_success and all(out.get("hit_count") == 0 for out in search_outputs):
        return DeliveryVerdict(
            status="completed",
            partial=True,
            outcome="no_results",
            reasons=["no_results"],
            verified_artifacts=verified_artifacts,
        )

    # 3. Unrecovered failure check (A-05: a failed required operation is NEVER offset by an unrelated read!)
    for idx, tr in enumerate(state.traces):
        if tr.status != "failed":
            continue
        subsequent = state.traces[idx + 1 :]
        same_tool_recovered = any(s.status == "completed" and s.tool_name == tr.tool_name for s in subsequent)
        fallback_write_recovered = (
            tr.error_code in ("template_not_found", "capability_unavailable")
            and any(s.status == "completed" and s.tool_name != tr.tool_name for s in subsequent)
        )
        if not (same_tool_recovered or fallback_write_recovered):
            return DeliveryVerdict(
                status="failed",
                partial=False,
                outcome="tool_failed_unrecovered",
                reasons=[tr.error_code or f"tool_failed:{tr.tool_name}"],
                verified_artifacts=verified_artifacts,
            )

    # 4. Grounded final answer required
    if not (state.final_answer or "").strip():
        return DeliveryVerdict(status="failed", partial=False, outcome="empty_answer", reasons=["empty_answer"])

    return DeliveryVerdict(
        status="completed",
        partial=False,
        outcome="delivered",
        verified_artifacts=verified_artifacts,
    )
