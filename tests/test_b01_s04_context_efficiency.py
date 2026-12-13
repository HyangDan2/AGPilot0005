import json

import pytest

from app.core.auth import ExecutionScope
from app.runtime.context import ContextManager, execution_snapshot, project_pinned_results
from app.runtime.state import AgentState
from app.schemas.gateway import FunctionCall, GatewayMessage, ToolCall
from app.workflow.omni_tools import CATALOG_DISCOVER_TOOL, OmniToolError, OmniToolRuntime
from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec
from app.workspace.runtime import get_runtime
from app.workspace.tools import install_workspace_tools


def _names(runtime):
    return [item["function"]["name"] for item in runtime.definitions()]


@pytest.mark.asyncio
async def test_extension_discovery_pages_load_exact_output_schema_and_revalidate_scope():
    registry = UnifiedToolRegistry()
    input_schema = {"type": "object", "properties": {"needle": {"type": "string"}}, "required": ["needle"]}
    output_schema = {"type": "object", "properties": {"fields": {"type": "array", "items": {"type": "string"}}}}
    for index in range(14):
        registry.register(UnifiedToolSpec(
            name=f"lookup_{index:02d}", namespace="inventory", capability=f"inventory.lookup_{index:02d}",
            source="agtools", side_effect="read", description="Search inventory entries.",
            input_schema=input_schema, output_schema=output_schema,
        ))
    registry.register(UnifiedToolSpec(name="status", namespace="system", capability="system.status"))
    registry.register(UnifiedToolSpec(name="owner", namespace="mcp.restricted", capability="restricted.owner",
                                      source="mcp", side_effect="read"))

    class McpAcl:
        @staticmethod
        def servers(context):
            return []

    runtime = OmniToolRuntime(registry=registry, mcp=McpAcl(), progressive_discovery=True,
                              rules={"tools.deny": ["inventory.lookup_02"]})
    assert _names(runtime) == ["system.status", CATALOG_DISCOVER_TOOL]
    page = await runtime.execute(CATALOG_DISCOVER_TOOL, {"query": "inventory"})
    assert len(page["tools"]) == 12
    tail = await runtime.execute(CATALOG_DISCOVER_TOOL, {"offset": page["next_offset"]})
    assert [item["name"] for item in tail["tools"]] == ["inventory.lookup_13"]
    assert tail["next_offset"] is None
    detail = await runtime.execute(CATALOG_DISCOVER_TOOL, {"name": "inventory.lookup_13"})
    assert detail["parameters"] == input_schema and detail["output_schema"] == output_schema
    assert "inventory.lookup_13" in _names(runtime)
    previous = registry.require("inventory.lookup_13")
    registry.register(previous.model_copy(update={"version": "1.1.0"}), replace=True)
    assert "inventory.lookup_13" not in _names(runtime)
    with pytest.raises(OmniToolError, match="Load the current tool schema"):
        await runtime.execute("inventory.lookup_13", {"needle": "bound to old schema"})
    updated = await runtime.execute(CATALOG_DISCOVER_TOOL, {"name": "inventory.lookup_13"})
    assert updated["version"] == "1.1.0"
    for name in ("mcp.restricted.owner", "inventory.lookup_02"):
        with pytest.raises(OmniToolError, match="not available"):
            await runtime.execute(CATALOG_DISCOVER_TOOL, {"name": name})
    registry.mark_agtools_stale("fixture_failed_refresh")
    assert "inventory.lookup_13" not in _names(runtime)
    assert (await runtime.execute(CATALOG_DISCOVER_TOOL, {}))["tools"] == []


def test_offloads_only_previous_exact_pinned_read_and_restores_from_existing_storage():
    scope = ExecutionScope(authenticated=True, auth_source="trusted_proxy", tenant_id="s04-context",
                           owner_id="owner", service_id="agcore-test", role="user")
    ws = get_runtime().manager.create_workspace(scope, "context projection fixture")
    body = "quarterly report source line " * 500
    store = get_runtime().manager
    file = store.upload_file(ws.workspace_id, scope, "report.txt", [body.encode()])
    registry = UnifiedToolRegistry()
    install_workspace_tools(registry)
    runtime = OmniToolRuntime(registry=registry, workspace_id=ws.workspace_id, progressive_discovery=True)

    def pair(call_id, revision):
        name = "workspace.read_file"
        call = ToolCall(id=call_id, function=FunctionCall(name=name, arguments=json.dumps({"file_id": file.file_id})))
        payload = {"status": "ok", "result": {"file_id": file.file_id, "revision": revision,
                                               "content_hash": file.content_hash, "text": body}}
        return [GatewayMessage(role="assistant", tool_calls=[call]),
                GatewayMessage(role="tool", name=name, tool_call_id=call_id, content=json.dumps(payload))]

    messages = [GatewayMessage(role="user", content="Read and summarize the source."),
                *pair("stale", file.revision + 1), *pair("old", file.revision), *pair("active", file.revision)]
    state = AgentState(run_id="fixture", workspace_id=ws.workspace_id, conversation_id="fixture-conv",
                       workspace_bound=True, execution_scope=scope, shared_runtime=runtime,
                       request_message="Read and summarize the source.", messages=messages,
                       reference_pins={file.file_id: {"revision": file.revision, "content_hash": file.content_hash}})
    estimate = ContextManager().estimate_message_tokens
    projected, receipts = project_pinned_results(messages, state, 100, estimate)
    assert [receipt["tool_call_id"] for receipt in receipts] == ["old"]
    assert projected[-1] == messages[-1] and projected[2] == messages[2]
    assert sum(map(estimate, projected)) < sum(map(estimate, messages))
    assert body in state.messages[-3].content
    reference = json.loads(projected[-3].content)
    selector = reference["original_selector"]
    restored = store.read_file(ws.workspace_id, selector["file_id"], scope, revision=selector["revision"])
    assert restored.text == body and restored.content_hash == receipts[0]["content_hash"]
    state.task_state = {"plan": "Read the source", "todos": [{"id": "read", "status": "pending"}]}
    snapshot = execution_snapshot(state, messages[0].content, receipts)
    assert snapshot["original_objective"] == "in_current_message"
    assert snapshot["offloaded_references"] == receipts
    assert snapshot["plan_and_todos"] == state.task_state
    assert snapshot["tool_evidence"] == []  # restorable references alone prove no new completion
    state.workspace_bound = False
    assert project_pinned_results(messages, state, 100, estimate) == (messages, [])
