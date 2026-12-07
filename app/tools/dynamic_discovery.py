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

from app.workflow.registry import ToolSpecError, UnifiedToolRegistry, UnifiedToolSpec

__all__ = [
    "native_agcore_capability_specs",
    "DynamicCapabilityDiscovery",
]


def native_agcore_capability_specs() -> List[Dict[str, Any]]:
    """AGCore-owned Native Capability contracts (workspace.rag.search, workspace.file.write).

    AGTools capabilities (office.*, document.*, web.*, docx.*) are NOT defined here —
    they are owned and published by AGTools and discovered dynamically.
    """
    return [
        {
            "name": "rag.search",
            "namespace": "workspace",
            "version": "1.0.0",
            "capability": "workspace.rag.search",
            "source": "builtin",
            "permission": "read",
            "side_effect": "read",
            "approval_required": False,
            "timeout_seconds": 30.0,
            "description": "Search workspace documents for matching text snippets and hit count.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "workspace_id": {"type": "string", "description": "Active workspace ID"},
                    "query": {"type": "string", "description": "Search query term or phrase"},
                    "limit": {"type": "integer", "description": "Maximum hits to return", "minimum": 1, "maximum": 20},
                },
                "required": ["query"],
            },
            "output_schema": {
                "type": "object",
                "properties": {"hit_count": {"type": "integer"}, "hits": {"type": "array"}},
            },
            "error_contract": {
                "retryable_codes": ["transient_backend", "timeout", "temporarily_unavailable"],
                "terminal_codes": ["scope_mismatch", "invalid_arguments"],
            },
        },
        {
            "name": "file.write",
            "namespace": "workspace",
            "version": "1.0.0",
            "capability": "workspace.file.write",
            "source": "builtin",
            "permission": "write",
            "side_effect": "write",
            "approval_required": False,
            "timeout_seconds": 30.0,
            "description": "Write or update a text/markdown file in the active workspace.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "workspace_id": {"type": "string", "description": "Active workspace ID"},
                    "path": {"type": "string", "description": "Relative target file path (e.g. results/out.md)"},
                    "content": {"type": "string", "description": "Exact text content to write"},
                    "overwrite": {"type": "boolean", "description": "Allow overwriting an existing file"},
                },
                "required": ["path", "content"],
            },
            "output_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "bytes": {"type": "integer"}},
            },
            "error_contract": {
                "retryable_codes": [],
                "terminal_codes": ["scope_mismatch", "invalid_arguments", "approval_required"],
            },
        },
    ]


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

    def sync_native(self, *, handler_factory: Optional[Callable[[str], Callable[..., Any]]] = None) -> List[str]:
        """Register AGCore's own native capability contracts."""
        registered: List[str] = []
        for raw in native_agcore_capability_specs():
            spec = UnifiedToolSpec(**raw)
            handler = handler_factory(spec.qualified_name) if callable(handler_factory) else None
            self.registry.register(spec, handler=handler, supersede=True)
            registered.append(spec.qualified_name)
        return registered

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
                for key in list(remaining.keys()):
                    placeholder = "{" + key + "}"
                    if placeholder in ep_path:
                        ep_path = ep_path.replace(placeholder, str(remaining.pop(key)))
                if method not in ("GET", "HEAD", "DELETE"):
                    _attach_declared_workspace_refs(name, remaining, context)
                ep_url = resolved_base + "/" + ep_path.lstrip("/")
                req_kwargs: Dict[str, Any] = {"headers": _scope_headers(context)}
                if method in ("GET", "HEAD", "DELETE"):
                    if remaining:
                        req_kwargs["params"] = remaining
                else:
                    req_kwargs["json"] = remaining
                async with httpx.AsyncClient(timeout=float(endpoint.get("timeout_seconds") or resolved_timeout)) as c:
                    r = await c.request(method, ep_url, **req_kwargs)
                    r.raise_for_status()
                    return r.json()
            invoker = _default_http_invoker

        return self.registry.sync_agtools_manifest(
            normalized, invoker=invoker, supersede=True, manifest_group=group,
        )
