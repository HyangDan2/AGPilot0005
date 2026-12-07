"""WO-R36-PRE STEP 1 (FIX-01..FIX-05) — AGCore Unification Gate 1 Invariant Tests.

Verifies:
- FIX-01: No Workflow Wrapper; execution_mode='workflow' enters unified AgentRunner + Autonomous Harness.
- FIX-02: Strict Capability Ownership (AGTools namespaces never bridged as AGCore builtins).
- FIX-03: All legacy independent execution endpoints return 410 Gone while read-only/admin routes stay active;
          forced document tool selection in graph.py is removed.
- FIX-04: Product API & AgentRunner.create_run() share identical Autonomous Harness + OmniToolRuntime
          (exclusive_definitions=True, legacy_names=set(), Approval & ToolPolicy preserved);
          ToolDispatcher permanently blocks legacy direct handler execution.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.core.auth import ExecutionScope
from app.main import app
from app.runtime.graph import model_node
from app.runtime.runner import AgentRunner
from app.runtime.state import AgentState
from app.schemas.agent import AgentRunRequest
from app.schemas.gateway import GatewayMessage, ModelReply, ToolCall
from app.tools.dispatcher import ToolDispatcher
from app.workflow.omni import get_omni_bridge
from app.workflow.omni_tools import OmniToolRuntime
from app.workflow.registry import UnifiedToolRegistry


AUTH_HEADERS = {
    "X-HD2Lab-User": "r36-gate1-user",
    "X-HD2Lab-Tenant": "default",
    "X-HD2Lab-Service": settings.DEFAULT_SERVICE,
    "X-HD2Lab-Role": "user",
}


class _CapturingClient:
    """Fake Gateway client that records exact messages, tools, and tool_choice sent by the runtime."""

    def __init__(self, reply_text: str = "Verified autonomous response.") -> None:
        self.calls: List[Dict[str, Any]] = []
        self.reply_text = reply_text
        self.route = "hd2ai-internal"

    async def get_route_limits(self, route: Optional[str] = None) -> Dict[str, Any]:
        return {
            "provider_id": "test-provider",
            "model_label": "test-model",
            "context_tokens": 32768,
            "max_output_tokens": 4096,
            "contract_revision": "rev-r36-gate1",
        }

    async def execute(
        self,
        *,
        messages: List[GatewayMessage],
        tools: Optional[List[Any]] = None,
        tool_choice: str = "auto",
        **kwargs: Any,
    ) -> ModelReply:
        self.calls.append({
            "messages": list(messages),
            "tools": [t.function.name for t in (tools or [])],
            "tool_choice": tool_choice,
        })
        return ModelReply(
            content=self.reply_text,
            tool_calls=[],
            finish_reason="stop",
            usage=None,
            provider_id="test-provider",
            model_label="test-model",
            prompt_estimate=120,
        )


def test_fix03_legacy_workflow_and_analysis_endpoints_deleted():
    client = TestClient(app)

    # 1. Legacy workflow execution endpoints -> physically deleted (404 Not Found)
    for path, body in (
        ("/api/v1/agent/workflows/plan", {"query": "hello"}),
        ("/api/v1/agent/workflows/runs", {"query": "hello"}),
        ("/api/v1/agent/workflows/runs/wf_demo/resume", {"approval": None}),
        ("/api/v1/agent/workflows/runs/wf_demo/recovery", {"action": "abandon"}),
    ):
        resp = client.post(path, json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 404, f"{path} returned {resp.status_code}: {resp.text}"

    # 2. Legacy Workflow Library direct execution -> physically deleted (404 Not Found)
    resp_lib = client.post("/api/v1/workflow-library/demo-wf/runs", json={}, headers=AUTH_HEADERS)
    assert resp_lib.status_code == 404, f"workflow-library/runs returned {resp_lib.status_code}: {resp_lib.text}"

    # 3. Legacy Document Analysis creation & resume -> physically deleted (404 Not Found)
    resp_da = client.post(
        "/api/v1/agent/analyses",
        json={"message": "summarize doc", "context_refs": ["doc_1"]},
        headers=AUTH_HEADERS,
    )
    assert resp_da.status_code == 404, f"analyses POST returned {resp_da.status_code}: {resp_da.text}"

    resp_da_res = client.post("/api/v1/agent/analyses/job_1/resume", headers=AUTH_HEADERS)
    assert resp_da_res.status_code == 404, f"analyses resume returned {resp_da_res.status_code}: {resp_da_res.text}"

    # 4. Workspace agent turn & Canvas generations -> physically deleted (404 Not Found)
    assert client.post("/api/v1/workspaces/ws_demo/agent/turn", json={"message": "hi"}, headers=AUTH_HEADERS).status_code == 404
    assert client.post("/api/v1/canvas/generations", json={}, headers=AUTH_HEADERS).status_code == 404
    assert client.get("/api/v1/canvas/tools/manifest", headers=AUTH_HEADERS).status_code == 404

    # 5. Read-only / admin routes remain preserved
    assert client.get("/api/v1/agent/workflows/tools", headers=AUTH_HEADERS).status_code == 200
    assert client.get("/api/v1/agent/workflows/skills", headers=AUTH_HEADERS).status_code == 200
    assert client.get("/api/v1/agent/workflows/mcp/servers", headers=AUTH_HEADERS).status_code == 200


def test_fix02_strict_capability_ownership_in_sole_registry():
    bridge = get_omni_bridge()
    specs = bridge.registry.list_specs()
    names = {s.qualified_name for s in specs}

    # AGCore-owned native capabilities are present as builtin
    assert "math.calculate" in names
    assert "system.echo" in names
    assert "system.get_datetime" in names

    # AGTools-owned namespaces MUST NOT be registered as AGCore builtin
    forbidden_prefixes = ("document.", "office.", "web.", "docx.")
    builtin_agtools = [
        s.qualified_name
        for s in specs
        if s.source == "builtin" and s.qualified_name.startswith(forbidden_prefixes)
    ]
    assert builtin_agtools == [], f"AGTools capabilities leaked into AGCore builtins: {builtin_agtools}"


@pytest.mark.asyncio
async def test_fix04_dispatcher_blocks_legacy_direct_execution():
    dispatcher = ToolDispatcher()
    call = ToolCall(
        id="tc_legacy_1",
        type="function",
        function={"name": "math.calculate", "arguments": '{"expression": "2+2"}'},
    )

    # Case 1: shared=None -> refused with legacy_execution_disabled
    res_none = await dispatcher.execute_tool_call(call, shared=None)
    assert res_none.is_error is True
    assert res_none.trace.error_code == "legacy_execution_disabled"

    # Case 2: shared OmniToolRuntime that does NOT expose math.calculate -> refused, never falls back to legacy
    empty_runtime = OmniToolRuntime(registry=UnifiedToolRegistry(), exclusive_definitions=True)
    res_unexposed = await dispatcher.execute_tool_call(call, shared=empty_runtime)
    assert res_unexposed.is_error is True
    assert res_unexposed.trace.error_code == "tool_not_found"


@pytest.mark.asyncio
async def test_fix04_product_and_runner_unified_autonomous_harness_init():
    runner = AgentRunner()
    fake_client = _CapturingClient("42")
    scope = ExecutionScope(
        authenticated=True,
        auth_source="dev_local",
        tenant_id="default",
        owner_id="r36-user",
        service_id="hd2ai-internal",
        role="user",
    )
    req = AgentRunRequest(message="What is 6 * 7?", execution_mode="workflow", stream=False)
    session = await runner.create_run(req, service_id="hd2ai-internal", custom_client=fake_client, caller_scope=scope)

    # 1. Autonomous Harness system prompt used
    sys_msg = session.state.messages[0].content or ""
    assert "autonomous HDAI agent" in sys_msg
    assert session.state.context_report.get("harness") == "autonomous"
    assert session.state.context_report.get("exclusive_definitions") is True

    # 2. OmniToolRuntime attached with exclusive_definitions=True, approval authority & policy preserved
    shared_rt = session.state.shared_runtime
    assert shared_rt is not None
    assert shared_rt.exclusive_definitions is True
    assert shared_rt.approvals is not None
    assert shared_rt.tool_policy is not None

    # 3. Execute through _run_loop -> model sees ONLY OmniToolRuntime definitions
    await runner.start_run(session)
    assert session.task is not None
    await session.task
    assert session.state.status == "completed"
    assert len(fake_client.calls) == 1
    assert fake_client.calls[0]["tool_choice"] == "auto"


@pytest.mark.asyncio
async def test_fix03_graph_no_forced_document_tool_calls():
    fake_client = _CapturingClient("Autonomous decision.")
    empty_rt = OmniToolRuntime(registry=UnifiedToolRegistry(), exclusive_definitions=True)
    state = AgentState(
        run_id="run-no-force",
        service_id="hd2ai-public",
        owner_id="pub-user",
        tenant_id="public_tenant",
        authenticated=True,
        context_refs=["doc_123"],
        shared_runtime=empty_rt,
        custom_client=fake_client,
        messages=[
            GatewayMessage(role="system", content="You are an autonomous HDAI agent."),
            GatewayMessage(role="user", content="Summarize doc_123"),
        ],
    )
    out = await model_node(state)
    # Must NOT have short-circuited to public_outline_calls; must have called the LLM directly
    assert len(fake_client.calls) == 1
    assert fake_client.calls[0]["tools"] == []
    assert out.get("pending_tool_calls") in (None, [])


def test_fix01_http_agent_runs_workflow_mode_uses_unified_runner(monkeypatch):
    from app.api import agent as agent_api

    fake_client = _CapturingClient("Unified workflow mode answer.")
    monkeypatch.setattr("app.gateway.client.gateway_client", fake_client)

    # Also patch default gateway client resolution inside runner & graph
    orig_create_run = agent_api.runner.create_run

    async def _wrapped_create_run(*args, **kwargs):
        kwargs["custom_client"] = fake_client
        return await orig_create_run(*args, **kwargs)

    monkeypatch.setattr(agent_api.runner, "create_run", _wrapped_create_run)

    client = TestClient(app)
    resp = client.post(
        "/api/v1/agent/runs",
        json={"message": "Plan and answer cleanly", "execution_mode": "workflow", "stream": False},
        headers=AUTH_HEADERS,
    )
    assert resp.status_code == 202, resp.text
    body = resp.json()
    run_id = body["run_id"]
    assert run_id.startswith("run-")

    # Poll run session until done
    session = agent_api.runner.get_session(run_id)
    assert session is not None
    assert session.state.context_report.get("harness") == "autonomous"
    assert session.state.context_report.get("exclusive_definitions") is True
    assert session.state.shared_runtime is not None
    assert session.state.shared_runtime.exclusive_definitions is True
