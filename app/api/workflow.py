"""WO-R36-PRE-FINAL — Shared Tool/Skill/MCP Management API (/api/v1/agent/workflows).

All legacy Workflow execution endpoints (/plan, /runs, /runs/*) and WorkflowService /
WorkflowRuntime have been physically deleted. Agentic execution enters strictly through
POST /api/v1/agent/runs. This router retains only read-only introspection and MCP server
management backed directly by the single OmniRuntimeBridge.
"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.core.auth import ExecutionScope, require_authenticated_caller
from app.workflow.mcp import (
    MCPConfigError,
    MCPError,
    MCPRegistrationError,
    MCPServerConfig,
)
from app.workflow.omni import get_omni_bridge
from app.workflow.safety import ExecutionContext, classify_principal
from app.workflow.transport import MCPTransportError

__all__ = [
    "MCPServerBody",
    "router",
]

router = APIRouter(prefix="/agent/workflows", tags=["agent-management"])


def _http(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _require_mcp_admin(scope: ExecutionScope) -> None:
    if not (scope.is_admin or classify_principal(scope) == "admin"):
        raise _http(403, "mcp_admin_required", "administrator role required for MCP server management")


def _execution_context(scope: ExecutionScope) -> ExecutionContext:
    return ExecutionContext(
        tenant_id=str(scope.tenant_id or ""),
        owner_id=str(scope.owner_id or ""),
        service_id=str(scope.service_id) if scope.service_id else None,
    )


class MCPServerBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    server_id: str
    transport: Literal["stdio", "streamable_http"] = "streamable_http"
    command_or_url: str
    allowed_tools: List[str] = Field(default_factory=list)
    timeout_seconds: float = 15.0
    max_retries: int = 2
    credential_ref: Optional[str] = None
    description: str = ""
    connect: bool = True
    tool_policies: Dict[str, str] = Field(default_factory=dict)
    policy_mode: Literal["advisory", "strict"] = "strict"
    shared: bool = False
    allowed_hosts: List[str] = Field(default_factory=list)
    command_allowlist: List[str] = Field(default_factory=list)
    allow_private_network: bool = False
    resource_roots: List[str] = Field(default_factory=list)
    working_dir: Optional[str] = None


@router.get("/tools")
async def list_tools(
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """List tools and capabilities visible to this caller via the single UnifiedToolRegistry."""
    bridge = get_omni_bridge()
    context = _execution_context(scope)
    registry = bridge.registry
    mcp_view = bridge.mcp.describe(context) if bridge.mcp is not None else {"servers": []}
    specs = registry.list_specs() if registry is not None else []
    accessible_mcp = bridge.mcp.accessible_servers(context) if bridge.mcp is not None else set()
    visible_tools: List[Dict[str, Any]] = []
    capabilities: List[str] = []
    for spec in specs:
        if spec.source == "mcp" and spec.server_id and spec.server_id not in accessible_mcp:
            continue
        capabilities.append(spec.qualified_name)
        visible_tools.append(spec.model_dump(mode="json"))
    return JSONResponse(
        status_code=200,
        content={
            "tools": visible_tools,
            "capabilities": sorted(set(capabilities)),
            "scope": {
                "tenant_id": context.tenant_id,
                "owner_id": context.owner_id,
                "service_id": context.service_id,
            },
            "mcp": mcp_view,
        },
    )


@router.get("/skills")
async def list_skills(
    query: Optional[str] = Query(default=None),
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    bridge = get_omni_bridge()
    summaries = bridge.skills.discover_skills(query=query) if bridge.skills is not None else []
    return JSONResponse(
        status_code=200,
        content={
            "skills": [summary.model_dump(mode="json") for summary in summaries],
            "loaded": bridge.skills.loaded_skill_count() if bridge.skills is not None else 0,
        },
    )


@router.post("/mcp/servers")
async def register_mcp_server(
    body: MCPServerBody,
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """Register (and optionally connect) an MCP server — administrator only."""
    _require_mcp_admin(scope)
    bridge = get_omni_bridge()
    if bridge.mcp is None:
        raise _http(503, "mcp_unavailable", "MCP manager is not configured")
    try:
        config = MCPServerConfig(
            server_id=body.server_id,
            transport=body.transport,
            command_or_url=body.command_or_url,
            allowed_tools=tuple(body.allowed_tools),
            timeout_seconds=body.timeout_seconds,
            max_retries=body.max_retries,
            credential_ref=body.credential_ref,
            description=body.description,
            tenant_id=None if body.shared else scope.tenant_id,
            owner_id=None if body.shared else scope.owner_id,
            service_id=None if body.shared else (scope.service_id or None),
            shared=body.shared,
            tool_policies=dict(body.tool_policies),
            policy_mode=body.policy_mode,
            allowed_hosts=tuple(body.allowed_hosts),
            command_allowlist=tuple(body.command_allowlist),
            allow_private_network=body.allow_private_network,
            resource_roots=tuple(body.resource_roots),
            working_dir=body.working_dir,
        )
        bridge.mcp.register_server(config)
    except MCPRegistrationError as exc:
        raise _http(409, "mcp_server_exists", str(exc)) from exc
    except (MCPConfigError, ValueError, TypeError) as exc:
        raise _http(400, "mcp_config_invalid", str(exc)) from exc

    report: Dict[str, Any] = {
        "server_id": config.server_id,
        "state": bridge.mcp.state(config.server_id).value,
        "policy_mode": config.policy_mode,
        "access": config.access.as_dict(),
    }
    if body.connect:
        try:
            await bridge.mcp.connect(config.server_id)
            discovery = await bridge.mcp.discover_tools(config.server_id)
            report.update(
                {
                    "state": bridge.mcp.state(config.server_id).value,
                    "registered_tools": list(discovery.registered),
                    "blocked_tools": list(discovery.blocked),
                    "reasons": dict(discovery.reasons),
                }
            )
        except (MCPError, MCPTransportError) as exc:
            report.update({"state": bridge.mcp.state(config.server_id).value, "error": str(exc)})
            return JSONResponse(status_code=202, content=report)
    return JSONResponse(status_code=201, content=report)


@router.get("/mcp/servers")
async def list_mcp_servers(
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """List the servers visible to this caller (their own + shared), endpoints masked."""
    bridge = get_omni_bridge()
    if bridge.mcp is None:
        return JSONResponse(status_code=200, content={"servers": []})
    context = _execution_context(scope)
    return JSONResponse(status_code=200, content=bridge.mcp.describe(context))


@router.delete("/mcp/servers/{server_id}")
async def delete_mcp_server(
    server_id: str,
    scope: ExecutionScope = Depends(require_authenticated_caller),
) -> JSONResponse:
    """Remove a server and close its transport — administrator only."""
    _require_mcp_admin(scope)
    bridge = get_omni_bridge()
    if bridge.mcp is None:
        raise _http(503, "mcp_unavailable", "MCP manager is not configured")
    context = _execution_context(scope)
    if server_id not in bridge.mcp.accessible_servers(context):
        raise _http(404, "mcp_server_not_found", server_id)
    await bridge.mcp.close(server_id)
    specs = [
        spec.qualified_name for spec in (bridge.registry.list_specs() if bridge.registry else [])
        if spec.qualified_name.startswith(f"mcp.{server_id}.")
    ]
    if bridge.registry is not None:
        for name in specs:
            bridge.registry.unregister(name)
    bridge.mcp.unregister_server(server_id)
    return JSONResponse(status_code=200, content={"server_id": server_id, "removed_tools": specs})
