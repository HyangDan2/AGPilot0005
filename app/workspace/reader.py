"""Unified document reader behind ``workspace_read_file`` (WO-UAT-01 WP-02).

Three read paths, chosen by ``mode`` (default ``auto``):

* ``raw_text``       -- text-like files, a character window over the decoded text;
* ``indexed_chunks`` -- the workspace index (``workspace_chunk``) for the current revision;
* ``direct_parse``   -- the original bytes parsed by AGTools ``dk/v1 read-inline`` (PDF, DOCX,
  PPTX, XLSX), page-addressed, with AGTools' own resumable cursor.

Auto routing never refuses to read an original only because the search index is not ready:
search and direct reading fail independently.  Every page of a parsed PDF carries
``pdf_page_index`` (0-based), ``pdf_page_number`` (1-based) and ``printed_page_label``
(the document's own label, ``null`` when it defines none).

Continuation is through a server-issued opaque ``next_cursor`` bound to the file id, revision and
content hash; a cursor from another file or an older revision is refused (``cursor_invalid`` /
``stale_reference``) instead of silently reading the wrong bytes.
"""

from __future__ import annotations

import base64
import binascii
import json
from pathlib import PurePosixPath
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.workspace.contracts import IndexState, WorkspaceErrorCode

PARSEABLE = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
MODES = ("auto", "raw_text", "indexed_chunks", "direct_parse")
MAX_CHUNKS = 50


class ReaderError(Exception):
    def __init__(self, code: WorkspaceErrorCode, message: str = "", **context: Any) -> None:
        super().__init__(message or code.value)
        self.code, self.message, self.context = code, message or code.value, context


# ----------------------------------------------------------------------------- cursor
def encode_cursor(file_id: str, revision: int, content_hash: str, mode: str, position: Dict[str, Any]) -> str:
    payload = {"v": 1, "f": file_id, "r": revision, "h": content_hash[-16:], "m": mode, "p": position}
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str, file_id: str, revision: int, content_hash: str) -> Tuple[str, Dict[str, Any]]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
        mode, position = payload["m"], payload["p"]
        if payload.get("v") != 1 or mode not in MODES[1:] or not isinstance(position, dict):
            raise ValueError("shape")
    except (ValueError, KeyError, TypeError, binascii.Error, json.JSONDecodeError):
        raise ReaderError(WorkspaceErrorCode.CURSOR_INVALID, "cursor is not one this server issued") from None
    if payload.get("f") != file_id:
        raise ReaderError(WorkspaceErrorCode.CURSOR_INVALID, "cursor belongs to another file")
    if payload.get("r") != revision or payload.get("h") != content_hash[-16:]:
        raise ReaderError(
            WorkspaceErrorCode.STALE_REFERENCE,
            "the file changed since this cursor was issued; read it again from the start",
            cursor_revision=payload.get("r"), current_revision=revision,
        )
    return mode, position


# ----------------------------------------------------------------------------- arguments
def parse_page_range(value: Any) -> Optional[List[int]]:
    """``3``, ``"3"``, ``"3-5"``, ``"1,4-6"`` or ``[3, 4]`` -> sorted 1-based page numbers."""
    if value in (None, "", []):
        return None
    pages: List[int] = []
    items = value if isinstance(value, list) else str(value).replace(" ", "").split(",")
    try:
        for item in items:
            text = str(item)
            if "-" in text:
                start, end = (int(x) for x in text.split("-", 1))
                if start < 1 or end < start or end - start > 500:
                    raise ValueError(text)
                pages.extend(range(start, end + 1))
            else:
                page = int(text)
                if page < 1:
                    raise ValueError(text)
                pages.append(page)
    except ValueError:
        raise ReaderError(WorkspaceErrorCode.INVALID_REQUEST, "page_range must be like 3, 3-5 or 1,4-6") from None
    return sorted(set(pages))


def family(name: str, mime_type: Optional[str]) -> str:
    suffix = PurePosixPath(name).suffix.lower()
    if suffix in PARSEABLE or (mime_type or "") in PARSEABLE.values():
        return "document"
    if suffix in IMAGES or (mime_type or "").startswith("image/"):
        return "image"
    return "text"


# ----------------------------------------------------------------------------- locators
def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, max(0, offset)) + 1


def _csv_record_of(text: str, offset: int) -> int:
    """1-based logical CSV record holding ``offset``: newlines inside quotes do not end a record."""
    record, quoted = 1, False
    for char in text[:max(0, offset)]:
        if char == '"':
            quoted = not quoted
        elif char == "\n" and not quoted:
            record += 1
    return record


def csv_width(text: str, delimiter: str = ",") -> int:
    """Columns in the widest logical record of ``text`` (FIX-03: the column range actually returned)."""
    import csv
    import io

    try:
        return max((len(row) for row in csv.reader(io.StringIO(text), delimiter=delimiter)), default=0)
    except csv.Error:
        return 0


def _sheet_locator(sheet_ranges) -> Optional[Dict[str, Any]]:
    """U2.6 FC-04: XLSX direct parse — the sheet and cell range of the table(s) AGTools returned."""
    import re

    if not sheet_ranges:
        return None
    if len(sheet_ranges) == 1:
        sheet, cell_range = sheet_ranges[0]
        rows = [int(n) for n in re.findall(r"[A-Z]+(\d+)", cell_range.upper())]
        locator: Dict[str, Any] = {"unit": "sheet_rows", "sheet": sheet}
        if len(rows) == 2:
            locator.update(row_start=rows[0], row_end=rows[1])
        locator["cell_range"] = cell_range
        return locator
    return {"unit": "sheet_ranges", "ranges": [{"sheet": s, "cell_range": r} for s, r in sheet_ranges]}


def _locator(effective: str, identity, content, result: Dict[str, Any], sheet_ranges=None) -> Optional[Dict[str, Any]]:
    """§8.2 / FIX-04: built only from what the read returned; a missing locator part is a GAP."""
    if sheet_ranges:
        return _sheet_locator(sheet_ranges)
    rng = result.get("range") or {}
    if effective == "raw_text" and rng.get("unit") == "chars":
        text = content.text or ""
        start, end = int(rng.get("start") or 0), int(rng.get("end") or 0)
        last = max(start, end - 1)
        locator: Dict[str, Any] = {"unit": "lines", "line_start": _line_of(text, start), "line_end": _line_of(text, last)}
        suffix = PurePosixPath(identity.name).suffix.lower()
        if suffix in (".csv", ".tsv"):
            locator.update({"unit": "rows", "row_start": _csv_record_of(text, start), "row_end": _csv_record_of(text, last)})
            width = csv_width(text[start:end], "\t" if suffix == ".tsv" else ",")
            if width:
                locator.update({"col_start": 1, "col_end": width})
            else:
                locator["gaps"] = ["column_range"]
        elif suffix == ".json":
            locator["gaps"] = ["json_path"]
        return locator
    if effective == "indexed_chunks":
        pages = sorted({c.get("pdf_page_number") for c in result.get("chunks") or [] if c.get("pdf_page_number")})
        locator = {"unit": "chunks", "chunk_start": rng.get("start"), "chunk_end": rng.get("end")}
        if pages:
            locator["pages"] = [pages[0], pages[-1]]
        return locator
    if rng.get("unit") == "pages" and rng.get("start") is not None:
        return {"unit": "pages", "page_start": rng.get("start"), "page_end": rng.get("end")}
    return None


# ----------------------------------------------------------------------------- reader
class DocumentReader:
    """Stateless; one instance per adapter. ``parse_inline`` is injected (AGTools read-inline)."""

    def __init__(self, store, parse_inline: Optional[Callable[..., Any]] = None) -> None:
        self.store = store
        self._parse_inline = parse_inline

    def read(
        self,
        *,
        identity,
        content,
        workspace_id: str,
        arguments: Dict[str, Any],
        max_tokens: int,
        sanitize: Callable[[str], str],
    ) -> Dict[str, Any]:
        mode = str(arguments.get("mode") or "auto")
        if mode not in MODES:
            raise ReaderError(WorkspaceErrorCode.INVALID_REQUEST, f"mode must be one of {', '.join(MODES)}")
        kind = family(identity.name, identity.mime_type)
        pages = parse_page_range(arguments.get("page_range"))
        position: Dict[str, Any] = {}
        if arguments.get("cursor"):
            mode, position = decode_cursor(
                str(arguments["cursor"]), identity.file_id, content.revision, content.content_hash
            )
        elif arguments.get("start_chunk") is not None:
            position = {"chunk": max(0, int(arguments["start_chunk"]))}
        elif arguments.get("offset_chars"):
            position = {"offset": max(0, int(arguments["offset_chars"]))}

        effective = self._route(mode, kind, pages, position, identity, content)
        # CLOSE-02 R1: the page budget is in UTF-8 bytes (3 per estimated token, the runtime's own estimator), so a
        # Hangul page costs what was asked for instead of ~3x (one Hangul character is 3 bytes, about one token).
        budget_bytes = max(32, int(max_tokens) * 3)
        if effective == "raw_text":
            result = self._raw_text(content, position, budget_bytes, sanitize)
        elif effective == "indexed_chunks":
            limit = max(1, min(int(arguments.get("max_chunks") or 8), MAX_CHUNKS))
            result = self._indexed(identity, content, workspace_id, position, limit, budget_bytes, sanitize)
        else:
            result = self._direct(identity, content, pages, position, budget_bytes, sanitize)

        sheet_ranges = result.pop("_sheet_ranges", None)
        cursor = None
        if result.pop("_next", None) is not None:
            cursor = encode_cursor(identity.file_id, content.revision, content.content_hash, effective, result.pop("_position"))
        result.pop("_position", None)
        return {
            "reader_mode": effective,
            "requested_mode": str(arguments.get("mode") or "auto"),
            "next_cursor": cursor,
            "has_more": cursor is not None,
            "truncated": cursor is not None,
            **result,
            # WO-B01-S02 U2.4 (§8.1): common evidence fields; the locator is only what this read produced.
            "document_id": identity.file_id,
            "revision": int(content.revision),
            "reader_status": "partial" if cursor is not None else "ok",
            "error_code": None,
            "locator": _locator(effective, identity, content, result, sheet_ranges),
        }

    # -- routing -------------------------------------------------------------------------
    def _route(self, mode, kind, pages, position, identity, content) -> str:
        if kind == "image":
            raise ReaderError(
                WorkspaceErrorCode.TEXT_NOT_AVAILABLE,
                "image file: no text layer; analyse it with the vision capability",
                recovery="vision",
            )
        if mode == "raw_text":
            if kind != "text" or content.text is None:
                raise ReaderError(WorkspaceErrorCode.TEXT_NOT_AVAILABLE, "no raw text for this file", recovery="direct_parse")
            return mode
        if mode == "direct_parse":
            if kind != "document":
                raise ReaderError(WorkspaceErrorCode.UNSUPPORTED_MEDIA_TYPE, "direct_parse reads PDF, DOCX, PPTX and XLSX")
            return mode
        if mode == "indexed_chunks":
            self._require_index(identity, content)
            return mode
        # auto
        if kind == "text":
            if content.text is None:
                raise ReaderError(WorkspaceErrorCode.UNSUPPORTED_MEDIA_TYPE, "binary file of an unsupported format")
            return "raw_text"
        if "chunk" in position and pages is None:
            try:
                self._require_index(identity, content)
                return "indexed_chunks"
            except ReaderError:
                return "direct_parse"  # index pending/failed: read the original instead
        return "direct_parse"

    def _require_index(self, identity, content) -> None:
        state = getattr(identity, "index_status", None)
        value = state.value if isinstance(state, IndexState) else (state or "")
        if value != IndexState.READY.value or identity.revision != content.revision:
            raise ReaderError(
                WorkspaceErrorCode.INDEX_NOT_READY,
                "the search index for this revision is not ready; read the original with direct_parse",
                index_status=value or None, recovery="direct_parse",
            )

    # -- paths ---------------------------------------------------------------------------
    @staticmethod
    def _raw_text(content, position, budget_bytes, sanitize) -> Dict[str, Any]:
        text = content.text or ""
        start = int(position.get("offset", 0))
        if start > len(text):
            raise ReaderError(WorkspaceErrorCode.CURSOR_INVALID, "offset beyond the end of the file")
        # every character is at least one byte: cut the candidate at the byte budget on a character boundary
        window = text[start:start + budget_bytes].encode("utf-8")[:budget_bytes].decode("utf-8", errors="ignore")
        end = start + len(window)
        more = end < len(text)
        return {
            "text": sanitize(window),
            "range": {"unit": "chars", "start": start, "end": end},
            "total": {"chars": len(text)},
            "next_offset_chars": end if more else None,
            "_next": True if more else None,
            "_position": {"offset": end},
        }

    def _indexed(self, identity, content, workspace_id, position, limit, budget_bytes, sanitize) -> Dict[str, Any]:
        start = int(position.get("chunk", 0))
        rows, total = self.store.chunk_window(identity.file_id, content.revision, start, limit)
        if total and start >= total:
            raise ReaderError(WorkspaceErrorCode.CURSOR_INVALID, "start_chunk beyond the last chunk", total_chunks=total)
        chunks, used = [], 0
        for row in rows:
            if row["workspace_id"] != workspace_id:
                continue
            body = sanitize(row["content"])
            size = len(body.encode("utf-8"))
            if chunks and used + size > budget_bytes:
                break
            used += size
            chunks.append({
                "chunk_index": row["chunk_index"], "chunk_id": row["chunk_id"], "citation_id": row.get("citation_id"),
                "pdf_page_number": row.get("page_number"), "section": row.get("section"),
                "char_range": [row.get("offset_start"), row.get("offset_end")], "text": body,
            })
        last = chunks[-1]["chunk_index"] if chunks else start - 1
        more = last + 1 < total
        return {
            "text": "\n\n".join(chunk["text"] for chunk in chunks),
            "chunks": chunks,
            "range": {"unit": "chunks", "start": start, "end": last},
            "total": {"chunks": total},
            "_next": True if more else None,
            "_position": {"chunk": last + 1},
        }

    def _direct(self, identity, content, pages, position, budget_bytes, sanitize) -> Dict[str, Any]:
        if self._parse_inline is None:
            raise ReaderError(WorkspaceErrorCode.PARSER_FAILED, "document parser unavailable", recovery="indexed_chunks")
        mime = PARSEABLE.get(PurePosixPath(identity.name).suffix.lower()) or identity.mime_type or "application/octet-stream"
        pages = pages or position.get("pages")
        try:
            response = self._parse_inline(
                name=identity.name, mime_type=mime, data=content.bytes,
                pages=pages, cursor=position.get("inner"), max_chars=max(256, min(budget_bytes // 3, 400000)),  # script unknown before parsing: worst case 3 bytes/char
            )
        except ReaderError:
            raise
        except Exception as exc:  # AGTools down, damaged file, contract mismatch
            code = getattr(getattr(getattr(exc, "body", None), "code", None), "value", "") or type(exc).__name__
            if code in ("corrupt_content", "encrypted_document"):
                # §10: an input fault, never retryable; the reason names it
                raise ReaderError(WorkspaceErrorCode.PARSER_FAILED, f"the original file cannot be parsed ({code})",
                                  parser_code=code, reason="encrypted" if code == "encrypted_document" else "damaged") from None
            if code == "invalid_request":
                raise ReaderError(WorkspaceErrorCode.INVALID_REQUEST, str(exc)[:200]) from None
            raise ReaderError(WorkspaceErrorCode.PARSER_FAILED, f"parser unavailable ({code})", parser_code=code,
                              reason="parser_timeout" if "timeout" in code.lower() else "parser_unavailable", retryable=True) from None

        page_items: Dict[int, Dict[str, Any]] = {}
        blocks: List[str] = []
        sheet_ranges: List[tuple] = []   # U2.6 FC-04: spreadsheet ranges the parser itself returned

        def walk(nodes):
            for node in nodes:
                meta = node.meta or {}
                loc = getattr(node, "locator", None)
                if loc is not None and getattr(getattr(loc, "kind", None), "value", None) == "range" \
                        and getattr(loc, "sheet", None) and getattr(loc, "range", None):
                    sheet_ranges.append((str(loc.sheet), str(loc.range)))
                text = (node.text or "").strip()
                number = meta.get("pdf_page_number") or getattr(node.locator, "page", None)
                if number:
                    page_items.setdefault(int(number), {
                        "pdf_page_index": meta.get("pdf_page_index", int(number) - 1),
                        "pdf_page_number": int(number),
                        "printed_page_label": meta.get("printed_page_label"),
                        "chars": 0,
                    })
                if text:
                    blocks.append(text)
                    if number:
                        page_items[int(number)]["chars"] += len(text)
                if node.table is not None:
                    blocks.append(json.dumps(node.table.model_dump(mode="json"), ensure_ascii=False)[:4000])
                walk(node.children)

        walk(response.nodes)
        text = sanitize("\n\n".join(blocks))
        if not text.strip() and not response.next_cursor:
            raise ReaderError(
                WorkspaceErrorCode.TEXT_NOT_AVAILABLE,
                "the document has no extractable text here (scanned or image-only); use the vision capability",
                recovery="vision", pages=sorted(page_items),
            )
        page_list = [page_items[n] for n in sorted(page_items)]
        return {
            "text": text,
            "pages": page_list,
            "range": {"unit": "pages", "start": page_list[0]["pdf_page_number"] if page_list else None,
                      "end": page_list[-1]["pdf_page_number"] if page_list else None},
            "total": {"pages": getattr(response.stats, "pages", None)},
            "citations": [c.model_dump(mode="json") for c in response.citations][:20],
            "warnings": list(response.warnings),
            "_next": True if response.next_cursor else None,
            "_position": {"inner": response.next_cursor, "pages": pages},
            "_sheet_ranges": list(dict.fromkeys(sheet_ranges)),
        }
