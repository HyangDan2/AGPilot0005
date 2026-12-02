"""WO-PRERELEASE-01 WP-09: Artifact Viewer previews and PDF export through AGCore.

The browser reaches AGTools only through AGCore for these conversions: AGCore checks the caller's
workspace access, reads the file and forwards the bytes to AGTools' render API with the caller's
identity. Nothing is stored; previews and PDFs are produced on request.

* ``GET  /workspaces/{id}/files/{file_id}/preview``  structured DOCX/XLSX/PPTX preview
* ``GET  /workspaces/{id}/files/{file_id}/pdf``      the file as a verified PDF
* ``POST /render/pdf``                               Markdown/HTML/text/code/JSON content as PDF
* ``GET  /render/capabilities``                      what this deployment can produce
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any, Dict, Optional, Tuple

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from app.config import settings
from app.core.auth import ExecutionScope

router = APIRouter(tags=["Render"])

OFFICE = {".docx", ".xlsx", ".pptx"}
MARKDOWN = {".md", ".markdown"}
HTML = {".html", ".htm"}
JSON_EXT = {".json"}
MAX_RENDER_BYTES = 20 * 1024 * 1024
_TRANSPORT: Optional[httpx.BaseTransport] = None  # tests substitute AGTools here


def _headers(scope: ExecutionScope) -> Dict[str, str]:
    headers = {"X-Tenant-Id": scope.tenant_id or "default_tenant", "X-Owner-Id": scope.owner_id or "", "Accept": "*/*"}
    if settings.AGTOOLS_TOKEN:
        headers["Authorization"] = f"Bearer {settings.AGTOOLS_TOKEN}"
    return headers


def _call(method: str, path: str, scope: ExecutionScope, **kwargs: Any) -> httpx.Response:
    try:
        with httpx.Client(timeout=120, trust_env=False, transport=_TRANSPORT) as client:
            response = client.request(method, settings.AGTOOLS_URL.rstrip("/") + path, headers=_headers(scope), **kwargs)
    except httpx.HTTPError as exc:
        raise HTTPException(503, {"code": "render_unavailable", "message": "document engine unreachable"}) from exc
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail")
        except Exception:  # noqa: BLE001
            detail = None
        if not isinstance(detail, dict):
            detail = {"code": "render_failed", "message": f"document engine answered {response.status_code}"}
        raise HTTPException(response.status_code if response.status_code < 500 else 502, detail)
    return response


def _pdf(response: httpx.Response) -> Response:
    headers = {key: value for key, value in response.headers.items()
               if key.lower() in ("content-disposition", "x-pdf-pages", "x-pdf-fidelity", "x-pdf-content", "x-pdf-range")}
    headers["Cache-Control"] = "no-store"
    headers["X-Content-Type-Options"] = "nosniff"
    return Response(content=response.content, media_type="application/pdf", headers=headers)


def text_format(name: str) -> Optional[str]:
    ext = PurePosixPath(name or "").suffix.lower()
    if ext in MARKDOWN:
        return "markdown"
    if ext in HTML:
        return "html"
    if ext in JSON_EXT:
        return "json"
    return None


def _file_bytes(runtime, workspace_id: str, file_id: str, scope: ExecutionScope, revision: Optional[int]) -> Tuple[Any, bytes]:
    metadata = runtime.manager.get_file_metadata(workspace_id, file_id, scope)
    chunks = []
    size = 0
    for chunk in runtime.manager.iter_file(workspace_id, file_id, scope, revision):
        size += len(chunk)
        if size > MAX_RENDER_BYTES:
            raise HTTPException(413, {"code": "input_too_large", "message": "the file is larger than 20 MiB"})
        chunks.append(chunk)
    return metadata, b"".join(chunks)


def preview_file(runtime, workspace_id: str, file_id: str, scope: ExecutionScope, revision: Optional[int]) -> Dict[str, Any]:
    metadata, data = _file_bytes(runtime, workspace_id, file_id, scope, revision)
    if PurePosixPath(metadata.name).suffix.lower() not in OFFICE:
        raise HTTPException(415, {"code": "unsupported_media_type", "message": "structured preview supports DOCX, XLSX and PPTX"})
    response = _call("POST", "/render/preview", scope,
                     files={"file": (metadata.name, data, metadata.mime_type or "application/octet-stream")})
    result = response.json()
    result.update({"file_id": file_id, "revision": metadata.revision})
    return result


def pdf_file(runtime, workspace_id: str, file_id: str, scope: ExecutionScope, revision: Optional[int],
             *, fidelity: str = "auto", sheet: str = "", row_limit: Optional[int] = None) -> Response:
    metadata, data = _file_bytes(runtime, workspace_id, file_id, scope, revision)
    name = metadata.name
    stem = name.rsplit(".", 1)[0]
    ext = PurePosixPath(name).suffix.lower()
    if ext in OFFICE or ext == ".pdf":
        # WO-R33 WP-08.2: the whole document (or an explicit, stated range) — never the preview's rows.
        form = {"title": stem, "fidelity": fidelity or "auto"}
        if sheet:
            form["sheet"] = sheet
        if row_limit is not None:
            form["row_limit"] = str(int(row_limit))
        return _pdf(_call("POST", "/render/pdf/file", scope,
                          files={"file": (name, data, metadata.mime_type or "application/octet-stream")},
                          data=form))
    from app.workspace.ingest import _is_textual

    if not _is_textual(name, metadata.mime_type):
        raise HTTPException(415, {"code": "unsupported_format", "message": f"{name} cannot be exported to PDF"})
    fmt = text_format(name) or ("text" if ext in (".txt", ".log", "") else "code")
    content = data.decode("utf-8", errors="replace")
    return _pdf(_call("POST", "/render/pdf", scope, json={"format": fmt, "content": content, "title": stem}))


def _scope(request: Request) -> ExecutionScope:
    from app.workspace.api import get_scope

    return get_scope(request)


@router.get("/render/capabilities")
def render_capabilities(scope: ExecutionScope = Depends(_scope)) -> Dict[str, Any]:
    try:
        return _call("GET", "/render/capabilities", scope).json()
    except HTTPException as exc:
        return {"preview": [], "pdf": {"available": False}, "unavailable": exc.detail}


@router.post("/render/preview")
async def render_upload_preview(request: Request, scope: ExecutionScope = Depends(_scope)) -> Dict[str, Any]:
    """WP-12: structured preview of an uploaded DOCX/XLSX/PPTX (a browser-local example). Nothing is stored."""
    from app.core.http_uploads import parse_multipart_upload

    content_type = request.headers.get("content-type", "")
    if content_type.partition(";")[0].strip().lower() != "multipart/form-data":
        raise HTTPException(415, {"code": "multipart_required", "message": "upload the file as multipart/form-data"})
    body = await request.body()
    if len(body) > MAX_RENDER_BYTES + 64 * 1024:
        raise HTTPException(413, {"code": "input_too_large", "message": "the file is larger than 20 MiB"})
    filename, mime, data, _ = parse_multipart_upload(content_type, body, single_file=True)
    if not data or PurePosixPath(filename or "").suffix.lower() not in OFFICE:
        raise HTTPException(415, {"code": "unsupported_media_type", "message": "structured preview supports DOCX, XLSX and PPTX"})
    return _call("POST", "/render/preview", scope, files={"file": (filename, data, mime or "application/octet-stream")}).json()


@router.post("/render/pdf")
def render_pdf(payload: Dict[str, Any] = Body(...), scope: ExecutionScope = Depends(_scope)) -> Response:
    fmt = str(payload.get("format") or "").lower()
    if fmt not in ("markdown", "html", "text", "code", "json"):
        raise HTTPException(415, {"code": "unsupported_format", "message": f"cannot export {fmt or 'this content'} to PDF"})
    content = payload.get("content")
    if not isinstance(content, str) or not content.strip():
        raise HTTPException(422, {"code": "missing_content", "message": "content is required"})
    return _pdf(_call("POST", "/render/pdf", scope, json={
        "format": fmt, "content": content, "title": str(payload.get("title") or "")[:200],
        "language": str(payload.get("language") or "")[:40],
    }))


def install_workspace_render_routes(workspace_router, get_scope, get_runtime, guarded) -> None:
    """Attach the per-file routes to the workspace router (same scope and error handling)."""

    @workspace_router.get("/{workspace_id}/files/{file_id}/preview")
    @guarded
    def file_preview(workspace_id: str, file_id: str, revision: Optional[int] = Query(default=None),
                     scope: ExecutionScope = Depends(get_scope), runtime=Depends(get_runtime)) -> Dict[str, Any]:
        return preview_file(runtime, workspace_id, file_id, scope, revision)

    @workspace_router.get("/{workspace_id}/files/{file_id}/pdf")
    @guarded
    def file_pdf(workspace_id: str, file_id: str, revision: Optional[int] = Query(default=None),
                 fidelity: str = Query(default="auto"), sheet: str = Query(default=""),
                 row_limit: Optional[int] = Query(default=None, ge=1),
                 scope: ExecutionScope = Depends(get_scope), runtime=Depends(get_runtime)) -> Response:
        return pdf_file(runtime, workspace_id, file_id, scope, revision, fidelity=fidelity, sheet=sheet, row_limit=row_limit)

    @workspace_router.get("/{workspace_id}/files/{file_id}/layout")
    @guarded
    def file_layout(workspace_id: str, file_id: str, revision: Optional[int] = Query(default=None),
                    max_pages: int = Query(default=8, ge=1, le=24),
                    scope: ExecutionScope = Depends(get_scope), runtime=Depends(get_runtime)) -> Dict[str, Any]:
        """WO-R33 WP-08.1: layout-faithful page images (labelled) next to the structured preview."""
        metadata, data = _file_bytes(runtime, workspace_id, file_id, scope, revision)
        payload = _call("POST", "/render/layout", scope,
                        files={"file": (metadata.name, data, metadata.mime_type or "application/octet-stream")},
                        data={"max_pages": str(max_pages)}).json()
        payload["file_id"], payload["revision"] = file_id, revision or metadata.revision
        return payload


# --------------------------------------------------------------------------- WP-12 examples
@router.post("/document-examples", status_code=201)
async def register_document_example(request: Request, scope: ExecutionScope = Depends(_scope)) -> Dict[str, Any]:
    """Store one example DOCX/XLSX/PPTX in the caller's AGTools space; answer id + outline.

    Called by the browser only when the user applies an example to a generation request.
    """
    from app.core.http_uploads import parse_multipart_upload
    from app.knowledge.document_examples import format_of, outline_from_preview

    content_type = request.headers.get("content-type", "")
    if content_type.partition(";")[0].strip().lower() != "multipart/form-data":
        raise HTTPException(415, {"code": "multipart_required", "message": "upload the example as multipart/form-data"})
    body = await request.body()
    if len(body) > MAX_RENDER_BYTES + 64 * 1024:
        raise HTTPException(413, {"code": "input_too_large", "message": "the example is larger than 20 MiB"})
    filename, mime, data, _ = parse_multipart_upload(content_type, body, single_file=True)
    fmt = format_of(filename or "")
    if not data or fmt is None:
        raise HTTPException(415, {"code": "unsupported_example", "message": "examples must be DOCX, XLSX or PPTX files"})
    if len(filename) > 200 or any(c in filename for c in ("/", "\\", "\x00", "\r", "\n")):
        raise HTTPException(422, {"code": "invalid_filename", "message": "invalid example file name"})
    mime = mime or "application/octet-stream"
    preview = _call("POST", "/render/preview", scope, files={"file": (filename, data, mime)}).json()
    stored = _call("POST", "/knowledge/documents", scope, files={"file": (filename, data, mime)}).json()
    document = stored.get("document") or {}
    return {
        "document_id": document.get("document_id"),
        "name": filename,
        "format": fmt,
        "outline": outline_from_preview(preview),
        "revision": document.get("revision"),
    }


@router.delete("/document-examples/{document_id}", status_code=204)
def delete_document_example(document_id: str, scope: ExecutionScope = Depends(_scope)) -> Response:
    import re

    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", document_id):
        raise HTTPException(404, {"code": "not_found", "message": "unknown example"})
    try:
        _call("DELETE", f"/knowledge/documents/{document_id}", scope)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
    return Response(status_code=204)
