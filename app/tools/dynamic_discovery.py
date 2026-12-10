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
from pathlib import PurePosixPath
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import httpx
from urllib.parse import quote

from app.workflow.registry import ToolSpecError, UnifiedToolRegistry, UnifiedToolSpec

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


def _with_evidence_fields(body: Any, document_id: str) -> Any:
    """WO-B01-S02 U2.4 (§8.1): common read fields on a ``document.*`` result.

    The id is the one the run uses (``att-...`` for an attachment, immutable: revision 1). A locator
    is set only from a page the service itself returned; otherwise it is absent, never guessed.
    """
    if not isinstance(body, dict):
        return body
    from app.core.session_attachments import is_session_attachment

    pages = sorted({
        int(page) for page in (
            body.get("page"), (body.get("source") or {}).get("page") if isinstance(body.get("source"), dict) else None,
            *[(item.get("source") or {}).get("page") for item in body.get("chunks") or [] if isinstance(item, dict)
              and isinstance(item.get("source"), dict)],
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
    if sheets and len({s["sheet"] for s in sheets}) == 1:
        fields["locator"] = {"unit": "sheet_rows", "sheet": sheets[0]["sheet"],
                             "row_start": min(s["row_start"] for s in sheets),
                             "row_end": max(s.get("row_end") or s["row_start"] for s in sheets), "gaps": ["cell_range"]}
    elif slides:
        fields["locator"] = {"unit": "slides", "slide_start": slides[0], "slide_end": slides[-1]}
    elif rows:
        fields["locator"] = {"unit": "rows", "row_start": min(r[0] for r in rows), "row_end": max(r[1] for r in rows),
                             "gaps": ["column_range"]}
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


async def _document_tool_error(document_id: str, exc: Exception):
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
        return await _status_error(document_id, missing_part=status == 404)
    if status == 413:
        return OmniToolError("file_too_large", "document exceeds the service limit", context=context)
    if status == 415:
        return OmniToolError("unsupported_media_type", "document format is not supported", context=context)
    return OmniToolError("invalid_request", "document service refused the request",
                         context={**context, "reason": "upstream_rejected", "upstream_status": status})


_UNREADABLE_STATES = ("failed", "queued", "processing", "deleting", "deleted")


async def _status_error(document_id: str, *, missing_part: bool = False):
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

            def _attach_declared_workspace_refs(
                tool_name: str, payload: Dict[str, Any], context: Any,
            ) -> None:
                """Declarative manifest-driven workspace ref resolution (ZERO hardcoded field tables,
                ZERO fabricated ExecutionScope — uses server-verified current_execution_scope only).
                """
                spec = self.registry.get(tool_name)
                if spec is None:
                    return
                props = (spec.input_schema or {}).get("properties") or {}
                ref_mappings: List[Tuple[str, str]] = []
                for field_name, field_schema in props.items():
                    if not isinstance(field_schema, Mapping):
                        continue
                    ws_ref = field_schema.get("x-workspace-ref")
                    if isinstance(ws_ref, Mapping) and ws_ref.get("content_field"):
                        ref_mappings.append((str(field_name), str(ws_ref["content_field"])))
                if not ref_mappings:
                    return
                try:
                    from app.core.auth import current_execution_scope, current_run_workspace_binding
                    from app.workspace.runtime import get_runtime
                    from app.workspace.tools import resolve_file

                    scope = current_execution_scope.get()
                    binding = current_run_workspace_binding.get()
                    ws_id = (
                        (getattr(binding, "workspace_id", None) if binding is not None else None)
                        or (getattr(context, "workspace_id", None) if context is not None else None)
                    )
                    if not ws_id or scope is None or not getattr(scope, "authenticated", False):
                        return
                    manager = get_runtime().manager
                except Exception:  # noqa: BLE001
                    return
                for ref_k, b64_k in ref_mappings:
                    raw_ref = payload.get(ref_k)
                    if not isinstance(raw_ref, str) or not raw_ref.strip() or payload.get(b64_k):
                        continue
                    candidate = raw_ref.strip()
                    ident = None
                    try:
                        ident = resolve_file(manager, str(ws_id), scope, path=candidate)
                    except Exception:  # noqa: BLE001
                        try:
                            ident = resolve_file(manager, str(ws_id), scope, file_id=candidate)
                        except Exception:  # noqa: BLE001
                            ident = None
                    if ident is None:
                        continue
                    try:
                        raw_bytes = b"".join(manager.iter_file(str(ws_id), ident.file_id, scope, revision=ident.revision))
                        if raw_bytes:
                            payload[b64_k] = base64.b64encode(raw_bytes).decode("ascii")
                    except Exception:  # noqa: BLE001
                        continue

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
                if method not in ("GET", "HEAD", "DELETE"):
                    _attach_declared_workspace_refs(name, remaining, context)
                ep_url = resolved_base + "/" + ep_path.lstrip("/")
                req_kwargs: Dict[str, Any] = {"headers": attachment_headers or _scope_headers(context)}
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
                        return _with_evidence_fields(body, document_id)
                except httpx.HTTPError as exc:
                    if document_id is None:
                        raise
                    raise await _document_tool_error(document_id, exc) from exc
            invoker = _default_http_invoker

        return self.registry.sync_agtools_manifest(
            normalized, invoker=invoker, supersede=True, manifest_group=group,
        )
