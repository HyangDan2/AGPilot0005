"""Evidence coverage for durable document analyses (WO-INT-03 FIX-02, KI-05).

The agent-run path already reports ``evidence_coverage`` / ``missing_references`` /
``partial_reasons`` / ``sources``; the analysis snapshot did not, so a refreshed or restored
analysis lost *why* it was partial.  Everything here is derived from the persisted ``Task``
(``document_ids``, ``selected_keys``, ``evidence``, ``status``, ``error_code``), so the REST
snapshot, the SSE ``analysis.snapshot`` stream and a post-restart reload all report the same thing.
"""

from __future__ import annotations

from typing import Any, Dict, List

from app.core.session_attachments import is_session_attachment
from app.knowledge.references import (
    CoverageStatus,
    DocumentReference,
    EvidenceEntry,
    ReferenceSourceType,
    compute_coverage,
)

_TERMINAL_INCOMPLETE = {"partial", "paused", "failed", "cancelled"}


def _source_type(document_id: str) -> ReferenceSourceType:
    if is_session_attachment(document_id):
        return ReferenceSourceType.SESSION_ATTACHMENT
    return ReferenceSourceType.AGTOOLS_DOCUMENT


def _reason(task, read: int, selected: int) -> str:
    if task.error_code:
        return task.error_code
    if task.status == "cancelled":
        return "cancelled"
    if task.status == "paused":
        return "paused"
    if selected and read < selected:
        return "incomplete_read"
    return "not_read"


def _entries(task) -> List[EvidenceEntry]:
    selected_by_doc: Dict[str, int] = {}
    for key in task.selected_keys:
        doc_id = key.split("/", 1)[0]
        selected_by_doc[doc_id] = selected_by_doc.get(doc_id, 0) + 1
    evidence_by_doc: Dict[str, list] = {}
    for item in task.evidence.values():
        evidence_by_doc.setdefault(item.doc_id, []).append(item)

    entries: List[EvidenceEntry] = []
    for doc_id in task.document_ids:
        evidence = evidence_by_doc.get(doc_id, [])
        selected = selected_by_doc.get(doc_id, 0)
        read = len(evidence)
        # A document is covered once every chunk selected for it was read. With no selection yet
        # (planning, or a plan that did not need this document) any read evidence counts.
        complete = read > 0 and (selected == 0 or read >= selected)
        if complete:
            status = CoverageStatus.COVERED
        elif task.status == "failed" and read == 0:
            status = CoverageStatus.FAILED
        else:
            status = CoverageStatus.MISSING
        pages = sorted({int(item.source.get("page")) for item in evidence if str(item.source.get("page", "")).isdigit()})
        reference = DocumentReference(
            source_type=_source_type(doc_id),
            document_id=doc_id,
            name=(task.document_titles or {}).get(doc_id, ""),
        )
        entries.append(
            EvidenceEntry(
                reference=reference,
                status=status,
                reads=read,
                chunks=sorted(item.chunk_id for item in evidence),
                pages=pages,
                missing_reason=None if complete else _reason(task, read, selected),
                last_error_code=None if complete else task.error_code,
            )
        )
    return entries


def analysis_evidence(task) -> Dict[str, Any]:
    """Fields merged into the public analysis snapshot. Empty when no document was requested."""
    if not task.document_ids:
        return {}
    coverage = compute_coverage(_entries(task))
    report = coverage.for_report()
    in_progress = task.status not in _TERMINAL_INCOMPLETE and task.status not in ("completed", "needs_input")
    return {
        "evidence_coverage": report,
        "missing_references": [] if in_progress else report["missing_references"],
        "partial_reasons": {} if in_progress else report["reasons"],
        "sources": [
            {
                "kind": entry.reference.source_type.value,
                "id": entry.reference.document_id,
                "title": entry.reference.name or entry.reference.document_id,
                "status": "available" if entry.status is CoverageStatus.COVERED else "missing",
                "reason": entry.missing_reason,
            }
            for entry in coverage.entries
        ],
    }
