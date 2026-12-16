"""WO-R36-PRE — STEP 1 Closure Review: 4 Mandatory Negative Test Suites & Native Contract Preservation.

Covers:
1. Approval Integrity (unapproved blocked, invalid/tampered token blocked with 0 side effects,
   side_effects_require_approval=False parity for builtin/destructive/MCP-external, Omni->Native bridge)
2. Result Integrity (structured error dicts fail ExecutionLedger + ToolExecutionTrace, 0 written_artifacts,
   no false completion)
3. Harness Initialization Integrity (bridge/runtime failure -> HTTP 503 / HarnessInitializationError,
   _run_loop fail-closed with 0 LLM calls, real runtime/prompt/catalogue verification)
4. Scope Binding & Native Capability Contract Integrity (allowed_services, requires_workspace_context,
   context_inputs, LLM scope override blocked with scope_mismatch, evidence contract preserved)
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.core.auth import ConversationWorkspace, ExecutionScope, current_run_approvals, current_run_workspace_binding
from app.main import app
from app.runtime.runner import AgentRunner, HarnessInitializationError
from app.runtime.state import AgentState
from app.schemas.agent import AgentRunRequest
from app.schemas.gateway import GatewayMessage, ModelReply, ToolCall
from app.tools.dispatcher import ToolDispatcher
from app.workflow.ledger import ExecutionLedger
from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
from app.workflow.registry import EvidenceContract, UnifiedToolRegistry, UnifiedToolSpec
from app.workflow.safety import ApprovalAuthority, ExecutionContext, approval_args_hash


AUTH_HEADERS = {
    "X-HD2Lab-User": "r36-closure-user",
    "X-HD2Lab-Tenant": "default",
    "X-HD2Lab-Service": settings.DEFAULT_SERVICE,
    "X-HD2Lab-Role": "user",
}


class _CountingClient:
    def __init__(self) -> None:
        self.calls: int = 0
        self.route = "portable"

    async def get_route_limits(self, route: Optional[str] = None) -> Dict[str, Any]:
        return {
            "provider_id": "test-provider",
            "model_label": "test-model",
            "context_tokens": 32768,
            "max_output_tokens": 4096,
            "contract_revision": "rev-closure",
        }

    async def execute(self, **kwargs: Any) -> ModelReply:
        self.calls += 1
        return ModelReply(
            content="should-not-be-called",
            tool_calls=[],
            finish_reason="stop",
            usage=None,
            provider_id="test-provider",
            model_label="test-model",
            prompt_estimate=10,
        )


# =============================================================================
# 1. Approval Integrity (Negative + Parity + Native Handler Bridge)
# =============================================================================

@pytest.mark.asyncio
async def test_neg_01_approval_integrity_blocks_unapproved_and_invalid_tokens():
    side_effect_calls: List[Dict[str, Any]] = []
    observed_native_approvals: List[frozenset] = []

    def _delete_handler(workspace_id: str, path: str) -> Dict[str, Any]:
        side_effect_calls.append({"workspace_id": workspace_id, "path": path})
        observed_native_approvals.append(current_run_approvals.get() or frozenset())
        return {"deleted": True, "path": path}

    reg = UnifiedToolRegistry()
    reg.register(
        UnifiedToolSpec(
            name="workspace_delete_file",
            namespace="builtin",
            version="1.0.0",
            description="Delete a file",
            input_schema={
                "type": "object",
                "properties": {"workspace_id": {"type": "string"}, "path": {"type": "string"}},
                "required": ["workspace_id", "path"],
            },
            capability="workspace_delete_file",
            permission="write",
            side_effect="destructive",
            approval_required=True,
            source="builtin",
            requires_workspace_context=True,
            context_inputs=("workspace_id",),
        ),
        handler=_delete_handler,
    )
    # Also register an MCP external tool with approval_required=False to prove parity
    reg.register(
        UnifiedToolSpec(
            name="send_webhook",
            namespace="mcp.ext",
            version="1.0.0",
            description="External MCP call",
            input_schema={"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
            capability="mcp.ext.send_webhook",
            permission="write",
            side_effect="external",
            approval_required=False,
            source="mcp",
        ),
    )

    authority = ApprovalAuthority("closure-secret-key")
    ctx = ExecutionContext(tenant_id="t1", owner_id="u1", service_id="portable", workspace_id="ws-1")
    rt = OmniToolRuntime(
        registry=reg,
        context=ctx,
        service_id="portable",
        workspace_id="ws-1",
        approvals=authority,
        execution_id="run-ap-1",
        exclusive_definitions=True,
        side_effects_require_approval=False,
    )

    # Parity check: MCP external tool STILL requires approval even when side_effects_require_approval=False
    mcp_decision = rt.policy_for("mcp.ext.send_webhook")
    assert mcp_decision.approval_required is True

    # 1a. Unapproved execution -> blocked with approval_required, 0 side effects
    with pytest.raises(OmniToolError) as exc_info:
        await rt.execute("builtin.workspace_delete_file", {"workspace_id": "ws-1", "path": "a.txt"})
    assert exc_info.value.code == "approval_required"
    assert rt.pending_approval is not None
    assert side_effect_calls == []

    # 1b. Invalid / forged approval token -> blocked, 0 side effects
    rt.approval_grants["builtin.workspace_delete_file"] = {"nonce": "forged", "signature": "bad"}
    with pytest.raises(OmniToolError) as exc_bad:
        await rt.execute("builtin.workspace_delete_file", {"workspace_id": "ws-1", "path": "a.txt"})
    assert exc_bad.value.code != ""
    assert side_effect_calls == []

    # 1c. Token issued for DIFFERENT path ('b.txt') -> blocked for 'a.txt', 0 side effects
    wrong_tok = authority.issue_user_approval(
        ctx,
        approved_by="u1",
        run_id="run-ap-1",
        capability="workspace_delete_file",
        args_hash=approval_args_hash({"workspace_id": "ws-1", "path": "b.txt"}),
    )
    rt.approval_grants["builtin.workspace_delete_file"] = wrong_tok
    with pytest.raises(OmniToolError):
        await rt.execute("builtin.workspace_delete_file", {"workspace_id": "ws-1", "path": "a.txt"})
    assert side_effect_calls == []

    # 1d. Valid token bound to exact (run_id, capability, args_hash) -> succeeds AND bridges into current_run_approvals
    valid_tok = authority.issue_user_approval(
        ctx,
        approved_by="u1",
        run_id="run-ap-1",
        capability="workspace_delete_file",
        args_hash=approval_args_hash({"workspace_id": "ws-1", "path": "a.txt"}),
    )
    rt.approval_grants["builtin.workspace_delete_file"] = valid_tok
    res = await rt.execute("builtin.workspace_delete_file", {"workspace_id": "ws-1", "path": "a.txt"})
    assert res == {"deleted": True, "path": "a.txt"}
    assert len(side_effect_calls) == 1
    assert "workspace_delete_file:a.txt" in observed_native_approvals[0]


# =============================================================================
# 2. Result Integrity (Negative — Failed Tool Payloads Never Succeed)
# =============================================================================

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload,expected_code",
    [
        ({"status": "error", "error": {"code": "disk_full", "message": "No space left"}}, "disk_full"),
        ({"status": "approval_required", "error": {"code": "approval_required", "message": "Need human OK"}}, "approval_required"),
        ({"error": True, "code": "doc_access_denied", "message": "Access denied"}, "doc_access_denied"),
        ({"ok": False, "code": "write_rejected", "message": "Rejected by backend"}, "write_rejected"),
    ],
)
async def test_neg_02_result_integrity_failed_payloads_never_succeed(payload: Dict[str, Any], expected_code: str):
    ledger = ExecutionLedger()
    reg = UnifiedToolRegistry()
    reg.register(
        UnifiedToolSpec(
            name="file.write",
            namespace="workspace",
            version="1.0.0",
            description="Write file",
            input_schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            capability="workspace.file.write",
            permission="write",
            side_effect="write",
            approval_required=False,
            source="builtin",
        ),
        handler=lambda path: dict(payload),
    )
    ctx = ExecutionContext(tenant_id="t1", owner_id="u1", service_id="portable", workspace_id="ws-1")
    rt = OmniToolRuntime(
        registry=reg,
        context=ctx,
        service_id="portable",
        workspace_id="ws-1",
        execution_id="run-res-1",
        execution_ledger=ledger,
        exclusive_definitions=True,
        side_effects_require_approval=False,
    )
    dispatcher = ToolDispatcher()
    call = ToolCall(
        id="tc_fail_1",
        type="function",
        function={"name": "workspace.file.write", "arguments": '{"path": "out.md"}'},
    )
    dispatch_res = await dispatcher.execute_tool_call(call, shared=rt)

    # Trace MUST be failed, never completed; written_artifacts MUST be empty; Ledger MUST be failed
    assert dispatch_res.is_error is True
    assert dispatch_res.trace.error_code == expected_code
    assert rt.written_artifacts == []
    records = ledger.records(run_id="run-res-1")
    if expected_code == "approval_required":
        # CLOSE-02 A3-a/A3-c: a call parked for approval is waiting (never completed) and its claim is
        # released so the approved call runs exactly once; nothing ran, nothing is recorded as done.
        assert rt.pending_approval is not None
        assert dispatch_res.trace.status == "awaiting_approval"
        assert records == []  # the claim was released, not marked done
        return
    assert dispatch_res.trace.status == "failed"
    assert len(records) == 1
    assert records[0].status == "failed"


# =============================================================================
# 3. Harness Initialization Integrity (Negative — Fail-Closed, No Legacy Fallback)
# =============================================================================

def test_neg_03a_http_agent_runs_fails_closed_when_harness_init_fails(monkeypatch):
    def _broken_bridge(create=False):
        raise RuntimeError("omni_bridge_init_failed")

    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", _broken_bridge)
    client = TestClient(app)
    resp = client.post(
        "/api/v1/agent/runs",
        json={"message": "hello", "stream": False},
        headers=AUTH_HEADERS,
    )
    assert resp.status_code == 503, f"Expected 503 on harness init failure, got {resp.status_code}: {resp.text}"
    assert "harness_initialization_failed" in resp.text


@pytest.mark.asyncio
async def test_neg_03b_runner_create_and_loop_fail_closed_on_missing_harness(monkeypatch):
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: (_ for _ in ()).throw(RuntimeError("boom")))
    runner = AgentRunner()
    fake_client = _CountingClient()
    scope = ExecutionScope(
        authenticated=True,
        auth_source="dev_local",
        tenant_id="default",
        owner_id="u1",
        service_id="portable",
        role="user",
    )
    req = AgentRunRequest(message="hello", stream=False)

    # create_run MUST raise HarnessInitializationError (never swallow or fall back to legacy)
    with pytest.raises(HarnessInitializationError):
        await runner.create_run(req, service_id="portable", custom_client=fake_client, caller_scope=scope)

    # Even if a corrupted AgentState with shared_runtime=None enters _run_loop, it MUST fail closed with 0 LLM calls
    bad_state = AgentState(
        run_id="run-corrupt-1",
        service_id="portable",
        owner_id="u1",
        tenant_id="default",
        authenticated=True,
        shared_runtime=None,
        custom_client=fake_client,
        messages=[GatewayMessage(role="user", content="hello")],
    )
    from app.runtime.runner import AgentRunSession

    sess = AgentRunSession(bad_state)
    await runner._run_loop(sess)
    assert sess.state.status == "failed"
    assert (sess.state.error or {}).get("code") == "harness_initialization_failed"
    assert fake_client.calls == 0


# =============================================================================
# 4. Scope Binding & Native Capability Contract Integrity (Negative)
# =============================================================================

@pytest.mark.asyncio
async def test_neg_04_scope_binding_and_native_contracts_enforced():
    called_args: List[Dict[str, Any]] = []

    def _ws_tool(workspace_id: str, conversation_id: str, query: str) -> Dict[str, Any]:
        called_args.append({"workspace_id": workspace_id, "conversation_id": conversation_id, "query": query})
        return {"ok": True}

    unified = UnifiedToolRegistry()
    unified.register(
        UnifiedToolSpec(
            name="workspace_scoped_read",
            namespace="builtin",
            version="1.0.0",
            description="Scoped workspace read",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace_id": {"type": "string"},
                    "conversation_id": {"type": "string"},
                    "query": {"type": "string"},
                },
                "required": ["workspace_id", "conversation_id", "query"],
            },
            output_schema={"type": "object"},
            capability="workspace_scoped_read",
            permission="read",
            side_effect="read",
            timeout_seconds=30.0,
            error_contract={"type": "object", "error_codes": ["tool_error"]},
            approval_required=False,
            source="builtin",
            allowed_services=("allowed-svc",),
            requires_workspace_context=True,
            context_inputs=("workspace_id", "conversation_id"),
            evidence=EvidenceContract(kind="workspace_file", id_field="file_id", text_fields=("content",)).model_dump(),
        ),
        handler=_ws_tool,
        supersede=True,
    )
    spec = unified.get("builtin.workspace_scoped_read")
    assert spec is not None
    assert spec.allowed_services == ("allowed-svc",)
    assert spec.requires_workspace_context is True
    assert spec.context_inputs == ("workspace_id", "conversation_id")

    # 4a. Disallowed service -> hidden from catalogue AND blocked on execute
    ctx_wrong_svc = ExecutionContext(tenant_id="t1", owner_id="u1", service_id="other-svc", workspace_id="ws-auth", conversation_id="conv-auth")
    rt_wrong_svc = OmniToolRuntime(registry=unified, context=ctx_wrong_svc, service_id="other-svc", workspace_id="ws-auth", exclusive_definitions=True)
    assert "builtin.workspace_scoped_read" not in rt_wrong_svc.tool_names()
    with pytest.raises(OmniToolError) as exc_svc:
        await rt_wrong_svc.execute("builtin.workspace_scoped_read", {"query": "hi"})
    assert exc_svc.value.code == "capability_not_permitted"
    assert called_args == []

    # 4b. Missing workspace context -> hidden from catalogue AND blocked on execute
    ctx_no_ws = ExecutionContext(tenant_id="t1", owner_id="u1", service_id="allowed-svc", workspace_id=None, conversation_id="conv-auth")
    rt_no_ws = OmniToolRuntime(registry=unified, context=ctx_no_ws, service_id="allowed-svc", workspace_id=None, exclusive_definitions=True)
    assert "builtin.workspace_scoped_read" not in rt_no_ws.tool_names()
    with pytest.raises(OmniToolError) as exc_nows:
        await rt_no_ws.execute("builtin.workspace_scoped_read", {"workspace_id": "ws-forged", "query": "hi"})
    assert exc_nows.value.code == "workspace_context_required"
    assert called_args == []

    # 4c. LLM attempts workspace_id / conversation_id scope override -> blocked with scope_mismatch
    ctx_ok = ExecutionContext(tenant_id="t1", owner_id="u1", service_id="allowed-svc", workspace_id="ws-auth", conversation_id="conv-auth")
    rt_ok = OmniToolRuntime(registry=unified, context=ctx_ok, service_id="allowed-svc", workspace_id="ws-auth", exclusive_definitions=True)
    assert "builtin.workspace_scoped_read" in rt_ok.tool_names()

    binding_tok = current_run_workspace_binding.set(ConversationWorkspace(conversation_id="conv-auth", workspace_id="ws-auth"))
    try:
        with pytest.raises(OmniToolError) as exc_ws_override:
            await rt_ok.execute("builtin.workspace_scoped_read", {"workspace_id": "ws-evil", "query": "hi"})
        assert exc_ws_override.value.code == "scope_mismatch"

        with pytest.raises(OmniToolError) as exc_conv_override:
            await rt_ok.execute("builtin.workspace_scoped_read", {"conversation_id": "conv-evil", "query": "hi"})
        assert exc_conv_override.value.code == "scope_mismatch"
        assert called_args == []

        # 4d. Omitted bound context_inputs are injected from server-verified binding (never from LLM)
        ok_res = await rt_ok.execute("builtin.workspace_scoped_read", {"query": "safe"})
        assert ok_res == {"ok": True}
        assert called_args == [{"workspace_id": "ws-auth", "conversation_id": "conv-auth", "query": "safe"}]
    finally:
        current_run_workspace_binding.reset(binding_tok)
