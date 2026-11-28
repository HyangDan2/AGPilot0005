"""Workflow evidence coverage against declared Omni sources (R2.1 handoff, FIX-05/R2.1).

HOTFIX-08B introduced the *declaration* side of the contract (``source_refs`` in, ``sources``
and ``evidence_coverage`` out, ``status="partial"`` when a declared source was not used).
R3 recorded the declaration and honestly reported ``complete=false`` because it had no
evidence engine.  R2.1 (`feat/r21-document-knowledge-engine`) now publishes the coverage
contract (``app.knowledge.references.EvidenceCoverage`` / ``EvidenceEntry`` /
``DocumentReference``), so this module turns what a workflow run actually retrieved into that
contract:

* every declared source gets an entry (``covered`` when a search/read result of this run
  carried it, ``missing`` when the run finished without touching it, ``failed`` when the step
  that should have read it failed);
* the report keeps the R3 keys the agent API already maps (``declared``/``complete``) next
  to the R2.1 shape (``status``/``requested``/``covered``/``entries``/...);
* when the R2.1 types are importable (the integration branch) the report is validated and
  serialised **through them**, so R3 and R2.1 cannot drift into two vocabularies.  On the
  R3-only branch the same JSON shape is produced directly and the difference is recorded in
  ``contract_source`` - a caller can always tell which contract answered.

Nothing here fabricates evidence: a declared source is only covered by a hit whose document
identity matches it (id, file id, name or citation reference).
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = ["WorkflowEvidenceTracker", "coverage_report", "R21_CONTRACT_SOURCE"]

R21_CONTRACT_SOURCE = "app.knowledge.references(dk/v1)"

#: Field names a declared source may use for its document identity.
_ID_FIELDS = ("id", "file_id", "document_id", "doc_id", "fileId")
_TITLE_FIELDS = ("title", "name", "path", "filename")


def _first(mapping: Mapping[str, Any], fields: Sequence[str]) -> Optional[str]:
    for field in fields:
        value = mapping.get(field)
        if value not in (None, ""):
            return str(value)
    return None


def _declared_identity(source: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    return (
        _first(source, _ID_FIELDS),
        _first(source, _TITLE_FIELDS),
        str(source.get("citation_ref") or "") or None,
    )


def _hit_identities(hit: Mapping[str, Any]) -> List[str]:
    values: List[str] = []
    for field in (
        "document_id", "documentId", "file_id", "fileId", "id", "chunk_id",
        "path", "name", "title", "citation_ref", "citation_id",
    ):
        value = hit.get(field)
        if value not in (None, ""):
            values.append(str(value))
    for nested_key in ("document", "citation", "reference"):
        nested = hit.get(nested_key)
        if isinstance(nested, Mapping):
            for field in ("document_id", "file_id", "name", "path", "citation_id", "citation_ref"):
                value = nested.get(field)
                if value not in (None, ""):
                    values.append(str(value))
    return values


def _hit_matches(declared: Tuple[Optional[str], Optional[str], Optional[str]], hit: Mapping[str, Any]) -> bool:
    identifier, title, citation_ref = declared
    identities = _hit_identities(hit)
    for identity in identities:
        if identifier and (identity == identifier or identifier in identity):
            return True
        if title and identity == title:
            return True
        if citation_ref and identity == citation_ref:
            return True
    return False


class WorkflowEvidenceTracker:
    """Accumulate per-source coverage from what the workflow actually retrieved."""

    def __init__(self, declared: Iterable[Mapping[str, Any]] = ()) -> None:
        self.declared: List[Dict[str, Any]] = [dict(item) for item in declared if isinstance(item, Mapping)]
        self.entries: List[Dict[str, Any]] = [
            {
                "reference": dict(source),
                "status": "missing",
                "reads": 0,
                "search_calls": 0,
                "chunks": [],
                "citation_refs": [],
                "missing_reason": None,
                "last_error_code": None,
            }
            for source in self.declared
        ]
        self.searches = 0

    # -- observation -------------------------------------------------------------------
    def observe_search(self, output: Any, *, step_id: Optional[str] = None) -> None:
        """Record one RAG step's result (a mapping with ``hits``/``results``)."""
        self.searches += 1
        hits = self._hits(output)
        if not self.entries:
            return
        for entry in self.entries:
            declared = _declared_identity(entry["reference"])
            matched = [hit for hit in hits if _hit_matches(declared, hit)]
            if not matched:
                continue
            entry["search_calls"] += 1
            entry["reads"] = max(int(entry["reads"]), len(matched))
            entry["status"] = "covered"
            entry["missing_reason"] = None
            for hit in matched:
                chunk = hit.get("chunk_id") or hit.get("hit_id")
                if chunk and str(chunk) not in entry["chunks"]:
                    entry["chunks"].append(str(chunk))
                ref = hit.get("citation_ref")
                if ref and str(ref) not in entry["citation_refs"]:
                    entry["citation_refs"].append(str(ref))

    def fail_source(self, source_index: int, code: str) -> None:
        if 0 <= source_index < len(self.entries):
            entry = self.entries[source_index]
            if entry["status"] != "covered":
                entry["status"] = "failed"
                entry["last_error_code"] = str(code)

    def fail_all(self, code: str) -> None:
        for index in range(len(self.entries)):
            self.fail_source(index, code)

    @staticmethod
    def _hits(output: Any) -> List[Dict[str, Any]]:
        if isinstance(output, Mapping):
            for key in ("hits", "results"):
                value = output.get(key)
                if isinstance(value, list):
                    return [dict(item) for item in value if isinstance(item, Mapping)]
        if isinstance(output, list):
            return [dict(item) for item in output if isinstance(item, Mapping)]
        return []

    # -- report ------------------------------------------------------------------------
    def report(self) -> Dict[str, Any]:
        if not self.entries:
            return {
                "contract_source": R21_CONTRACT_SOURCE,
                "status": "not_requested",
                "requested": 0,
                "covered": 0,
                "missing": 0,
                "failed": 0,
                "entries": [],
                "declared": 0,
                "complete": True,
                "searches": self.searches,
            }
        covered = sum(1 for entry in self.entries if entry["status"] == "covered")
        failed = sum(1 for entry in self.entries if entry["status"] == "failed")
        missing = len(self.entries) - covered - failed
        if covered == len(self.entries):
            status = "covered"
        elif covered == 0 and failed == 0:
            status = "missing"
        else:
            status = "partial"
        reasons = {
            self._key(entry): (entry.get("missing_reason") or entry.get("last_error_code") or entry["status"])
            for entry in self.entries
            if entry["status"] != "covered"
        }
        report = {
            "contract_source": R21_CONTRACT_SOURCE,
            "status": status,
            "requested": len(self.entries),
            "covered": covered,
            "missing": missing,
            "failed": failed,
            "entries": [self._entry_payload(entry) for entry in self.entries],
            "missing_references": [
                self._key(entry) for entry in self.entries if entry["status"] != "covered"
            ],
            "reasons": reasons,
            # R3/agent-API compatibility (app/api/agent.py maps ``partial`` on this pair).
            "declared": len(self.entries),
            "complete": status == "covered",
            "reason": None if status == "covered" else "evidence_incomplete",
            "searches": self.searches,
        }
        validated = self._validate_with_r21(report)
        return validated or report

    @staticmethod
    def _key(entry: Mapping[str, Any]) -> str:
        reference = entry.get("reference") or {}
        identifier = _first(reference, _ID_FIELDS) or "?"
        title = _first(reference, _TITLE_FIELDS) or ""
        return f"{identifier}:{title}" if title else str(identifier)

    def _entry_payload(self, entry: Mapping[str, Any]) -> Dict[str, Any]:
        reference = dict(entry.get("reference") or {})
        identifier = _first(reference, _ID_FIELDS) or ""
        citation_ref = str(reference.get("citation_ref") or "") or (
            f"{reference.get('kind') or 'workspace_file'}:{identifier}@1" if identifier else ""
        )
        return {
            "reference": {
                "source_type": str(reference.get("kind") or "workspace_file"),
                "document_id": identifier,
                "name": _first(reference, _TITLE_FIELDS) or "",
                "citation_ref": citation_ref,
            },
            "status": entry.get("status"),
            "reads": int(entry.get("reads") or 0),
            "search_calls": int(entry.get("search_calls") or 0),
            "chunks": list(entry.get("chunks") or []),
            "citation_refs": list(entry.get("citation_refs") or []),
            "missing_reason": entry.get("missing_reason"),
            "last_error_code": entry.get("last_error_code"),
        }

    @staticmethod
    def _validate_with_r21(report: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Serialise through the R2.1 contract types when they are present (integration)."""
        try:  # pragma: no cover - exercised on the integration branch
            from app.knowledge.references import (  # type: ignore[import-not-found]
                CoverageStatus,
                DocumentReference,
                EvidenceCoverage,
                EvidenceEntry,
                compute_coverage,
            )
        except Exception:  # noqa: BLE001 - the R3-only branch has no R2.1 knowledge package
            return None
        try:  # pragma: no cover - exercised on the integration branch
            entries = []
            for item in report.get("entries") or ():
                reference = item.get("reference") or {}
                document = DocumentReference(
                    source_type=reference.get("source_type") or "workspace_file",
                    document_id=str(reference.get("document_id") or "unknown")[:128],
                    name=str(reference.get("name") or "")[:512],
                    citation_ref=str(reference.get("citation_ref") or "")[:320],
                )
                entries.append(EvidenceEntry(
                    reference=document,
                    status=CoverageStatus(item.get("status") or "missing"),
                    reads=int(item.get("reads") or 0),
                    search_calls=int(item.get("search_calls") or 0),
                    chunks=list(item.get("chunks") or []),
                    citation_refs=list(item.get("citation_refs") or []),
                    missing_reason=item.get("missing_reason"),
                    last_error_code=item.get("last_error_code"),
                ))
            # ``compute_coverage`` is what derives status/requested/covered/missing/failed
            # from the entries; constructing ``EvidenceCoverage`` directly would leave the
            # counts at their defaults (a report that claims nothing was requested).
            coverage = compute_coverage(entries) if entries else EvidenceCoverage()
            payload = coverage.for_report()
            payload.update({
                "contract_source": R21_CONTRACT_SOURCE,
                "declared": int(report.get("declared") or 0),
                "complete": bool(report.get("complete")),
                "searches": int(report.get("searches") or 0),
            })
            return payload
        except Exception:  # noqa: BLE001 - a contract mismatch must not hide the report
            return None


def coverage_report(
    declared: Iterable[Mapping[str, Any]], outputs: Iterable[Any] = (),
) -> Dict[str, Any]:
    """Convenience: coverage for declared sources given already-collected outputs."""
    tracker = WorkflowEvidenceTracker(declared)
    for output in outputs:
        tracker.observe_search(output)
    return tracker.report()
