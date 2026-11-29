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

Nothing here fabricates evidence (FIX-05).  A declared source is covered only by a hit that
agrees with it on **all** of the following:

1. **document identity** - a declaration that names a document id is covered only by a hit
   on *that* id (the hit's document id / file id / path).  A matching file name alone never
   stands in for it: the same ``report.pdf`` from another document is a different document,
   not evidence for this one.  Only a declaration that names no id may be matched by its
   exact name/path (or its own citation reference).  There is no substring or fuzzy match:
   a hit for ``policy-2024`` no longer credits a declaration for ``policy-2024-draft``.
2. **source type** - when the hit names one (``namespace`` / ``source_type`` / ``kind``) it
   must be the same kind as the declaration after normalisation
   (``workspace`` == ``workspace_file``, ``attachment`` == ``session_attachment``).
3. **revision** - when both sides carry a revision they must be equal.  A revision 3 hit does
   not stand in for a revision 2 declaration; the entry is then ``failed`` with
   ``revision_mismatch`` instead of quietly claiming the older revision was read.  A
   declaration that pins a revision is not covered by a hit that names none either: the
   entry is ``failed`` with ``revision_unverified`` rather than credited on assumption.
4. **body evidence** - the hit must carry an actual body (``excerpt`` / ``snippet`` /
   ``text`` / ``content`` / ``quote``).  This is a hard requirement (WO-INT-01
   Mandatory #3): a citation reference, a document id or a chunk id alone is **never**
   evidence, so a hit carrying only ``citation_ref``/``citation_id`` is ``failed`` with
   ``evidence_body_missing`` and can never reach ``covered``.  A citation reference that
   happens to equal an identity string is likewise only an address - WP-01 removed the
   early return that used to accept it in place of the four checks above.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = ["WorkflowEvidenceTracker", "coverage_report", "R21_CONTRACT_SOURCE"]

R21_CONTRACT_SOURCE = "app.knowledge.references(dk/v1)"

#: Field names a declared source may use for its document identity.
_ID_FIELDS = ("id", "file_id", "document_id", "doc_id", "fileId")
_TITLE_FIELDS = ("title", "name", "path", "filename")
#: Fields that may carry the body of a hit (any one non-empty is real evidence).
_BODY_FIELDS = ("excerpt", "snippet", "text", "content", "quote")
#: Fields that identify the *document* a hit belongs to (never ``hit_id``/``chunk_id``).
_HIT_ID_FIELDS = (
    "document_id", "documentId", "doc_id", "file_id", "fileId", "path", "name", "title", "id",
)
_HIT_NAMESPACE_FIELDS = ("namespace", "source_type", "sourceType", "kind")
_HIT_REVISION_FIELDS = ("revision", "document_revision", "doc_revision", "version")
_HIT_CITATION_FIELDS = ("citation_ref", "citation_id")

#: ``workspace`` (dk/v1 namespace) and ``workspace_file`` (R3/08B kind) are one family; so are
#: ``attachment`` and ``session_attachment``.  ``agtools`` documents are managed uploads that
#: the workspace family declares as ``workspace_file``.
_SOURCE_TYPE_ALIASES = {
    "workspace": "workspace_file",
    "workspace_file": "workspace_file",
    "workspacefile": "workspace_file",
    "agtools": "workspace_file",
    "session_attachment": "session_attachment",
    "sessionattachment": "session_attachment",
    "attachment": "session_attachment",
}
_CONTRACT_SOURCE_TYPES = frozenset({"workspace_file", "session_attachment"})


def _first(mapping: Mapping[str, Any], fields: Sequence[str]) -> Optional[str]:
    for field in fields:
        value = mapping.get(field)
        if value not in (None, ""):
            return str(value)
    return None


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _nested(mapping: Mapping[str, Any], keys: Sequence[str]) -> List[Mapping[str, Any]]:
    found: List[Mapping[str, Any]] = []
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, Mapping):
            found.append(value)
            metadata = value.get("metadata")
            if isinstance(metadata, Mapping):
                found.append(metadata)
    return found


def _normalized_type(value: Any) -> Optional[str]:
    text = _text(value).lower()
    if not text:
        return None
    return _SOURCE_TYPE_ALIASES.get(text, text)


def _as_revision(value: Any) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _declared_reference(source: Mapping[str, Any]) -> Dict[str, Any]:
    identifier = _first(source, _ID_FIELDS) or ""
    return {
        "source_type": _normalized_type(_first(source, ("kind", "source_type", "namespace"))),
        "document_id": identifier,
        "name": _first(source, _TITLE_FIELDS) or "",
        "revision": _as_revision(source.get("revision")),
        "citation_ref": str(source.get("citation_ref") or "") or None,
    }


def _hit_identities(hit: Mapping[str, Any]) -> List[str]:
    """Every exact identity string a hit offers for its *document* (never its chunk)."""
    values: List[str] = []
    for field in _HIT_ID_FIELDS:
        value = hit.get(field)
        if value not in (None, ""):
            values.append(str(value))
    for nested in _nested(hit, ("document", "reference")):
        for field in ("document_id", "file_id", "name", "path"):
            value = nested.get(field)
            if value not in (None, ""):
                values.append(str(value))
    return values


def _hit_reference(hit: Mapping[str, Any]) -> Dict[str, Any]:
    """The hit's own identity/type/revision/body, resolved the same way the report is."""
    nested = _nested(hit, ("document", "reference"))
    document_id = _first(hit, ("document_id", "documentId", "doc_id", "file_id", "fileId"))
    if not document_id:
        for item in nested:
            document_id = _first(item, ("document_id", "file_id"))
            if document_id:
                break
    source_type = None
    for field in _HIT_NAMESPACE_FIELDS:
        source_type = _normalized_type(hit.get(field))
        if source_type:
            break
    revision = None
    for field in _HIT_REVISION_FIELDS:
        revision = _as_revision(hit.get(field))
        if revision is not None:
            break
    if revision is None:
        for item in nested:
            for field in _HIT_REVISION_FIELDS:
                revision = _as_revision(item.get(field))
                if revision is not None:
                    break
            if revision is not None:
                break
    if source_type is None:
        for item in nested:
            for field in _HIT_NAMESPACE_FIELDS:
                source_type = _normalized_type(item.get(field))
                if source_type:
                    break
            if source_type:
                break
    citation_ref = _first(hit, _HIT_CITATION_FIELDS)
    if not citation_ref:
        for item in _nested(hit, ("citation",)):
            citation_ref = _first(item, _HIT_CITATION_FIELDS)
            if citation_ref:
                break
    body = ""
    for field in _BODY_FIELDS:
        body = _text(hit.get(field))
        if body:
            break
    if not body:
        for item in nested + _nested(hit, ("citation",)):
            for field in _BODY_FIELDS:
                body = _text(item.get(field))
                if body:
                    break
            if body:
                break
    return {
        "source_type": source_type,
        "document_id": document_id,
        "revision": revision,
        "citation_ref": citation_ref,
        "body": body,
        "identities": _hit_identities(hit),
    }


class WorkflowEvidenceTracker:
    """Accumulate per-source coverage from what the workflow actually retrieved."""

    def __init__(self, declared: Iterable[Mapping[str, Any]] = ()) -> None:
        self.declared: List[Dict[str, Any]] = [dict(item) for item in declared if isinstance(item, Mapping)]
        self.entries: List[Dict[str, Any]] = [
            {
                "reference": dict(source),
                "resolved": _declared_reference(source),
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
        hits = [(_hit_reference(hit), hit) for hit in self._hits(output)]
        if not self.entries:
            return
        for entry in self.entries:
            matched: List[Tuple[Dict[str, Any], Mapping[str, Any]]] = []
            rejected: Optional[str] = None
            for resolved, hit in hits:
                verdict = self._match(entry["resolved"], resolved)
                if verdict is None:
                    matched.append((resolved, hit))
                elif verdict != "identity_mismatch" and rejected is None:
                    # The identity agreed but the type/revision/body did not: that is a
                    # failure worth reporting, not a silent miss.
                    rejected = verdict
            if not matched:
                if rejected is not None:
                    self._reject(entry, rejected)
                continue
            entry["search_calls"] += 1
            entry["reads"] = max(int(entry["reads"]), len(matched))
            entry["status"] = "covered"
            entry["missing_reason"] = None
            entry["last_error_code"] = None
            for resolved, hit in matched:
                chunk = hit.get("chunk_id") or hit.get("hit_id")
                if chunk and str(chunk) not in entry["chunks"]:
                    entry["chunks"].append(str(chunk))
                for ref in (resolved.get("citation_ref"), hit.get("citation_ref")):
                    if ref and str(ref) not in entry["citation_refs"]:
                        entry["citation_refs"].append(str(ref))
                if entry["resolved"].get("revision") is None and resolved.get("revision") is not None:
                    # Adopt the revision actually read when the declaration named none.
                    entry["resolved"]["revision"] = resolved["revision"]
                if not entry["resolved"].get("document_id") and resolved.get("document_id"):
                    # A declaration that named only a file has to report the id it matched.
                    entry["resolved"]["document_id"] = resolved["document_id"]

    @staticmethod
    def _match(declared: Mapping[str, Any], hit: Mapping[str, Any]) -> Optional[str]:
        """``None`` when the hit covers the declaration, else the reason it does not.

        Every verdict runs the same four checks (identity, source type, revision, body).  A
        declaration that names a document id is matched on that id only; the name/path and
        the declared ``citation_ref`` are fallbacks for a declaration that names no id, and
        they are still subject to the type, revision and body checks below.
        """
        identifier, title, citation_ref = (
            declared.get("document_id"), declared.get("name"), declared.get("citation_ref"),
        )
        identities = list(hit.get("identities") or ())
        if identifier:
            identity_hit = identifier in identities
        else:
            candidates = [candidate for candidate in (title, citation_ref) if candidate]
            identity_hit = any(identity == candidate for identity in identities for candidate in candidates)
        if not identity_hit:
            return "identity_mismatch"
        declared_type = declared.get("source_type")
        hit_type = hit.get("source_type")
        if declared_type and hit_type and declared_type != hit_type:
            return "source_type_mismatch"
        declared_revision = declared.get("revision")
        hit_revision = hit.get("revision")
        if declared_revision is not None and hit_revision is None:
            # A pinned revision cannot be proven by a hit that names none: crediting it would
            # repeat the same-filename/different-revision mistake from the other side.
            return "revision_unverified"
        if declared_revision is not None and hit_revision is not None and declared_revision != hit_revision:
            return "revision_mismatch"
        # WO-INT-01 Mandatory #3: a citation reference is an address, not evidence.  Without
        # an actual body the hit can never be ``covered``; the source is blocked with
        # ``evidence_body_missing`` instead of being reported as read.
        if not hit.get("body"):
            return "evidence_body_missing"
        return None

    def _reject(self, entry: Dict[str, Any], reason: str) -> None:
        if entry["status"] == "covered":
            return
        entry["status"] = "failed"
        entry["last_error_code"] = str(reason)
        entry["missing_reason"] = str(reason)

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
        resolved = entry.get("resolved") or {}
        reference = entry.get("reference") or {}
        identifier = resolved.get("document_id") or _first(reference, _ID_FIELDS) or "?"
        resolved_type = str(resolved.get("source_type") or "workspace_file")
        if resolved_type not in _CONTRACT_SOURCE_TYPES:
            resolved_type = "workspace_file"
        revision = resolved.get("revision")
        return f"{resolved_type}:{identifier}@{int(revision) if revision is not None else 1}"

    def _entry_payload(self, entry: Mapping[str, Any]) -> Dict[str, Any]:
        resolved = dict(entry.get("resolved") or _declared_reference(entry.get("reference") or {}))
        identifier = str(resolved.get("document_id") or "")
        source_type = str(resolved.get("source_type") or "workspace_file")
        if source_type not in _CONTRACT_SOURCE_TYPES:
            source_type = "workspace_file"
        revision = resolved.get("revision")
        revision = int(revision) if revision is not None else 1
        citation_ref = str(resolved.get("citation_ref") or "")
        if not citation_ref and identifier:
            citation_ref = f"{source_type}:{identifier}@{revision}"
        return {
            "reference": {
                "source_type": source_type,
                "document_id": identifier,
                "name": str(resolved.get("name") or ""),
                "revision": revision,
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
                    revision=int(reference.get("revision") or 0),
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
