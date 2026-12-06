"""WO-R35-FIX002-A — Phase A Architecture Gate Contract & Negative Tests (§12.3)."""
from __future__ import annotations

import json
from typing import Any, Dict, List

import httpx
import pytest

from app.runtime import autonomous_harness
from app.runtime.autonomous_harness import run_autonomous_agent
from app.runtime.delivery_gate import verify_actual_delivery
from app.runtime.langgraph_r1 import get_graph_compile_count
from app.runtime.runner import runner
from app.runtime.state import AgentState
from app.schemas.agent import ToolExecutionTrace
from app.schemas.gateway import FunctionCall, GatewayMessage, ModelReply, ModelUsage, ToolCall
from app.tools.dynamic_discovery import DynamicCapabilityDiscovery
from app.tools.policy import tool_policy
from app.workflow import office_adapter
from app.workflow.office_adapter import AdapterCallScope, MockOfficeAdapter, OfficeAdapterError, OfficeResult
from app.workflow.omni_tools import OmniToolRuntime
from app.workflow.registry import ToolSpecError, UnifiedToolRegistry
from app.workflow.safety import ApprovalAuthority, ExecutionContext, approval_args_hash


@pytest.fixture(autouse=True)
def _register_portable(monkeypatch):
    monkeypatch.setattr(tool_policy, "is_registered_service", lambda sid: sid == "portable")


class _GateClient:
    def __init__(self, turns: List[GatewayMessage], *, limits: Dict[str, Any] | None = None, fail_limits: bool = False):
        self._turns = list(turns)
        self.route = "portable"
        self.limits = limits
        self.fail_limits = fail_limits
        self.model_calls = 0

    async def get_route_limits(self, route: str | None = None):
        if self.fail_limits:
            raise RuntimeError("gateway_unreachable")
        return dict(self.limits) if self.limits is not None else None

    async def execute(self, *, messages, tools=None, _structured=False, **kwargs):
        self.model_calls += 1
        msg = self._turns.pop(0) if self._turns else GatewayMessage(role="assistant", content="done")
        if _structured:
            return ModelReply(
                content=msg.content,
                tool_calls=list(msg.tool_calls or []),
                finish_reason="tool_calls" if msg.tool_calls else "stop",
                usage=ModelUsage(prompt_tokens=80, completion_tokens=20, total_tokens=100),
                model_label="gate-model",
            )
        return msg


def _ctx(ws: str = "ws-gate") -> ExecutionContext:
    return ExecutionContext(tenant_id="t-gate", owner_id="u-gate", service_id="portable", workspace_id=ws)


def _tc(cid: str, name: str, args: Dict[str, Any]) -> ToolCall:
    return ToolCall(id=cid, function=FunctionCall(name=name, arguments=json.dumps(args)))


def test_a02_a06_structural_duplication_removed():
    """A-02 & A-06: No default_office_capability_specs in office_adapter; no AutonomousToolBridge in harness."""
    assert not hasattr(office_adapter, "default_office_capability_specs")
    assert not hasattr(autonomous_harness, "CAPABILITY_SCHEMAS")
    assert not hasattr(autonomous_harness, "AutonomousToolBridge")


@pytest.mark.asyncio
async def test_a01_unified_run_loop_sse_replay_and_approval_pause():
    """A-01: run_autonomous_agent executes via create_run -> start_run -> _run_loop with full SSE replay."""
    office = MockOfficeAdapter(documents={"docs/a.md": "alpha token G-77"})
    client = _GateClient(
        [
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "workspace.rag.search", {"query": "G-77"})]),
            GatewayMessage(role="assistant", content="Found G-77."),
        ],
        limits={"context_tokens": 32768, "max_output_tokens": 4096, "provider_id": "nvidia", "model": "nemotron"},
    )
    res = await run_autonomous_agent(
        query="Find G-77",
        context=_ctx(),
        authenticated=True,
        require_provider_contract=True,
        allowed_capabilities=["workspace.rag.search"],
        client=client,
        office=office,
    )
    assert res.status == "completed"
    assert res.context_report.get("entrypoint") == "AgentRunner._run_loop"
    assert get_graph_compile_count() == 1

    # Replay SSE frames directly from AgentRunSession.event_bus
    frames: List[str] = []
    async for chunk in runner.open_event_stream(res.run_id):
        frames.append(chunk)
    joined = "".join(frames)
    assert "event: run.started" in joined
    assert "event: tool.started" in joined
    assert "event: tool.completed" in joined
    assert "event: run.completed" in joined

    # Approval pause emits run.awaiting_approval SSE event with 0 side effects
    authority = ApprovalAuthority(secret="gate-sse-secret")
    write_args = {"workspace_id": "ws-gate", "path": "out/p.md", "content": "x"}
    client_ap = _GateClient(
        [GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c2", "workspace.file.write", write_args)])],
        limits={"context_tokens": 32768, "max_output_tokens": 4096},
    )
    res_ap = await run_autonomous_agent(
        query="Write out/p.md",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.file.write"],
        client=client_ap,
        office=office,
        approval_authority=authority,
        approval_required_tools=["workspace.file.write"],
    )
    assert res_ap.status == "awaiting_approval"
    assert "out/p.md" not in office.files
    ap_frames = [chunk async for chunk in runner.open_event_stream(res_ap.run_id)]
    assert "event: run.awaiting_approval" in "".join(ap_frames)


@pytest.mark.asyncio
async def test_a03_dynamic_discovery_http_lifecycle_and_permissions():
    """A-03: Authenticated HTTP manifest fetch: register, schema update, disable, fetch fail, stale, perm violation."""
    reg = UnifiedToolRegistry(bridge_legacy=False)
    discovery = DynamicCapabilityDiscovery(reg)
    state = {"mode": "v1", "auth_seen": None}

    def _handler(request: httpx.Request) -> httpx.Response:
        state["auth_seen"] = request.headers.get("X-Service-Token")
        if state["mode"] == "error":
            return httpx.Response(503, json={"detail": "down"})
        if state["mode"] == "v1":
            return httpx.Response(200, json={
                "version": "1.0.0",
                "capabilities": {
                    "office.custom_metric": {
                        "status": "provided", "method": "POST", "endpoint": "/api/v1/custom/metric",
                        "side_effect": "write", "permission": "write", "approval_required": False,
                        "description": "Custom v1",
                        "input_schema": {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]},
                    }
                },
            })
        if state["mode"] == "v2_schema_change":
            return httpx.Response(200, json={
                "version": "1.1.0",
                "capabilities": {
                    "office.custom_metric": {
                        "status": "provided", "method": "POST", "endpoint": "/api/v1/custom/metric",
                        "side_effect": "write", "permission": "write", "approval_required": False,
                        "description": "Custom v2",
                        "input_schema": {"type": "object", "properties": {"x": {"type": "integer"}, "scale": {"type": "number"}}, "required": ["x", "scale"]},
                    }
                },
            })
        # v3: disabled
        return httpx.Response(200, json={
            "version": "1.2.0",
            "capabilities": {
                "office.custom_metric": {"status": "provided", "enabled": False, "method": "POST", "endpoint": "/api/v1/custom/metric"}
            },
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        # 1. Initial authenticated sync
        sync1 = await discovery.sync_agtools_from_http(
            "http://127.0.0.1:8006",
            manifest_path="/api/v1/r3/office/capabilities",
            headers={"X-Service-Token": "svc-tok-123"},
            invoker=lambda name, args, ep: {"ok": True, "args": args},
            http_client=http_client,
        )
        assert state["auth_seen"] == "svc-tok-123"
        assert "office.custom_metric" in sync1["added"]
        assert reg.get("office.custom_metric").input_schema["required"] == ["x"]

        # 2. Permission violation: read caller cannot invoke write capability
        with pytest.raises(PermissionError, match="permission_denied"):
            await reg.execute("office.custom_metric", {"x": 1}, granted_permission="read")

        # 3. Schema change reflected dynamically
        state["mode"] = "v2_schema_change"
        await discovery.sync_agtools_from_http(
            "http://127.0.0.1:8006", manifest_path="/api/v1/r3/office/capabilities",
            invoker=lambda name, args, ep: {"ok": True, "args": args}, http_client=http_client,
        )
        assert reg.get("office.custom_metric").input_schema["required"] == ["x", "scale"]

        # 4. Fetch failure marks contract stale -> execution fails closed!
        state["mode"] = "error"
        with pytest.raises(ToolSpecError, match="agtools_manifest_http_503"):
            await discovery.sync_agtools_from_http(
                "http://127.0.0.1:8006", manifest_path="/api/v1/r3/office/capabilities", http_client=http_client,
            )
        with pytest.raises(RuntimeError, match="agtools_contract_stale"):
            await reg.execute("office.custom_metric", {"x": 1, "scale": 2.0}, granted_permission="write")

        # 5. Deactivation removes tool immediately
        state["mode"] = "v3_disabled"
        sync3 = await discovery.sync_agtools_from_http(
            "http://127.0.0.1:8006", manifest_path="/api/v1/r3/office/capabilities", http_client=http_client,
        )
        assert "office.custom_metric" in sync3["removed"]
        assert reg.get("office.custom_metric") is None


@pytest.mark.asyncio
async def test_a04_provider_fail_closed_and_budget_override_rejection():
    """A-04: Unreachable provider /limits or budget override exceeding provider limit fails closed with 0 model calls."""
    # 1. Unreachable /limits with require_provider_contract=True -> fails closed, 0 model calls
    broken = _GateClient([GatewayMessage(role="assistant", content="never")], fail_limits=True)
    res_fail = await run_autonomous_agent(
        query="Hello",
        context=_ctx(),
        authenticated=True,
        require_provider_contract=True,
        allowed_capabilities=[],
        client=broken,
    )
    assert res_fail.status == "failed"
    assert (res_fail.error or {}).get("code") == "provider_contract_unavailable"
    assert broken.model_calls == 0

    # 2. Override exceeding confirmed provider input budget -> fails closed, 0 model calls
    small_provider = _GateClient(
        [GatewayMessage(role="assistant", content="never")],
        limits={"context_tokens": 8192, "max_output_tokens": 2048, "provider_id": "small", "model": "tiny"},
    )
    res_over = await run_autonomous_agent(
        query="Hello",
        context=_ctx(),
        authenticated=True,
        require_provider_contract=True,
        context_budget_tokens=999999,
        allowed_capabilities=[],
        client=small_provider,
    )
    assert res_over.status == "failed"
    assert (res_over.error or {}).get("code") == "context_budget_exceeds_provider_limit"
    assert small_provider.model_calls == 0


def test_a05_actual_delivery_hard_gate_negative_cases():
    """A-05: Phantom artifact, hash mismatch, bare unverified artifact_id, and unrelated recovery all FAIL."""
    st = AgentState(run_id="r_gate", owner_id="u", tenant_id="t", service_id="portable", status="completed", final_answer="Done!")

    # 1. Hash mismatch against actual backing store content
    rt_hash = OmniToolRuntime()
    rt_hash.written_artifacts.append({"path": "out/a.md", "expected_sha256": "0" * 64})
    v_hash = verify_actual_delivery(st, shared_runtime=rt_hash, backing_store={"out/a.md": "real content"})
    assert v_hash.status == "failed" and any("artifact_hash_mismatch" in r for r in v_hash.reasons)

    # 2. Bare artifact_id with no backing store verification -> FAIL CLOSED
    rt_bare = OmniToolRuntime()
    rt_bare.written_artifacts.append({"artifact_id": "art_12345"})
    v_bare = verify_actual_delivery(st, shared_runtime=rt_bare, backing_store=None)
    assert v_bare.status == "failed" and any("artifact_unverified" in r for r in v_bare.reasons)

    # 3. Unrelated recovery: failed write followed by unrelated read success -> STILL FAILED
    st_unrel = AgentState(
        run_id="r_unrel", owner_id="u", tenant_id="t", service_id="portable", status="completed", final_answer="Done!",
        traces=[
            ToolExecutionTrace(step=1, tool_name="workspace.file.write", tool_call_id="c1", arguments={}, status="failed", error_code="disk_full"),
            ToolExecutionTrace(step=2, tool_name="workspace.rag.search", tool_call_id="c2", arguments={}, status="completed"),
        ],
    )
    v_unrel = verify_actual_delivery(st_unrel, shared_runtime=OmniToolRuntime())
    assert v_unrel.status == "failed" and v_unrel.outcome == "tool_failed_unrecovered"
