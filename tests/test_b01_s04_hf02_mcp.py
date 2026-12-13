import asyncio

import pytest

from app.workflow.mcp import MCPClientManager, MCPServerConfig, MCPToolDenied, MCPUnavailable
from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
from app.workflow.registry import UnifiedToolRegistry, register_native_builtins
from app.workflow.safety import ExecutionContext
from app.workflow.transport import JsonRpcSession, _list_all_tools

INPUT = {"type": "object", "properties": {"value": {"type": ["null", "integer"]}}, "required": ["value"]}
OUTPUT = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object", "properties": {"kind": {"enum": ["ok"]}, "count": {"type": "integer", "minimum": 1}},
        "required": ["kind", "count"], "additionalProperties": False,
    }}},
    "required": ["items"], "additionalProperties": False,
}
WIRE = {"content": [{"type": "text", "text": "legacy text", "annotations": {"priority": 0.5}}],
        "structuredContent": {"items": [{"kind": "ok", "count": 2}]}}


class ProtocolFixture:
    def __init__(self):
        self.session = JsonRpcSession()
        self.session.server_capabilities = {"tools": {"listChanged": True}}
        self.tools = [{"name": "read", "inputSchema": INPUT, "outputSchema": OUTPUT}]
        self.wire = WIRE
        self.list_calls = 0
        self.executions = 0

    async def initialize(self):
        pass

    async def close(self):
        pass

    async def list_tools(self):
        self.list_calls += 1
        await asyncio.sleep(0)
        return list(self.tools)

    async def call_tool_result(self, name, arguments):
        self.executions += 1
        return self.wire

    def changed(self):
        self.session.receive({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})


async def setup_manager():
    registry = UnifiedToolRegistry()
    register_native_builtins(registry)
    clients = {"alpha": ProtocolFixture(), "beta": ProtocolFixture()}
    manager = MCPClientManager(registry, client_factory=lambda config, secret: clients[config.server_id])
    for server in clients:
        manager.register_server(MCPServerConfig(
            server_id=server, command_or_url="http://127.0.0.1:9/mcp", allowed_hosts=("127.0.0.1",),
            allow_private_network=True, shared=True, allowed_tools=("read", "extra"), policy_mode="strict",
            tool_policies={"read": "read_only", "extra": "read_only"},
        ))
        await manager.ensure_tools(server)
    runtime = OmniToolRuntime(registry=registry, mcp=manager, context=ExecutionContext(tenant_id="fixture", owner_id="alice"),
                              progressive_discovery=True)
    return manager, registry, clients, runtime


@pytest.mark.asyncio
async def test_f04_full_schema_and_wire_flow_through_omni():
    manager, registry, clients, runtime = await setup_manager()
    try:
        spec = registry.require("mcp.alpha.read")
        assert spec.input_schema == INPUT and spec.output_schema == OUTPUT
        assert runtime.discover_catalog({"name": spec.qualified_name})["output_schema"] == OUTPUT
        result = await runtime.execute(spec.qualified_name, {"value": None})
        assert result["mcp_result"] == WIRE
        assert result["content"] == "legacy text"
        for structured in (None, {"items": [{"count": 2}]}, {"items": [{"kind": "bad", "count": 2}]},
                           {"items": [{"kind": "ok", "count": 0}]}, {"items": [], "extra": True}):
            clients["alpha"].wire = {"content": WIRE["content"], "structuredContent": structured}
            with pytest.raises(OmniToolError, match="mcp_output_schema_mismatch"):
                await runtime.execute(spec.qualified_name, {"value": 3})
        clients["alpha"].wire = {"content": WIRE["content"], "isError": True}
        with pytest.raises(OmniToolError) as exc:
            await runtime.execute(spec.qualified_name, {"value": 3})
        assert exc.value.code == "mcp_tool_error"
        assert exc.value.context["raw_result"]["mcp_result"]["isError"] is True
        clients["alpha"].tools = [{"name": "read", "inputSchema": INPUT}]
        await manager.discover_tools("alpha")
        assert registry.require(spec.qualified_name).output_schema is None
        runtime.discover_catalog({"name": spec.qualified_name})
        clients["alpha"].wire = {"content": WIRE["content"]}
        assert (await runtime.execute(spec.qualified_name, {"value": 4}))["content"] == "legacy text"
    finally:
        await manager.close_all()


@pytest.mark.asyncio
async def test_f06_snapshot_remove_empty_failure_recovery_and_multi_server_isolation():
    manager, registry, clients, runtime = await setup_manager()
    try:
        alpha = clients["alpha"]
        old = registry.require("mcp.alpha.read")
        beta = registry.require("mcp.beta.read")
        builtin = registry.require("math.calculate")
        runtime.discover_catalog({"name": old.qualified_name})
        alpha.tools += [{"name": "extra", "inputSchema": INPUT}, {"name": "blocked", "inputSchema": INPUT}]
        for _ in range(5):
            alpha.changed()
        assert not manager.catalogue_current("alpha")
        await alpha_refresh(manager)
        assert alpha.list_calls == 2
        assert registry.require(old.qualified_name) is old
        assert registry.get("mcp.alpha.blocked") is None
        assert registry.get("mcp.alpha.extra") is not None
        alpha.tools = [{"name": "read", "inputSchema": {"type": "object"}, "outputSchema": OUTPUT}]
        alpha.changed()
        await alpha_refresh(manager)
        assert registry.get("mcp.alpha.extra") is None
        with pytest.raises(OmniToolError, match="capability_contract_stale"):
            await runtime.execute(old.qualified_name, {"value": 1})
        with pytest.raises(MCPToolDenied, match="capability_contract_stale"):
            await manager.call_tool("alpha", "read", {}, expected_spec=old, context=runtime.context)
        alpha.tools += [{"name": "extra", "inputSchema": {"type": "invalid_type"}}]
        with pytest.raises(MCPUnavailable):
            await manager.discover_tools("alpha")
        assert registry.get("mcp.alpha.extra") is None
        assert runtime.evidence_source(old.qualified_name) is None
        assert "mcp.alpha.read" not in runtime.tool_names()
        calls_before_recovery = alpha.executions
        with pytest.raises(MCPUnavailable, match="mcp_list_tools_failed"):
            await manager.call_tool("alpha", "read", {"value": 4}, context=runtime.context)
        assert alpha.executions == calls_before_recovery
        assert registry.get("mcp.beta.read") is beta
        assert registry.get("math.calculate") is builtin

        alpha.tools = [{"name": "extra", "inputSchema": INPUT, "outputSchema": OUTPUT}]
        await manager.discover_tools("alpha")
        assert manager.catalogue_current("alpha")
        assert old.qualified_name not in runtime.tool_names()
        recovered_name = "mcp.alpha.extra"
        assert recovered_name in runtime.tool_names()
        recovered = runtime.discover_catalog({"name": recovered_name})
        assert recovered["parameters"] == INPUT and recovered["output_schema"] == OUTPUT
        assert (await runtime.execute(recovered_name, {"value": 4}))["mcp_result"] == WIRE
        assert alpha.executions == calls_before_recovery + 1

        alpha.tools = []
        await manager.discover_tools("alpha")
        assert manager.catalogue_current("alpha")
        assert registry.get(old.qualified_name) is None
        assert registry.get("mcp.beta.read") is beta
    finally:
        await manager.close_all()


async def alpha_refresh(manager):
    for _ in range(30):
        if manager.catalogue_current("alpha"):
            return
        await asyncio.sleep(0.01)
    pytest.fail("notification refresh did not settle")


@pytest.mark.asyncio
async def test_tools_list_requires_all_pages_and_rejects_invalid_cursor():
    async def request(method, params):
        assert method == "tools/list"
        return pages[params.get("cursor")]

    pages = {None: {"tools": [{"name": "one"}], "nextCursor": "next"},
             "next": {"tools": [{"name": "two"}]}}
    assert [item["name"] for item in await _list_all_tools(request)] == ["one", "two"]
    pages["next"]["nextCursor"] = "next"
    with pytest.raises(Exception, match="pagination cursor"):
        await _list_all_tools(request)
    pages["next"] = {}
    with pytest.raises(Exception, match="missing tools array"):
        await _list_all_tools(request)
