"""Revision-scoped source ranges actually returned by read tools."""

import json

from pydantic import BaseModel, Field


class DocumentRead(BaseModel):
    document_id: str
    revision: str
    content_hash: str | None = None
    total_chars: int | None = None
    scope: str | None = None
    raw_read: bool = False
    targeted: bool = False
    next_cursor: str | None = None
    next_offset_chars: int | None = None
    ranges: list[tuple[int, int]] = Field(default_factory=list)

    def include(self, ranges):
        merged = []
        for start, end in sorted([*self.ranges, *ranges]):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        self.ranges = merged

    def report(self):
        covered = sum(end - start for start, end in self.ranges)
        unread = None
        ratio = None
        if self.total_chars is not None:
            unread = []
            cursor = 0
            for start, end in self.ranges:
                if start > cursor:
                    unread.append((cursor, start))
                cursor = end
            if cursor < self.total_chars:
                unread.append((cursor, self.total_chars))
            ratio = covered / self.total_chars if self.total_chars else 1.0
        return {**self.model_dump(), "covered_chars": covered, "ratio": ratio,
                "unread_ranges": unread[:12] if unread is not None else None}


def _span(value, total):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    start, end = value
    if type(start) is int and type(end) is int and 0 <= start < end and (total is None or end <= total):
        return start, end
    return None


class DocumentCoverage(BaseModel):
    documents: dict[str, DocumentRead] = Field(default_factory=dict)

    def report(self):
        return [document.report() for document in self.documents.values()]

    def record(self, name: str, content: str) -> bool:
        name = name.removeprefix("builtin.").removeprefix("builtin:").replace(".", "_")
        if name not in {"workspace_read_file", "workspace_view_page", "workspace_search_text",
                        "workspace_retrieve", "document_read_section", "document_read_chunk", "document_search"}:
            return False
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            return False
        if not isinstance(payload, dict) or payload.get("error"):
            return False
        if isinstance(payload.get("result"), dict):
            payload = payload["result"]
        changed = False
        if name == "workspace_search_text":
            for match in payload.get("matches", []):
                hits = [hit.get("returned_char_range") for hit in match.get("hits", []) if hit.get("text")]
                changed = self._observe(match, hits, targeted=True) or changed
            return changed
        if name == "workspace_retrieve":
            for hit in payload.get("retrieved", []):
                if hit.get("revision_current") and hit.get("excerpt"):
                    changed = self._observe(hit, [hit.get("returned_char_range")], targeted=True) or changed
            return changed
        if name == "document_search":
            return self._observe(payload, [hit.get("returned_char_range") for hit in payload.get("results", [])
                                           if hit.get("snippet")])
        spans = list(payload.get("returned_char_ranges") or [])
        returned = payload.get("range") or {}
        if payload.get("text") and returned.get("unit") == "chars":
            spans.append((returned.get("start"), returned.get("end")))
        if payload.get("content") and not payload.get("truncated"):
            spans.append(payload.get("returned_char_range"))
        return self._observe(payload, spans, raw_read=bool(payload.get("text") and returned.get("unit") == "chars"))

    def unverified_full_reads(self):
        for item in self.documents.values():
            # Search adds excerpts to the same ledger. It cannot turn an unscoped
            # raw read into an explicitly targeted task.
            if not (item.scope == "all" or (item.scope is None and item.raw_read)):
                continue
            if item.report()["ratio"] != 1.0:
                yield item.document_id

    def _observe(self, payload, spans, *, raw_read=False, targeted=False) -> bool:
        document_id = payload.get("file_id") or payload.get("document_id") or payload.get("doc_id")
        revision = payload.get("revision") or payload.get("file_revision") or payload.get("content_hash")
        if not isinstance(document_id, str) or type(revision) not in (int, str) or not revision:
            return False
        digest = payload.get("content_hash")
        total = payload.get("total_chars", (payload.get("total") or {}).get("chars"))
        total = total if type(total) is int and total >= 0 else None
        item = self.documents.get(document_id)
        if item is not None and isinstance(revision, int) and item.revision.isdecimal() and revision < int(item.revision):
            return False
        if item is None or item.revision != str(revision) or (item.content_hash and digest and item.content_hash != digest):
            item = DocumentRead(document_id=document_id, revision=str(revision), content_hash=digest)
            self.documents[document_id] = item
        if "next_cursor" in payload:
            item.next_cursor = payload["next_cursor"] if isinstance(payload["next_cursor"], str) else None
        if "next_offset_chars" in payload:
            offset = payload["next_offset_chars"]
            item.next_offset_chars = offset if type(offset) is int and offset >= 0 else None
        scope = payload.get("coverage_scope")
        if scope == "all" or (scope == "range" and item.scope is None):
            item.scope = scope
        item.raw_read = item.raw_read or raw_read
        item.targeted = item.targeted or targeted
        if total is not None and all(end <= total for _, end in item.ranges):
            item.total_chars = total
        item.include([span for value in spans if (span := _span(value, item.total_chars)) is not None])
        return True


def task_projection(state):
    """Copy the coverage into the existing scoped turn checkpoint."""
    return {**(state.task_state or {}), "run_id": state.run_id,
            "document_coverage": state.document_coverage.model_dump(mode="json"),
            "document_coverage_run_id": state.run_id}
