"""Attachment orphan GC: report-only dry run (WO-B01-S03 U3.5, Contract Lock §7, PO C-2).

There is no delete path in this module. TTL auto-delete is off and physical deletion is not
approved; the report lists candidates and every protected document with the reason it is protected.

A document is a candidate only if ALL hold:
1. older than ``grace_period`` (creation time known);
2. no valid workspace / session / attachment reference;
3. upload, binding, parsing and indexing are not in progress;
4. session restore / recovery is not in progress;
5. no active run or in-flight operation uses it;
6. the AGCore attachment registry AND the AGTools document state both say it is unreferenced.
Anything unknown (creation time, reference state) is excluded. The report is deterministic, so two
runs over the same state are identical.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

GC_MODE = "report_only"
TTL_AUTO_DELETE = False
DEFAULT_GRACE_SECONDS = 86_400
MIN_GRACE_SECONDS = 3_600
IN_PROGRESS_AGTOOLS = {"queued", "pending", "processing", "parsing", "indexing", "uploading", "deleting"}
IN_PROGRESS_PARSE = {"queued", "processing", "deleting"}


def grace_seconds(env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    raw = (env if env is not None else os.environ).get("AGCORE_ATTACHMENT_GC_GRACE_SECONDS", "")
    try:
        value = int(raw) if str(raw).strip() else DEFAULT_GRACE_SECONDS
    except ValueError:
        value = DEFAULT_GRACE_SECONDS
    return {"grace_seconds": max(MIN_GRACE_SECONDS, value), "configured": raw or None,
            "clamped": value < MIN_GRACE_SECONDS}


def _epoch(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
    return None


def registry_rows(path: str) -> List[Dict[str, Any]]:
    """Read-only snapshot of the attachment registry (no write, no schema change)."""

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM session_attachment ORDER BY row_id")]
    finally:
        conn.close()


def report(*, now: float, grace: int, registry: Iterable[Mapping[str, Any]],
           agtools_documents: Iterable[Mapping[str, Any]], agtools_referenced: Mapping[str, Optional[bool]],
           active_document_ids: Set[str] = frozenset(), recovery_in_progress: bool = False) -> Dict[str, Any]:
    """Build the dry-run report. ``agtools_referenced[doc] is None`` means unknown (excluded)."""

    rows_by_doc: Dict[str, List[Mapping[str, Any]]] = {}
    untracked: List[Dict[str, Any]] = []
    for row in registry:
        doc = row.get("upstream_document_id")
        if doc:
            rows_by_doc.setdefault(doc, []).append(row)
        elif row.get("orphan_untracked") or row.get("upload_state") == "uploading":
            untracked.append({"row_id": row.get("row_id"), "upload_state": row.get("upload_state"),
                              "reason": "no_upstream_document_id"})
    candidates: List[Dict[str, Any]] = []
    protected: List[Dict[str, Any]] = []
    for document in sorted(agtools_documents, key=lambda d: str(d.get("document_id"))):
        doc = str(document.get("document_id"))
        reasons: List[str] = []
        created = _epoch(document.get("created_at"))
        rows = rows_by_doc.get(doc, [])
        if recovery_in_progress:
            reasons.append("recovery_in_progress")
        if created is None:
            reasons.append("created_at_unknown")
        elif now - created <= grace:
            reasons.append("within_grace_period")
        if any(r.get("lifecycle") in ("active", "detached") for r in rows):
            reasons.append("session_attachment_reference")
        if any(r.get("upload_state") == "uploading" for r in rows):
            reasons.append("upload_in_progress")
        if any((r.get("parse_status") or "") in IN_PROGRESS_PARSE for r in rows):
            reasons.append("parse_or_delete_in_progress")
        if any(r.get("physical_delete") == "pending" for r in rows):
            reasons.append("physical_delete_pending")
        if str(document.get("status") or "").lower() in IN_PROGRESS_AGTOOLS:
            reasons.append("agtools_processing")
        if doc in active_document_ids:
            reasons.append("active_run_or_operation")
        referenced = agtools_referenced.get(doc)
        if referenced is None:
            reasons.append("agtools_reference_unknown")
        elif referenced:
            reasons.append("agtools_reference")
        entry = {"document_id": doc, "created_at": document.get("created_at"), "status": document.get("status"),
                 "registry_rows": len(rows)}
        if reasons:
            protected.append({**entry, "protected_by": reasons})
        else:
            candidates.append({**entry, "candidate_because": [
                "older_than_grace_period", "no_session_or_attachment_reference", "no_upload_parse_index_in_progress",
                "no_recovery_in_progress", "no_active_use", "registry_and_agtools_unreferenced"]})
    return {"mode": GC_MODE, "ttl_auto_delete": TTL_AUTO_DELETE, "deleted": 0, "grace_seconds": grace,
            "candidates": candidates, "protected": protected, "untracked_registry_rows": untracked,
            "counts": {"documents": len(candidates) + len(protected), "candidates": len(candidates),
                       "protected": len(protected), "untracked_registry_rows": len(untracked)}}
