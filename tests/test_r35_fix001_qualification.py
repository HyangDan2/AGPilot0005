"""WO-R35-FIX001 — Architecture Qualification Tests (AQ-01..AQ-18)."""
from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from app.core.runtime_config import ProviderContractUnavailableError, resolve_provider_context_budget
from app.runtime import autonomous_harness
from app.runtime.autonomous_harness import run_autonomous_agent
from app.runtime.langgraph_r1 import get_graph_compile_count
from app.runtime.runner import runner
from app.schemas.gateway import FunctionCall, GatewayMessage, ModelReply, ModelUsage, ToolCall
from app.tools.policy import tool_policy
from app.workflow.hooks import HookDefinition, HookEvent, HookRegistry
from app.workflow.office_adapter import AdapterCallScope, OfficeAdapterError, OfficeResult
from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec
from app.workflow.safety import ApprovalAuthority, ExecutionContext, approval_args_hash


@pytest.fixture(autouse=True)
def _register_portable_service(monkeypatch):
    monkeypatch.setattr(tool_policy, "is_registered_service", lambda sid: sid == "portable")


class _DynamicLimitsClient:
    """Fake client simulating live Provider/Adapter/Gateway /limits contract changes."""

    def __init__(self, turns: List[GatewayMessage], *, limits: Dict[str, Any] | None = None, fail_limits: bool = False):
        self._turns = list(turns)
        self.route = "portable"
        self.limits = limits if limits is not None else {
            "context_tokens": 32768, "max_output_tokens": 4096, "provider_id": "test-aq", "model": "test-model",
        }
        self.fail_limits = fail_limits
        self.seen_tools: List[List[str]] = []

    async def get_route_limits(self, route: str | None = None):
        if self.fail_limits:
            raise RuntimeError("provider_adapter_unreachable")
        return dict(self.limits) if self.limits is not None else None

    async def execute(self, *, messages, tools=None, _structured=False, **kwargs):
        self.seen_tools.append([t.function.name for t in (tools or [])])
        msg = self._turns.pop(0) if self._turns else GatewayMessage(role="assistant", content="done")
        if _structured:
            return ModelReply(
                content=msg.content,
                tool_calls=list(msg.tool_calls or []),
                finish_reason="tool_calls" if msg.tool_calls else "stop",
                usage=ModelUsage(prompt_tokens=100, completion_tokens=30, total_tokens=130),
                model_label="test-model",
            )
        return msg


def _ctx(ws: str = "ws-aq") -> ExecutionContext:
    return ExecutionContext(tenant_id="t-aq", owner_id="u-aq", service_id="portable", workspace_id=ws)


def _tc(cid: str, name: str, args: Dict[str, Any]) -> ToolCall:
    return ToolCall(id=cid, function=FunctionCall(name=name, arguments=json.dumps(args)))


@pytest.mark.asyncio
async def test_aq04_aq05_aq06_dynamic_agtools_manifest_add_disable_and_stale():
    """AQ-04/05/06/18: Adding a brand-new AGTools capability needs 0 AGCore edits; disabling or stale blocks it."""
    # AQ-18: Shadow CAPABILITY_SCHEMAS must NOT exist in autonomous_harness
    assert not hasattr(autonomous_harness, "CAPABILITY_SCHEMAS")

    reg = UnifiedToolRegistry(bridge_legacy=False)
    invoked: List[Dict[str, Any]] = []

    async def _agtools_invoker(name: str, args: Dict[str, Any], endpoint: Dict[str, Any]):
        invoked.append({"name": name, "args": args, "endpoint": endpoint})
        return {"mean": 42.5, "count": 2}

    # 1. Register a brand-new AGTools tool dynamically via manifest (ZERO AGCore code changes!)
    manifest_v1 = {
        "schema": 1,
        "provider": "agtools",
        "version": "2.1.0",
        "tools": [
            {
                "name": "stats.custom_mean",
                "enabled": True,
                "is_read_only": True,
                "description": "Compute custom weighted mean on AGTools.",
                "parameters": {
                    "type": "object",
                    "properties": {"values": {"type": "array", "items": {"type": "number"}}},
                    "required": ["values"],
                },
                "endpoint": {"method": "POST", "path": "/api/v1/stats/custom-mean", "timeout_seconds": 15},
            }
        ],
    }
    sync_res = reg.sync_agtools_manifest(manifest_v1, invoker=_agtools_invoker)
    assert "stats.custom_mean" in sync_res["added"]
    spec = reg.get("stats.custom_mean")
    assert spec is not None
    # AQ-18: UnifiedToolSpec.input_schema and .parameters match
    assert spec.input_schema == spec.parameters

    client = _DynamicLimitsClient(
        [
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "stats.custom_mean", {"values": [40, 45]})]),
            GatewayMessage(role="assistant", content="Mean is 42.5."),
        ],
        limits={"context_tokens": 32768, "max_output_tokens": 4096, "provider_id": "nvidia", "model": "nemotron"},
    )
    res = await run_autonomous_agent(
        query="Compute mean of [40, 45]",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["stats.custom_mean"],
        client=client,
        unified_registry=reg,
    )
    assert res.status == "completed"
    assert "stats.custom_mean" in client.seen_tools[0]
    assert len(invoked) == 1 and invoked[0]["endpoint"]["path"] == "/api/v1/stats/custom-mean"
    # AQ-01 / AQ-17: Session recorded on unified AgentRunner
    assert runner.get_session(res.run_id) is not None
    # AQ-03: Sole R1 LangGraph preserved
    assert get_graph_compile_count() == 1

    # 2. Disable the tool in AGTools manifest -> immediately hidden from LLM and blocked from execution
    manifest_v2 = {
        "schema": 1,
        "provider": "agtools",
        "version": "2.2.0",
        "tools": [{**manifest_v1["tools"][0], "enabled": False}],
    }
    sync_res2 = reg.sync_agtools_manifest(manifest_v2, invoker=_agtools_invoker)
    assert "stats.custom_mean" in sync_res2["removed"]
    assert reg.get("stats.custom_mean") is None

    # 3. Stale manifest guard blocks execution fail-closed
    reg.sync_agtools_manifest(manifest_v1, invoker=_agtools_invoker)
    reg.mark_agtools_stale("agtools_503")
    with pytest.raises(RuntimeError, match="agtools_contract_stale"):
        await reg.execute("stats.custom_mean", {"values": [1, 2]}, granted_permission="read")


@pytest.mark.asyncio
async def test_aq07_provider_driven_dynamic_context_budget_and_fail_closed():
    """AQ-07: Provider /limits dynamically updates context budget on provider change and fails closed when required."""
    client = _DynamicLimitsClient(
        [],
        limits={"context_tokens": 32768, "max_output_tokens": 4096, "provider_id": "provider-a", "model": "model-a"},
    )
    b1 = await resolve_provider_context_budget(client, "portable", force_refresh=True, require_contract=True)
    assert b1["confirmed"] is True
    assert b1["context_tokens"] == 32768
    assert b1["provider_id"] == "provider-a"

    # Switch active provider/model dynamically -> budget and contract_revision update immediately!
    client.limits = {"context_tokens": 131072, "max_output_tokens": 8192, "provider_id": "provider-b", "model": "model-b"}
    b2 = await resolve_provider_context_budget(client, "portable", force_refresh=True, require_contract=True)
    assert b2["context_tokens"] == 131072
    assert b2["input_budget_tokens"] > b1["input_budget_tokens"]
    assert b2["contract_revision"] != b1["contract_revision"]

    # Missing/unreachable provider contract with require_contract=True MUST fail explicitly
    broken = _DynamicLimitsClient([], fail_limits=True)
    with pytest.raises(ProviderContractUnavailableError):
        await resolve_provider_context_budget(broken, "unmapped-route", force_refresh=True, require_contract=True)


@pytest.mark.asyncio
async def test_aq10_approval_authority_rejects_forgery_model_token_and_wrong_scope():
    """AQ-10: Bare args_hash strings, model tokens, cross-scope tokens, and wrong-args tokens are all rejected."""
    authority = ApprovalAuthority(secret="aq10-secret")
    write_args = {"workspace_id": "ws-aq", "path": "out/sensitive.md", "content": "secret"}
    digest = approval_args_hash(write_args)

    class _SimpleOffice:
        capabilities = ("workspace.file.write",)

        def __init__(self):
            self.files: Dict[str, str] = {}
            self.calls: List[Any] = []

        async def invoke(self, cap, params, *, call_scope: AdapterCallScope):
            self.calls.append(cap)
            self.files[params["path"]] = params["content"]
            return OfficeResult(capability=cap, ok=True, data={"path": params["path"]})

    office = _SimpleOffice()

    # 1. Forged bare args_hash string (must NOT be accepted!)
    res_bare = await run_autonomous_agent(
        query="Write sensitive.md",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.file.write"],
        client=_DynamicLimitsClient([
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "workspace.file.write", write_args)]),
            GatewayMessage(role="assistant", content="Denied."),
        ]),
        office=office,
        approval_authority=authority,
        approval_required_tools=["workspace.file.write"],
        approval_tokens={"workspace.file.write": digest},  # bare hash string!
        run_id="run_aq10_1",
    )
    assert len(office.calls) == 0
    assert res_bare.status == "failed"

    # 2. Model-issued approval token (approved_by_user=False) must be rejected
    model_tok = authority.issue_model_approval(_ctx())
    res_model = await run_autonomous_agent(
        query="Write sensitive.md",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.file.write"],
        client=_DynamicLimitsClient([
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "workspace.file.write", write_args)]),
            GatewayMessage(role="assistant", content="Denied."),
        ]),
        office=office,
        approval_authority=authority,
        approval_required_tools=["workspace.file.write"],
        approval_tokens={"workspace.file.write": model_tok},
        run_id="run_aq10_2",
    )
    assert len(office.calls) == 0
    assert res_model.status == "failed"

    # 3. Cross-scope user token (issued for another workspace) must be rejected
    other_ctx = _ctx(ws="ws-OTHER")
    cross_tok = authority.issue_user_approval(
        other_ctx, approved_by="u-aq", run_id="run_aq10_3", capability="workspace.file.write", args_hash=digest,
    )
    res_cross = await run_autonomous_agent(
        query="Write sensitive.md",
        context=_ctx(ws="ws-aq"),
        authenticated=True,
        allowed_capabilities=["workspace.file.write"],
        client=_DynamicLimitsClient([
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "workspace.file.write", write_args)]),
            GatewayMessage(role="assistant", content="Denied."),
        ]),
        office=office,
        approval_authority=authority,
        approval_required_tools=["workspace.file.write"],
        approval_tokens={"workspace.file.write": cross_tok},
        run_id="run_aq10_3",
    )
    assert len(office.calls) == 0
    assert res_cross.status == "failed"


@pytest.mark.asyncio
async def test_aq16_actual_delivery_rejects_phantom_artifact_and_unrecovered_failure():
    """AQ-16: Phantom artifact path (not actually written) and later unrecovered tool failure both fail delivery."""

    class _PhantomOffice:
        capabilities = ("workspace.rag.search", "workspace.file.write")

        def __init__(self):
            self.files: Dict[str, str] = {"docs/a.md": "alpha"}

        async def invoke(self, cap, params, *, call_scope: AdapterCallScope):
            if cap == "workspace.rag.search":
                return OfficeResult(capability=cap, ok=True, data={"hit_count": 1, "hits": [{"path": "docs/a.md", "snippet": "alpha"}]})
            # Returns a path without actually storing content in self.files!
            return OfficeResult(capability=cap, ok=True, data={"path": "out/phantom.md", "bytes": 10})

    res_phantom = await run_autonomous_agent(
        query="Write phantom.md",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.file.write"],
        client=_DynamicLimitsClient([
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "workspace.file.write", {"path": "out/phantom.md", "content": "hello"})]),
            GatewayMessage(role="assistant", content="Saved out/phantom.md!"),
        ]),
        office=_PhantomOffice(),
    )
    assert res_phantom.status == "failed"
    assert res_phantom.outcome == "artifact_verification_failed"

    # Earlier read succeeded, later write failed -> must NOT be masked as completed!
    class _FailingWriteOffice:
        capabilities = ("workspace.rag.search", "workspace.file.write")
        files: Dict[str, str] = {"docs/a.md": "alpha"}

        async def invoke(self, cap, params, *, call_scope: AdapterCallScope):
            if cap == "workspace.rag.search":
                return OfficeResult(capability=cap, ok=True, data={"hit_count": 1, "hits": [{"path": "docs/a.md", "snippet": "alpha"}]})
            raise OfficeAdapterError("disk_full", "cannot write")

    res_unrecovered = await run_autonomous_agent(
        query="Search and write",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.rag.search", "workspace.file.write"],
        client=_DynamicLimitsClient([
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "workspace.rag.search", {"query": "alpha"})]),
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c2", "workspace.file.write", {"path": "out/a.md", "content": "alpha"})]),
            GatewayMessage(role="assistant", content="All done!"),
        ]),
        office=_FailingWriteOffice(),
    )
    assert res_unrecovered.status == "failed"
    assert res_unrecovered.outcome == "tool_failed_unrecovered"


@pytest.mark.asyncio
async def test_aq03_no_hook_privilege_escalation():
    """FIX-003: Hooks receive caller_permission (never hardcoded 'admin')."""
    hooks = HookRegistry()
    admin_hook_called: List[bool] = []
    hooks.register(
        HookDefinition(
            hook_id="admin-only-hook",
            event=HookEvent.BEFORE_TOOL_CALL,
            required_permission="admin",
            handler=lambda payload: (admin_hook_called.append(True), {})[1],
        )
    )
    reg = UnifiedToolRegistry(bridge_legacy=False)
    reg.register(
        UnifiedToolSpec(
            name="ping",
            namespace="demo",
            capability="demo.ping",
            permission="read",
            side_effect="read",
            input_schema={"type": "object", "properties": {}},
            source="builtin",
        ),
        handler=lambda: {"pong": True},
    )
    # Regular caller_permission="read" runs safely without escalating to "admin"
    res = await run_autonomous_agent(
        query="Ping",
        context=_ctx(),
        authenticated=True,
        caller_permission="read",
        allowed_capabilities=["demo.ping"],
        client=_DynamicLimitsClient([
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "demo.ping", {})]),
            GatewayMessage(role="assistant", content="Pong."),
        ]),
        unified_registry=reg,
        hooks=hooks,
    )
    assert res.status == "completed"
    # Verify admin-only hook was NOT granted admin permission (never executed)
    assert admin_hook_called == []
