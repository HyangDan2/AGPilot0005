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

    def __init__(self, registry: UnifiedToolRegistry) -> None:
        self.registry = registry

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
                    "description": str(meta.get("description") or meta.get("note") or cap_name),
                    "input_schema": dict(meta.get("input_schema") or {"type": "object", "properties": {}}),
                    "output_schema": dict(meta.get("output_schema") or {"type": "object"}),
                    "permission": str(meta.get("permission") or ("read" if meta.get("side_effect", "read") in ("none", "read") else "write")),
                    "side_effect": str(meta.get("side_effect") or "read"),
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
        base_url: str,
        *,
        manifest_path: str = "/api/v1/tools/manifest",
        headers: Optional[Mapping[str, str]] = None,
        invoker: Optional[Callable[..., Any]] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        timeout_seconds: float = 5.0,
    ) -> Dict[str, Any]:
        """Fetch an authenticated AGTools manifest over HTTP and synchronize UnifiedToolRegistry.

        On HTTP, transport, or schema validation failure, marks AGTools contracts stale so
        stale contracts cannot be executed silently (fail-closed).
        """
        url = base_url.rstrip("/") + "/" + manifest_path.lstrip("/")
        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=timeout_seconds)
        try:
            resp = await client.get(url, headers=dict(headers or {}))
            if resp.status_code != 200:
                self.registry.mark_agtools_stale(f"http_{resp.status_code}")
                raise ToolSpecError(f"agtools_manifest_http_{resp.status_code}")
            raw_payload = resp.json()
            normalized = self.normalize_agtools_payload(raw_payload)
        except ToolSpecError:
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
                ep_url = base_url.rstrip("/") + "/" + ep_path.lstrip("/")
                async with httpx.AsyncClient(timeout=float(endpoint.get("timeout_seconds") or 30.0)) as c:
                    r = await c.request(method, ep_url, json=args, headers=dict(headers or {}))
                    r.raise_for_status()
                    return r.json()
            invoker = _default_http_invoker

        return self.registry.sync_agtools_manifest(normalized, invoker=invoker, supersede=True)
