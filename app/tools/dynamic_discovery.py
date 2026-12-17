"""WO-R35-FIX002-A (A-02 / A-03) — Dynamic Capability Discovery & Native AGCore Contracts.

Connects the three authoritative capability sources into UnifiedToolRegistry:
1. AGCore Native Capabilities (workspace.rag.search, workspace.file.write, legacy builtins)
2. AGTools Manifests (GET /api/v1/tools/manifest & GET /api/v1/r3/office/capabilities)
3. MCP Server Discovery (via OmniToolRuntime.ensure_catalogue)

AGCore NEVER duplicates AGTools schemas; AGTools schemas are fetched dynamically from
AGTools' authenticated manifest endpoints and validated before registration.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import re
from pathlib import PurePosixPath
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import httpx
from urllib.parse import quote

from app.workflow.registry import ToolSpecError, UnifiedToolRegistry, UnifiedToolSpec

logger = logging.getLogger(__name__)

__all__ = [
    "DynamicCapabilityDiscovery",
]


def _refuse_image_without_vision(body: Any, document_id: str) -> None:
    """WO-B01-S02 U2.5 (§4.4): an image read whose vision description is empty is ``vision_unavailable``.

    AGTools completes an image upload without vision and leaves the section text empty (audited in
    U2.5: no vision status on status/outline, figure ``analysis_status=failed``). Empty content is
    never passed on as if the image had been read, and no description is invented.
    """
    if not isinstance(body, dict):
        return
    source = body.get("source") if isinstance(body.get("source"), dict) else {}
    chunks = body.get("chunks") if isinstance(body.get("chunks"), list) else None
    is_image = source.get("type") == "image" or (chunks is not None and chunks and all(
        isinstance(c, dict) and (c.get("source") or {}).get("type") == "image" for c in chunks))
    if not is_image:
        return
    text = body.get("content") if "content" in body else body.get("text")
    if chunks is not None and "content" not in body:
        text = "".join(str(c.get("content") or "") for c in chunks if isinstance(c, dict))
    if not str(text or "").strip():
        from app.workflow.omni_tools import OmniToolError

        raise OmniToolError(
            "vision_unavailable", "this image has no vision description; its content cannot be read",
            context={"document_id": document_id, "reason": "no_vision_description"}, retryable=False,
        )


_PLACEHOLDER_MAX = 200


async def _mark_pdf_without_text(client, ep_url: str, headers: Dict[str, str], body: Any, document_id: str) -> Any:
    """U2.6 PRE-GATE FIX-03 (scanned PDF): AGTools gives a section without text a chunk holding only the
    section title (its chunking placeholder). Whether a PDF chunk is such a placeholder is decided by the
    section's own extracted content (``GET /documents/{id}/sections/{section_id}``), never by guessing.
    All chunks without text -> ``text_not_available`` / ``no_text_layer``; some -> ``pages_without_text``."""
    if not isinstance(body, dict):
        return body
    items = body.get("chunks") if isinstance(body.get("chunks"), list) else [body] if "content" in body else []
    pdf = [i for i in items if isinstance(i, dict) and (i.get("source") or {}).get("type") == "pdf"]
    candidates = [i for i in pdf if i.get("parent_section_id") and len(str(i.get("content") or "").strip()) <= _PLACEHOLDER_MAX
                  and "\n" not in str(i.get("content") or "").strip()]
    if not candidates:
        return body
    match = re.match(r"(.*/documents/[^/]+)/", ep_url)
    if not match:
        return body
    empty, cache = [], {}
    for item in candidates:
        section_id = str(item["parent_section_id"])
        if section_id not in cache:
            try:
                r = await client.get(f"{match.group(1)}/sections/{quote(section_id, safe='')}", headers=headers)
                section = r.json() if r.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                section = None
            cache[section_id] = isinstance(section, dict) and isinstance(section.get("content"), str) \
                and not section["content"].strip() and str(item.get("content") or "").strip() in (
                    str(section.get("title") or "").strip(), "Empty Section")
        if cache[section_id]:
            empty.append(item)
    if not empty:
        return body
    pages = sorted({int(p) for p in ((i.get("source") or {}).get("page") for i in empty) if isinstance(p, int)})
    if len(empty) == len(items):
        from app.workflow.omni_tools import OmniToolError

        raise OmniToolError("text_not_available", "this PDF part has no extractable text (scanned or image-only); "
                            "it was not read", context={"document_id": document_id, "reason": "no_text_layer",
                                                        "pages": pages}, retryable=False)
    body = dict(body)
    body["pages_without_text"] = pages
    if isinstance(body.get("chunks"), list):
        body["chunks"] = [i for i in body["chunks"] if not any(i is e for e in empty)]
    return body


_SECTION_CHECK_MAX = 50


async def _mark_pdf_structure_without_text(client, ep_url: str, headers: Dict[str, str], body: Any, document_id: str) -> Any:
    """U2.6-HF01 FIX-04: a parsed PDF whose pages have no text layer, seen through an outline or an empty search.

    An outline lists sections (metadata; a scanned page gets a synthetic title such as "Page 1") and a search
    of a scanned PDF finds nothing, so neither tells the model that the pages have no text. Whether a page has
    text is decided by the same rule as ``_mark_pdf_without_text``: the section's own extracted content
    (``GET /documents/{id}/sections/{section_id}``). Every PDF section empty -> ``text_not_available`` /
    ``no_text_layer``; some -> the outline names ``pages_without_text``. When a check cannot be completed
    (an error, a non-PDF section, more than ``_SECTION_CHECK_MAX`` sections) nothing is decided.
    """
    if not isinstance(body, dict):
        return body
    is_outline = isinstance(body.get("sections"), list)
    is_empty_search = isinstance(body.get("results"), list) and not body["results"] and "query" in body
    if not (is_outline or is_empty_search):
        return body
    match = re.match(r"(.*/documents/[^/]+)/", ep_url)
    if not match:
        return body
    sections = body.get("sections") if is_outline else None
    if sections is None:
        try:
            r = await client.get(f"{match.group(1)}/outline", headers=headers)
            sections = (r.json() or {}).get("sections") if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError, AttributeError):
            return body
    if not isinstance(sections, list) or not sections or len(sections) > _SECTION_CHECK_MAX:
        return body
    if not all(isinstance(s, dict) and s.get("section_id") and (s.get("source") or {}).get("type") == "pdf"
               for s in sections):
        return body
    empty = []
    for section in sections:
        try:
            r = await client.get(f"{match.group(1)}/sections/{quote(str(section['section_id']), safe='')}", headers=headers)
            content = (r.json() or {}).get("content") if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError, AttributeError):
            return body
        if not isinstance(content, str):
            return body
        if not content.strip():
            empty.append(section)
    pages = sorted({int(p) for p in ((s.get("source") or {}).get("page") for s in empty) if isinstance(p, int)})
    if empty and len(empty) == len(sections):
        from app.workflow.omni_tools import OmniToolError

        raise OmniToolError("text_not_available", "this PDF has no extractable text (scanned or image-only); its "
                            "section titles are structure metadata, not page text, and it was not read",
                            context={"document_id": document_id, "reason": "no_text_layer", "pages": pages},
                            retryable=False)
    if empty and is_outline:
        body = dict(body)
        body["pages_without_text"] = pages
    return body


def _sheet_width(items) -> int:
    """Columns actually present in the returned xlsx rows (AGTools writes cells tab-separated from column A)."""
    width = 0
    for item in items:
        lines = str(item.get("content") or "").split("\n")[1:]  # line 0 is AGTools' "[sheet] rows a-b" label
        width = max([width, *[len(line.split("\t")) for line in lines if line.strip()]])
    return width


def _column_letters(number: int) -> str:
    letters = ""
    while number > 0:
        number, rem = divmod(number - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _with_evidence_fields(body: Any, document_id: str) -> Any:
    """WO-B01-S02 U2.4 (§8.1): common read fields on a ``document.*`` result.

    The id is the one the run uses (``att-...`` for an attachment, immutable: revision 1). A locator
    is set only from a page the service itself returned; otherwise it is absent, never guessed.
    """
    if not isinstance(body, dict):
        return body
    from app.core.session_attachments import is_session_attachment

    # U2.6 FC-04: an XLSX source's ``page`` is the sheet's index, not a page; it is never reported as one
    pages = sorted({
        int(page) for page in (
            body.get("page"),
            (body.get("source") or {}).get("page") if isinstance(body.get("source"), dict)
            and body["source"].get("type") != "xlsx" else None,
            *[(item.get("source") or {}).get("page") for item in body.get("chunks") or [] if isinstance(item, dict)
              and isinstance(item.get("source"), dict) and item["source"].get("type") != "xlsx"],
        ) if isinstance(page, int)
    })
    truncated = bool(body.get("truncated") or body.get("has_more") or body.get("next_cursor"))
    fields = {
        "document_id": document_id,
        "revision": 1 if is_session_attachment(document_id) else body.get("revision"),
        "reader_status": "partial" if truncated else "ok",
        "truncated": truncated,
        "error_code": None,
    }
    sources = [s for s in [body.get("source")] + [(item or {}).get("source") for item in body.get("chunks") or []
                                                  if isinstance(item, dict)] if isinstance(s, dict)]
    lines = [(s["line_start"], s["line_end"]) for s in sources if isinstance(s.get("line_start"), int)]
    rows = [(s["row_start"], s["row_end"]) for s in sources if s.get("type") == "csv" and isinstance(s.get("row_start"), int)]
    sheets = [s for s in sources if s.get("type") == "xlsx" and s.get("sheet") and isinstance(s.get("row_start"), int)]
    slides = sorted({int(s["slide"]) for s in sources if s.get("type") == "pptx" and isinstance(s.get("slide"), int)})
    items = [i for i in ([body] if "content" in body else []) + list(body.get("chunks") or []) if isinstance(i, dict)]
    docx = [i for i in items if (i.get("source") or {}).get("type") == "docx" and i.get("parent_section_id")]
    if sheets and len({s["sheet"] for s in sheets}) == 1:
        row_start = min(s["row_start"] for s in sheets)
        row_end = max(s.get("row_end") or s["row_start"] for s in sheets)
        fields["locator"] = {"unit": "sheet_rows", "sheet": sheets[0]["sheet"], "row_start": row_start, "row_end": row_end}
        width = _sheet_width([i for i in items if (i.get("source") or {}).get("type") == "xlsx"])
        if width:
            fields["locator"]["cell_range"] = f"A{row_start}:{_column_letters(width)}{row_end}"
        else:
            fields["locator"]["gaps"] = ["cell_range"]  # no cell text returned: not derivable, never guessed
    elif len(sheet_only := {s["sheet"] for s in sources if s.get("type") == "xlsx" and s.get("sheet")}) == 1 and not sheets:
        # a sheet-level read (e.g. document.read_section of a sheet) returns no cells: name the sheet only
        fields["locator"] = {"unit": "sheet", "sheet": next(iter(sheet_only)), "gaps": ["cell_range"]}
    elif slides:
        fields["locator"] = {"unit": "slides", "slide_start": slides[0], "slide_end": slides[-1]}
    elif rows:
        from app.workspace.reader import csv_width

        fields["locator"] = {"unit": "rows", "row_start": min(r[0] for r in rows), "row_end": max(r[1] for r in rows)}
        width = max([0, *[csv_width(str(i.get("content") or "")) for i in items if (i.get("source") or {}).get("type") == "csv"]])
        if width:
            fields["locator"].update({"col_start": 1, "col_end": width})
        else:
            fields["locator"]["gaps"] = ["column_range"]
    elif docx:
        # DOCX: the section the text came from (AGTools section ids, in reading order) plus, since U2.6
        # FC-03, the AGTools body paragraph range (1-based body-level paragraphs). Text without a range
        # keeps the ``paragraph`` gap; table / text-box content inside a range is flagged, never guessed.
        fields["locator"] = {"unit": "sections", "section_ids": list(dict.fromkeys(str(i["parent_section_id"]) for i in docx))}
        located = [i["source"] for i in docx if isinstance(i["source"].get("paragraph_start"), int)
                   and isinstance(i["source"].get("paragraph_end"), int)]
        gaps = []
        if located:
            fields["locator"].update(paragraph_start=min(s["paragraph_start"] for s in located),
                                     paragraph_end=max(s["paragraph_end"] for s in located))
            if any(s.get("paragraph_partial") for s in located):
                gaps.append("non_paragraph_content")
        if len(located) < len(docx):
            gaps.append("paragraph")
        if gaps:
            fields["locator"]["gaps"] = gaps
    elif lines:
        fields["locator"] = {"unit": "lines", "line_start": min(r[0] for r in lines), "line_end": max(r[1] for r in lines)}
    elif pages:
        fields["locator"] = {"unit": "pages", "page_start": pages[0], "page_end": pages[-1]}
    return {**body, **{key: value for key, value in fields.items() if key not in body or key == "document_id"}}


def _is_image_attachment(document_id: str) -> bool:
    """Whether a session attachment was registered as an image (registry ``detected_type``)."""
    from app.core.session_attachments import is_session_attachment

    if not is_session_attachment(document_id):
        return False
    try:
        from app.core.attachment_registry import registry
        from app.core.auth import current_execution_scope, current_run_conversation_id

        row = registry().get(current_execution_scope.get(), current_run_conversation_id.get(), document_id)
    except Exception:  # noqa: BLE001 - no scope or registry: not known to be an image
        return False
    return bool(row) and str(row.get("detected_type") or "").startswith("image/")


async def _document_tool_error(document_id: str, exc: Exception, *, section_id: Optional[str] = None,
                               chunk_id: Optional[str] = None):
    """WO-B01-S02 U2.4 (§7.2, §16.7): a failed ``document.*`` call as a canonical tool error.

    AGTools answers 404 both for a missing document and for one not parsed yet, so the code is
    decided by the document's actual status (the document adapter's rule), never by default.
    """
    from app.adapters.document import AGToolsHttpAdapter
    from app.workflow.omni_tools import OmniToolError

    context = {"document_id": document_id}
    if isinstance(exc, httpx.TimeoutException):
        return OmniToolError("parser_failed", "document service timed out",
                             context={**context, "reason": "parser_timeout"}, retryable=True)
    response = getattr(exc, "response", None)
    if response is None:
        return OmniToolError("parser_failed", "document service unreachable",
                             context={**context, "reason": "parser_unavailable"}, retryable=True)
    status = response.status_code
    if status == 429:
        retry_after = response.headers.get("retry-after", "")
        extra = {"retry_after": int(retry_after)} if retry_after.isdigit() else {}
        return OmniToolError("parser_failed", "document service is busy",
                             context={**context, "reason": "upstream_busy", **extra}, retryable=True)
    if status >= 500:
        return OmniToolError("parser_failed", "document service failed",
                             context={**context, "reason": "parser_unavailable", "upstream_status": status}, retryable=True)
    if status in (404, 409):
        return await _status_error(document_id, missing_part=status == 404, section_id=section_id, chunk_id=chunk_id)
    if status == 413:
        return OmniToolError("file_too_large", "document exceeds the service limit", context=context)
    if status == 415:
        return OmniToolError("unsupported_media_type", "document format is not supported", context=context)
    return OmniToolError("invalid_request", "document service refused the request",
                         context={**context, "reason": "upstream_rejected", "upstream_status": status})


#: AGTools' structured not-found codes (``{"detail": {"code": ...}}``) for a referenced file or document.
_UPSTREAM_NOT_FOUND = frozenset({"document_not_found"})


def _upstream_refusal(exc: Exception):
    """U2.6 FC-04: an AGTools 4xx that names a canonical code (e.g. ``invalid_request`` "sheet '2025'") reaches
    the model as that canonical error with AGTools' own message, not as raw transport text. Only refusals of
    the request itself (4xx except 401/403/429; a 404 only with AGTools' structured not-found code) are mapped;
    everything else keeps the existing path."""
    from app.workflow.omni_tools import OmniToolError
    from app.workspace.contracts import WorkspaceErrorCode

    response = getattr(exc, "response", None)
    if response is None or not 400 <= response.status_code < 500 or response.status_code in (401, 403, 429):
        return None
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    if not isinstance(detail, dict):
        return None
    code = str(detail.get("code") or "")
    if response.status_code == 404:
        # U2.6-HF01 FIX-05: only AGTools' own structured "not found" code is mapped (to the canonical
        # file_not_found, existence not disclosed); a 404 without it (e.g. an unknown route) keeps the
        # existing path, whose message carries no transport text (OmniToolRuntime).
        if code not in _UPSTREAM_NOT_FOUND:
            return None
        return OmniToolError("file_not_found", "the referenced file was not found",
                             context={"upstream_status": 404, "reason": code}, retryable=False)
    if code not in {c.value for c in WorkspaceErrorCode} | {"invalid_arguments"}:
        return None
    message = " ".join(str(detail.get("message") or code).split())[:200]
    return OmniToolError(code, message, context={"upstream_status": response.status_code, "reason": "upstream_rejected"},
                         retryable=False)


_UNREADABLE_STATES = ("failed", "queued", "processing", "deleting", "deleted")


async def _status_error(document_id: str, *, missing_part: bool = False, section_id: Optional[str] = None,
                        chunk_id: Optional[str] = None):
    """The canonical error for a document that could not be read, decided by its actual status."""
    from app.adapters.document import AGToolsHttpAdapter
    from app.workflow.omni_tools import OmniToolError

    context = {"document_id": document_id}
    try:
        found = await AGToolsHttpAdapter().document_status(document_id)
    except Exception:  # noqa: BLE001 - e.g. revoked meanwhile: report not found, never guess content
        found = {"code": "file_not_found"}
    found = dict(found)
    code = found.pop("code")
    retryable = bool(found.pop("retryable", False))
    if code == "text_not_available" and missing_part:
        if _is_image_attachment(document_id):
            # §4.4 (U2.5 audit): a parsed image without a vision description has no text part
            return OmniToolError("vision_unavailable", "this image has no vision description; its content cannot be read",
                                 context={**context, "reason": "no_vision_description"}, retryable=False)
        if section_id is not None:
            # U2.6 FC-04: the document is parsed and readable; only the named section does not exist. That is a
            # correctable argument (canonical ``section_not_found``): the same request can never succeed
            # (retryable false), another section can. The model is told how to find the real sections.
            return OmniToolError("section_not_found", "the document has no section with this id",
                                 context={**context, "section_id": section_id, "reason": "part_not_found"},
                                 retryable=False)
        if chunk_id is not None:
            # U2.6-HF01 FIX-02: the document is parsed and readable (its own status says so); only the named
            # chunk does not exist. A correctable argument: the same request never succeeds (retryable false),
            # a chunk_id taken from this document's search or chunk results can. A section_id is not a chunk_id.
            return OmniToolError("invalid_request", "the document has no chunk with this id",
                                 context={**context, "chunk_id": chunk_id, "reason": "chunk_not_found"},
                                 retryable=False)
        code = "file_not_found"  # the document is parsed but the requested part is absent
        found["reason"] = "part_not_found"
    return OmniToolError(code, "document is not readable", context={**context, **found}, retryable=retryable)


class DynamicCapabilityDiscovery:
    """Authenticated manifest fetcher and UnifiedToolRegistry synchronizer (A-03)."""

    def __init__(
        self,
        registry: UnifiedToolRegistry,
        *,
        agtools_base_url: Optional[str] = None,
        service_token: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
    ) -> None:
        from app.config import settings

        self.registry = registry
        raw_url = (
            agtools_base_url
            or getattr(settings, "AGTOOLS_BASE_URL", "")
            or getattr(settings, "AGTOOLS_URL", "")
            or ""
        ).strip().rstrip("/")
        if raw_url.endswith("/api/v1"):
            raw_url = raw_url[:-len("/api/v1")].rstrip("/")
        self.agtools_base_url = raw_url
        self.service_token = (
            service_token
            if service_token is not None
            else (getattr(settings, "AGTOOLS_SERVICE_TOKEN", "") or getattr(settings, "AGTOOLS_TOKEN", ""))
        )
        self.timeout_seconds = float(
            timeout_seconds
            or getattr(settings, "AGTOOLS_TIMEOUT_SECONDS", 0)
            or getattr(settings, "TOOL_TIMEOUT_SECONDS", 15.0)
            or 15.0
        )

    def _default_headers(self, headers: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
        merged = dict(headers or {})
        if self.service_token and "X-Service-Token" not in merged:
            merged["X-Service-Token"] = str(self.service_token)
        return merged

    @staticmethod
    def _normalize_entry(meta: Mapping[str, Any], *, fallback_name: str = "", default_version: str = "1.0.0") -> Dict[str, Any]:
        """RC-01: Normalize both AGTools /tools/manifest and /r3/office/capabilities entries."""
        cap_name = str(meta.get("name") or meta.get("capability") or fallback_name).strip()
        raw_ep = meta.get("endpoint")
        if isinstance(raw_ep, Mapping):
            endpoint: Any = {
                **dict(raw_ep),
                "method": str(raw_ep.get("method") or meta.get("method") or "POST").upper(),
                "path": str(raw_ep.get("path") or "").strip(),
                "timeout_seconds": float(raw_ep.get("timeout_seconds") or meta.get("timeout_seconds") or 30.0),
            }
        elif isinstance(raw_ep, str) and raw_ep.strip():
            endpoint = {
                "method": str(meta.get("method") or "POST").upper(),
                "path": raw_ep.strip(),
                "timeout_seconds": float(meta.get("timeout_seconds") or 30.0),
            }
        else:
            endpoint = {}
        out = dict(meta)
        if cap_name:
            out["name"] = cap_name
            out.setdefault("capability", cap_name)
        out["version"] = str(meta.get("version") or default_version)
        out["endpoint"] = endpoint
        return out

    def normalize_agtools_payload(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """Normalize either `/api/v1/tools/manifest` or `/api/v1/r3/office/capabilities` payloads."""
        if not isinstance(payload, Mapping):
            raise ToolSpecError("invalid_manifest_payload")
        default_ver = str(payload.get("version") or "1.0.0")
        if isinstance(payload.get("tools"), list):
            normalized_tools = [
                self._normalize_entry(item, default_version=default_ver)
                if isinstance(item, Mapping)
                else item
                for item in payload["tools"]
            ]
            return {**dict(payload), "tools": normalized_tools}
        if isinstance(payload.get("capabilities"), list):
            normalized_caps: List[Any] = []
            for item in payload["capabilities"]:
                if isinstance(item, Mapping):
                    if item.get("status") is not None and str(item.get("status")).strip().lower() != "provided":
                        continue
                    normalized_caps.append(self._normalize_entry(item, default_version=default_ver))
                else:
                    normalized_caps.append(item)
            return {**dict(payload), "capabilities": normalized_caps}
        # Legacy dict-shaped capabilities map: {"capabilities": {name: {...}}}
        caps_map = payload.get("capabilities")
        if isinstance(caps_map, Mapping):
            entries: List[Dict[str, Any]] = []
            for cap_name, meta in caps_map.items():
                if not isinstance(meta, Mapping):
                    continue
                if meta.get("status") != "provided":
                    continue
                entries.append(self._normalize_entry(meta, fallback_name=str(cap_name), default_version=default_ver))
            return {"version": default_ver, "capabilities": entries}
        raise ToolSpecError("manifest_missing_entries")

    async def sync_agtools_from_http(
        self,
        base_url: Optional[str] = None,
        *,
        manifest_path: str = "/api/v1/tools/manifest",
        manifest_group: Optional[str] = None,
        headers: Optional[Mapping[str, str]] = None,
        invoker: Optional[Callable[..., Any]] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        timeout_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """G-01: Fetch authenticated AGTools manifest via settings-injected config and atomically sync."""
        resolved_base = (base_url or self.agtools_base_url or "").rstrip("/")
        group = manifest_group or manifest_path.strip("/").replace("/", "_")
        if not resolved_base:
            self.registry.mark_agtools_stale("missing_agtools_base_url", manifest_group=group)
            raise ToolSpecError("missing_agtools_base_url")
        resolved_headers = self._default_headers(headers)
        resolved_timeout = float(timeout_seconds or self.timeout_seconds)
        url = resolved_base + "/" + manifest_path.lstrip("/")
        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=resolved_timeout)
        try:
            resp = await client.get(url, headers=resolved_headers)
            if resp.status_code != 200:
                self.registry.mark_agtools_stale(f"http_{resp.status_code}", manifest_group=group)
                raise ToolSpecError(f"agtools_manifest_http_{resp.status_code}")
            raw_payload = resp.json()
            normalized = self.normalize_agtools_payload(raw_payload)
        except ToolSpecError as exc:
            # RC-01: Mark THIS manifest_group stale on normalization/contract failure
            if not self.registry.group_stale_reason(group):
                self.registry.mark_agtools_stale(f"normalize_error:{exc}", manifest_group=group)
            raise
        except Exception as exc:  # noqa: BLE001
            self.registry.mark_agtools_stale(f"fetch_error:{type(exc).__name__}", manifest_group=group)
            raise ToolSpecError(f"agtools_manifest_fetch_failed:{exc}") from exc
        finally:
            if owns_client:
                await client.aclose()

        if invoker is None:
            def _scope_headers(context: Any) -> Dict[str, str]:
                hdrs = dict(resolved_headers)
                if context is None:
                    return hdrs
                owner = str(getattr(context, "owner_id", "") or "").strip()
                tenant = str(getattr(context, "tenant_id", "") or "").strip()
                role = str(getattr(context, "role", "") or "").strip().lower()
                if owner:
                    hdrs["X-HD2Lab-User"] = owner
                    hdrs["X-Owner-Id"] = owner
                if tenant:
                    hdrs["X-HD2Lab-Tenant"] = tenant
                    hdrs["X-Tenant-Id"] = tenant
                if role == "admin":
                    hdrs["X-Access-Scope"] = "admin"
                return hdrs

            def _declared_ref_fields(schema: Any, prefix: Tuple[str, ...] = ()) -> List[Tuple[Tuple[str, ...], str]]:
                """CLOSE-03 A5: every ``x-workspace-ref`` the manifest declares (flattened or ``params``-nested)."""
                out: List[Tuple[Tuple[str, ...], str]] = []
                props = (schema or {}).get("properties") if isinstance(schema, Mapping) else None
                for field_name, field_schema in (props or {}).items():
                    if not isinstance(field_schema, Mapping):
                        continue
                    ws_ref = field_schema.get("x-workspace-ref")
                    if isinstance(ws_ref, Mapping) and ws_ref.get("content_field"):
                        out.append((prefix + (str(field_name),), str(ws_ref["content_field"])))
                    elif field_schema.get("type") == "object" and len(prefix) < 2:
                        out.extend(_declared_ref_fields(field_schema, prefix + (str(field_name),)))
                return out

            def _attach_declared_workspace_refs(
                tool_name: str, payload: Dict[str, Any], context: Any,
            ) -> Optional[Dict[str, str]]:
                """CLOSE-03 A5 (U05): schema-driven file reference resolution before any upstream call.

                Each manifest-declared reference is a Workspace file id / relative path (bytes are sent inline from
                the pinned revision), a conversation attachment id (mapped through the attachment guard), or an
                AGTools document id (ownership is enforced upstream). Anything else fails closed here with a
                structured ``file_resolution_failed`` error — a raw unresolvable id is never forwarded. Uses the
                server-verified scope only; returns attachment headers when an attachment was resolved.
                """
                from app.workflow.omni_tools import OmniToolError

                spec = self.registry.get(tool_name)
                if spec is None:
                    return None
                ref_mappings = _declared_ref_fields(spec.input_schema or {})
                if not ref_mappings:
                    return None

                def fail(field: str, reason: str, message: str) -> OmniToolError:
                    return OmniToolError("file_resolution_failed", message,
                                         context={"field": field, "reason": reason}, retryable=False)

                attachment_headers: Optional[Dict[str, str]] = None
                for path_keys, b64_k in ref_mappings:
                    holder: Any = payload
                    for key in path_keys[:-1]:
                        holder = holder.get(key) if isinstance(holder, dict) else None
                    if not isinstance(holder, dict):
                        continue
                    ref_k = path_keys[-1]
                    field = ".".join(path_keys)
                    raw_ref = holder.get(ref_k)
                    if holder.get(b64_k):
                        # ADDENDUM 02 R01: inline bytes are the model's own data, never a Workspace file's evidence;
                        # a reference together with inline bytes would attribute those bytes to the file.
                        if raw_ref is not None:
                            raise fail(field, "ambiguous_file_input",
                                       f"{field} and {b64_k} were both given; give only the file reference")
                        continue
                    if raw_ref is None:
                        continue
                    if not isinstance(raw_ref, str) or not raw_ref.strip():
                        raise fail(field, "invalid_reference", f"{field} must name a file")
                    candidate = raw_ref.strip()
                    from app.core.session_attachments import is_session_attachment

                    if is_session_attachment(candidate):
                        from app.adapters.document import attachment_tool_target
                        from app.core.attachment_registry import AttachmentUnavailable, attachment_error

                        try:
                            holder[ref_k], attachment_headers = attachment_tool_target(candidate)
                        except AttachmentUnavailable as exc:
                            code, retryable = attachment_error(exc.reason)
                            raise OmniToolError(code, "attachment is not readable in this conversation",
                                                context={"reason": exc.reason, "document_id": candidate, "field": field},
                                                retryable=retryable) from exc
                        continue
                    try:
                        from app.core.auth import current_execution_scope, current_run_workspace_binding
                        from app.workspace.runtime import get_runtime

                        scope = current_execution_scope.get()
                        binding = current_run_workspace_binding.get()
                        ws_id = ((getattr(binding, "workspace_id", None) if binding is not None else None)
                                 or (getattr(context, "workspace_id", None) if context is not None else None))
                    except Exception:  # noqa: BLE001
                        scope, ws_id = None, None
                    if scope is None or not getattr(scope, "authenticated", False):
                        raise fail(field, "workspace_context_required",
                                   f"{field} names a file but this conversation has no Workspace or attachment for it")
                    if not ws_id:
                        # REV.01 R01: the declared schema takes "a Workspace path or an AGTools document ID". With no
                        # Workspace bound the value can only be a document ID; it goes unchanged with the caller's
                        # authenticated owner/tenant headers, and AGTools' own ownership check (_owned_ref) decides.
                        # No name pattern is applied, and no Workspace bytes are attached.
                        continue
                    manager = get_runtime().manager
                    from app.workspace.manager import WorkspaceFailure
                    from app.workspace.tools import resolve_file

                    # ADDENDUM 02 R01: no name patterns. The reference is a Workspace file id (exact lookup) or a
                    # Workspace-relative path; anything else is refused here, before any upstream call.
                    ident = None
                    # HF03 WPA-LIVE-DELTA: Workspace tools display paths workspace-rooted ("/reports/a.xlsx") and
                    # accept that form back; a reference copied from them is the same relative path. Only that one
                    # leading "/" is dropped; "//", "..", drives etc. still reach the single path gate and fail.
                    rooted = candidate[1:] if candidate.startswith("/") and not candidate.startswith("//") else candidate
                    for kind, value in (("file_id", candidate), ("path", rooted)):
                        try:
                            ident = resolve_file(manager, str(ws_id), scope, **{kind: value})
                            break
                        except WorkspaceFailure as exc:
                            code = getattr(getattr(getattr(exc, "error", None), "code", None), "value", "")
                            if code not in ("file_not_found", "invalid_path", "invalid_request"):
                                raise fail(field, code or "not_readable",
                                           f"{field}: {candidate!r} cannot be read here ({code})") from None
                        except Exception:  # noqa: BLE001
                            continue
                    if ident is None:
                        raise fail(field, "not_found", f"{field}: no readable Workspace file matches {candidate!r}")
                    cap = int(getattr(getattr(manager, "settings", None), "max_file_bytes", 0) or 0) or 50 * 1024 * 1024
                    if int(getattr(ident, "size_bytes", 0) or 0) > cap:
                        raise fail(field, "file_too_large", f"{field}: the file exceeds {cap} bytes")
                    try:
                        raw_bytes, _rev, _hash = manager.read_file_bytes(
                            str(ws_id), ident.file_id, scope, revision=ident.revision, max_bytes=cap)
                    except WorkspaceFailure as exc:
                        code = getattr(getattr(getattr(exc, "error", None), "code", None), "value", "") or "read_failed"
                        reason = {"file_too_large": "file_too_large", "content_conflict": "content_changed_since_sync",
                                  "revision_conflict": "revision_changed", "file_not_found": "not_found"}.get(code, code)
                        raise fail(field, reason, f"{field}: the file could not be read as resolved ({reason})") from None
                    except Exception:  # noqa: BLE001
                        logger.warning("workspace_ref_read_failed tool=%s field=%s", tool_name, field, exc_info=True)
                        raise fail(field, "read_failed", f"{field}: the file could not be read") from None
                    if not raw_bytes:
                        raise fail(field, "empty_file", f"{field}: the file is empty")
                    holder[b64_k] = base64.b64encode(raw_bytes).decode("ascii")
                    holder[ref_k] = ident.file_id  # the resolved identity, not the model's spelling
                return attachment_headers

            async def _default_http_invoker(
                name: str, args: Dict[str, Any], endpoint: Dict[str, Any], *, context: Any = None,
            ) -> Any:
                """Pure stateless HTTP transport adapter (ZERO workspace writes, ZERO approval logic)."""
                method = str(endpoint.get("method") or "POST").upper()
                ep_path = str(endpoint.get("path") or "")
                if not ep_path:
                    raise ToolSpecError(f"missing_endpoint:{name}")
                remaining = dict(args or {})
                attachment_headers: Optional[Dict[str, str]] = None
                document_id: Optional[str] = None
                # U2.6 FC-04: the section the call names, so a 404 for it is reported as that section's absence
                section_ref = str(remaining["section_id"]) if "{section_id}" in ep_path and remaining.get("section_id") else None
                # U2.6-HF01 FIX-02: likewise the chunk it names (``document.read_chunk``)
                chunk_ref = str(remaining["chunk_id"]) if "{chunk_id}" in ep_path and remaining.get("chunk_id") else None
                # WO-B01-S02 U2.3: honour the manifest's declared path parameters (``doc_id`` -> ``{id}``).
                # A session attachment id takes the document adapter's guard, upstream id and tenant.
                # AGTools' /tools/manifest does not project its catalogue's ``path_params``; its document
                # routes address ``/documents/{id}`` by the ``doc_id`` argument (the adapter's own rule).
                path_params = dict(endpoint.get("path_params") or {})
                if not path_params and "/documents/{id}" in ep_path:
                    path_params = {"doc_id": "id"}
                for arg_name, placeholder in path_params.items():
                    token = "{" + str(placeholder) + "}"
                    if arg_name not in remaining or token not in ep_path:
                        continue
                    value = str(remaining.pop(arg_name))
                    from app.core.session_attachments import is_session_attachment

                    if arg_name == "doc_id":
                        document_id = value
                    from app.workflow.omni_tools import OmniToolError
                    if is_session_attachment(value):
                        from app.adapters.document import attachment_tool_target
                        from app.core.attachment_registry import AttachmentUnavailable, attachment_error

                        try:
                            value, attachment_headers = attachment_tool_target(value)
                        except AttachmentUnavailable as exc:
                            code, retryable = attachment_error(exc.reason)
                            raise OmniToolError(code, "attachment is not readable in this conversation",
                                                context={"reason": exc.reason, "document_id": document_id},
                                                retryable=retryable) from exc
                    ep_path = ep_path.replace(token, quote(value, safe=""))
                for key in list(remaining.keys()):
                    placeholder = "{" + key + "}"
                    if placeholder in ep_path:
                        ep_path = ep_path.replace(placeholder, quote(str(remaining.pop(key)), safe=""))
                # WO-B01-S04-NATIVE-HF01 (UAT-002): JSON-body document ID fields must also honor
                # attachment_tool_target (derived tenant + private scope + readability guard).
                _BODY_DOC_ID_KEYS = ("document_id", "doc_id", "source_doc_id", "target_doc_id")
                if method not in ("GET", "HEAD", "DELETE"):
                    from app.core.session_attachments import is_session_attachment
                    from app.adapters.document import attachment_tool_target
                    from app.core.attachment_registry import AttachmentUnavailable, attachment_error
                    from app.workflow.omni_tools import OmniToolError

                    for body_key in _BODY_DOC_ID_KEYS:
                        raw_val = remaining.get(body_key)
                        if isinstance(raw_val, str) and is_session_attachment(raw_val):
                            if document_id is None:
                                document_id = raw_val
                            try:
                                resolved_id, att_hdrs = attachment_tool_target(raw_val)
                            except AttachmentUnavailable as exc:
                                code, retryable = attachment_error(exc.reason)
                                raise OmniToolError(
                                    code,
                                    "attachment is not readable in this conversation",
                                    context={"reason": exc.reason, "document_id": raw_val},
                                    retryable=retryable,
                                ) from exc
                            remaining[body_key] = resolved_id
                            attachment_headers = att_hdrs
                    resolved_headers = _attach_declared_workspace_refs(name, remaining, context)
                    if resolved_headers is not None:
                        attachment_headers = resolved_headers
                ep_url = resolved_base + "/" + ep_path.lstrip("/")
                if attachment_headers is not None:
                    req_headers = dict(attachment_headers)
                    req_headers["X-Access-Scope"] = "private"
                else:
                    req_headers = _scope_headers(context)
                req_kwargs: Dict[str, Any] = {"headers": req_headers}
                if method in ("GET", "HEAD", "DELETE"):
                    if remaining:
                        req_kwargs["params"] = remaining
                else:
                    req_kwargs["json"] = remaining
                try:
                    async with httpx.AsyncClient(timeout=float(endpoint.get("timeout_seconds") or resolved_timeout)) as c:
                        r = await c.request(method, ep_url, **req_kwargs)
                        r.raise_for_status()
                        body = r.json()
                        if document_id is None:
                            return body
                        if isinstance(body, dict) and str(body.get("status") or "") in _UNREADABLE_STATES:
                            # AGTools answers 200 {"status": "failed", "sections": []} for an outline of a
                            # failed parse (U2.5 E2E): that is not a read, it is the document's failure.
                            raise await _status_error(document_id)
                        _refuse_image_without_vision(body, document_id)
                        body = await _mark_pdf_without_text(c, ep_url, req_kwargs["headers"], body, document_id)
                        body = await _mark_pdf_structure_without_text(c, ep_url, req_kwargs["headers"], body, document_id)
                        return _with_evidence_fields(body, document_id)
                except httpx.HTTPError as exc:
                    if document_id is None:
                        refused = _upstream_refusal(exc)
                        if refused is not None:
                            raise refused from exc
                        raise
                    raise await _document_tool_error(document_id, exc, section_id=section_ref,
                                                     chunk_id=chunk_ref) from exc
            invoker = _default_http_invoker

        return self.registry.sync_agtools_manifest(
            normalized, invoker=invoker, supersede=True, manifest_group=group,
        )
