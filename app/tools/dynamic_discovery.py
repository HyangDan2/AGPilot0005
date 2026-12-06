"""WO-R35-FIX002-A (A-02 / A-03) — Dynamic Capability Discovery & Native AGCore Contracts.

Connects the three authoritative capability sources into UnifiedToolRegistry:
1. AGCore Native Capabilities (workspace.rag.search, workspace.file.write, legacy builtins)
2. AGTools Manifests (GET /api/v1/tools/manifest & GET /api/v1/r3/office/capabilities)
3. MCP Server Discovery (via OmniToolRuntime.ensure_catalogue)

AGCore NEVER duplicates AGTools schemas; AGTools schemas are fetched dynamically from
AGTools' authenticated manifest endpoints and validated before registration.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional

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

    def normalize_agtools_payload(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """Normalize either `/api/v1/tools/manifest` or `/api/v1/r3/office/capabilities` payloads."""
        if not isinstance(payload, Mapping):
            raise ToolSpecError("invalid_manifest_payload")
        if isinstance(payload.get("tools"), list):
            return dict(payload)
        if isinstance(payload.get("capabilities"), list):
            return dict(payload)
        # AGTools /api/v1/r3/office/capabilities returns {"capabilities": {name: {...}}}
        caps_map = payload.get("capabilities")
        if isinstance(caps_map, Mapping):
            entries: List[Dict[str, Any]] = []
            for cap_name, meta in caps_map.items():
                if not isinstance(meta, Mapping):
                    continue
                if meta.get("status") != "provided":
                    continue
                entries.append({
                    "name": cap_name,
                    "capability": cap_name,
                    "enabled": bool(meta.get("enabled", True)),
                    "available": bool(meta.get("available", True)),
                    "version": str(meta.get("version") or payload.get("version") or "1.0.0"),
                    "description": str(meta.get("description") or "").strip(),
                    "input_schema": meta.get("input_schema"),
                    "output_schema": dict(meta.get("output_schema") or {"type": "object"}),
                    "permission": meta.get("permission"),
                    "side_effect": meta.get("side_effect"),
                    "approval_required": bool(meta.get("approval_required", False)),
                    "timeout_seconds": float(meta.get("timeout_seconds") or 30.0),
                    "error_contract": dict(meta.get("error_contract") or {}),
                    "endpoint": {
                        "method": str(meta.get("method") or "POST"),
                        "path": str(meta.get("endpoint") or ""),
                        "timeout_seconds": float(meta.get("timeout_seconds") or 30.0),
                    },
                })
            return {"version": str(payload.get("version") or "1.0.0"), "capabilities": entries}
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
        if not resolved_base:
            self.registry.mark_agtools_stale("missing_agtools_base_url")
            raise ToolSpecError("missing_agtools_base_url")
        resolved_headers = self._default_headers(headers)
        resolved_timeout = float(timeout_seconds or self.timeout_seconds)
        group = manifest_group or manifest_path.strip("/").replace("/", "_")
        url = resolved_base + "/" + manifest_path.lstrip("/")
        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=resolved_timeout)
        try:
            resp = await client.get(url, headers=resolved_headers)
            if resp.status_code != 200:
                self.registry.mark_agtools_stale(f"http_{resp.status_code}")
                raise ToolSpecError(f"agtools_manifest_http_{resp.status_code}")
            raw_payload = resp.json()
            normalized = self.normalize_agtools_payload(raw_payload)
        except ToolSpecError as exc:
            # A2-01: Explicitly mark stale on normalization/contract failure too
            if not self.registry.agtools_stale_reason:
                self.registry.mark_agtools_stale(f"normalize_error:{exc}")
            raise
        except Exception as exc:  # noqa: BLE001
            self.registry.mark_agtools_stale(f"fetch_error:{type(exc).__name__}")
            raise ToolSpecError(f"agtools_manifest_fetch_failed:{exc}") from exc
        finally:
            if owns_client:
                await client.aclose()

        if invoker is None:
            async def _default_http_invoker(name: str, args: Dict[str, Any], endpoint: Dict[str, Any]) -> Any:
                method = str(endpoint.get("method") or "POST").upper()
                ep_path = str(endpoint.get("path") or "")
                if not ep_path:
                    raise ToolSpecError(f"missing_endpoint:{name}")
                remaining = dict(args or {})
                # Substitute declared path parameters (e.g. /documents/{doc_id}/outline)
                for key in list(remaining.keys()):
                    placeholder = "{" + key + "}"
                    if placeholder in ep_path:
                        ep_path = ep_path.replace(placeholder, str(remaining.pop(key)))
                ep_url = resolved_base + "/" + ep_path.lstrip("/")
                req_kwargs: Dict[str, Any] = {"headers": resolved_headers}
                # A2-01: Standard HTTP semantics — GET/HEAD/DELETE use query params, NEVER a JSON body!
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
