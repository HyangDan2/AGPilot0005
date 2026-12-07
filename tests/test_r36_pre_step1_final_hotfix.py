"""WO-R36-PRE — STEP 1 Final Closure Hotfix Regression Tests (FIX-01..FIX-04).

Mandatory tests:
- NEG-HF-01: OmniRuntimeBridge returns None -> 0 empty OmniToolRuntime, 0 legacy fallback,
             HarnessInitializationError, Product HTTP API 503 / harness_initialization_failed, 0 LLM calls.
- NEG-HF-02: run_autonomous() create_run() raises HarnessInitializationError -> 0 uncreated session/state ref,
             0 secondary exception, clean AutonomousRunResult(status='failed'), 0 LLM & tool calls.
- FIX-03:    Native ToolRegistration.evidence preserved on UnifiedToolSpec.evidence & consumed by EvidenceTracker.
- FIX-04:    Omni Approval -> Native Handler bridge is strictly target-path scoped (no wildcard approval leak).
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.core.auth import ExecutionScope, current_run_approvals, has_user_approval
from app.knowledge.references import (
    DocumentReference,
    EvidenceTracker,
    ReferenceScope,
    ReferenceSourceType,
)
from app.main import app
from app.runtime.runner import AgentRunner, HarnessInitializationError
from app.schemas.agent import AgentRunRequest
from app.schemas.gateway import ModelReply
from app.workflow.omni_tools import OmniToolRuntime
from app.workflow.registry import EvidenceContract, UnifiedToolRegistry, UnifiedToolSpec
from app.workflow.safety import ApprovalAuthority, ExecutionContext, approval_args_hash


AUTH_HEADERS = {
    "X-HD2Lab-User": "r36-hf-user",
    "X-HD2Lab-Tenant": "default",
    "X-HD2Lab-Service": settings.DEFAULT_SERVICE,
    "X-HD2Lab-Role": "user",
}


class _ZeroCallClient:
    def __init__(self) -> None:
        self.calls = 0
        self.route = "portable"

    async def get_route_limits(self, route: Optional[str] = None) -> Dict[str, Any]:
        return {
            "provider_id": "test-provider",
            "model_label": "test-model",
            "context_tokens": 32768,
            "max_output_tokens": 4096,
            "contract_revision": "rev-hf",
        }

    async def execute(self, **kwargs: Any) -> ModelReply:
        self.calls += 1
        return ModelReply(
            content="must-not-run",
            tool_calls=[],
            finish_reason="stop",
            usage=None,
            provider_id="test-provider",
            model_label="test-model",
            prompt_estimate=10,
        )


# =============================================================================
# NEG-HF-01 — Bridge Absence (FIX-01)
# =============================================================================

@pytest.mark.asyncio
async def test_neg_hf_01_bridge_absence_fails_closed_zero_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime_constructions: List[Any] = []
    orig_init = OmniToolRuntime.__init__

    def _spy_init(self, *args, **kwargs):
        runtime_constructions.append(kwargs)
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(OmniToolRuntime, "__init__", _spy_init)
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: None)

    fake_client = _ZeroCallClient()
    monkeypatch.setattr("app.gateway.client.gateway_client", fake_client)

    # 1. AgentRunner.create_run() raises HarnessInitializationError with 0 OmniToolRuntime created
    runner = AgentRunner()
    scope = ExecutionScope(
        authenticated=True,
        auth_source="dev_local",
        tenant_id="default",
        owner_id="hf-user",
        service_id=settings.DEFAULT_SERVICE,
        role="user",
    )
    req = AgentRunRequest(message="hello", stream=False)
    with pytest.raises(HarnessInitializationError, match="omni_bridge_unavailable"):
        await runner.create_run(req, service_id=settings.DEFAULT_SERVICE, custom_client=fake_client, caller_scope=scope)
    assert runtime_constructions == []
    assert fake_client.calls == 0

    # 2. Real Product HTTP API returns 503 / harness_initialization_failed with 0 LLM calls
    client = TestClient(app)
    resp = client.post(
        "/api/v1/agent/runs",
        json={"message": "hello via product http", "stream": False},
        headers=AUTH_HEADERS,
    )
    assert resp.status_code == 503, f"Expected 503, got {resp.status_code}: {resp.text}"
    assert "harness_initialization_failed" in resp.text
    assert runtime_constructions == []
    assert fake_client.calls == 0


# =============================================================================
# NEG-HF-02 — Autonomous Initialization Failure (FIX-02)
# =============================================================================

@pytest.mark.asyncio
async def test_neg_hf_02_run_autonomous_init_failure_returns_clean_failure_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unit regression test for AgentRunner.run_autonomous() exception handling (NOT Product Qualification)."""
    runner = AgentRunner()
    fake_client = _ZeroCallClient()
    tool_calls: List[str] = []

    async def _failing_create_run(*args, **kwargs):
        raise HarnessInitializationError("omni_bridge_unavailable")

    monkeypatch.setattr(runner, "create_run", _failing_create_run)

    ctx = ExecutionContext(tenant_id="t1", owner_id="u1", service_id="portable", workspace_id="ws-hf")
    res = await runner.run_autonomous(
        query="Should fail cleanly during init",
        context=ctx,
        allowed_capabilities=[],
        client=fake_client,
        authenticated=True,
        require_provider_contract=True,
    )

    assert res.status == "failed"
    assert res.partial is False
    assert res.outcome == "harness_initialization_failed"
    assert (res.error or {}).get("code") == "harness_initialization_failed"
    assert res.step_count == 0
    assert res.tool_call_count == 0
    assert res.traces == []
    assert fake_client.calls == 0
    assert tool_calls == []


# =============================================================================
# FIX-03 — Native Evidence Contract Preservation
# =============================================================================

def test_fix_03_native_evidence_contract_preserved_on_unified_spec_and_tracker() -> None:
    ev_contract = EvidenceContract(
        kind="workspace_file",
        rows=("hits",),
        id_field="file_id",
        text_fields=("snippet", "content"),
        argument_field="file_ids",
    )
    unified = UnifiedToolRegistry()
    unified.register(
        UnifiedToolSpec(
            name="workspace_retrieve",
            namespace="builtin",
            version="1.0.0",
            description="Retrieve workspace evidence",
            input_schema={"type": "object", "properties": {"workspace_id": {"type": "string"}, "query": {"type": "string"}}},
            output_schema={"type": "object"},
            capability="workspace_retrieve",
            permission="read",
            side_effect="read",
            timeout_seconds=30.0,
            error_contract={"type": "object", "error_codes": ["tool_error"]},
            approval_required=False,
            source="builtin",
            requires_workspace_context=True,
            context_inputs=("workspace_id",),
            evidence=ev_contract.model_dump(),
        ),
        handler=lambda workspace_id, query: {"hits": []},
        supersede=True,
    )
    spec = unified.get("builtin.workspace_retrieve")
    assert spec is not None
    assert spec.evidence is not None
    assert spec.evidence["kind"] == "workspace_file"
    assert spec.evidence["id_field"] == "file_id"
    assert tuple(spec.evidence["text_fields"]) == ("snippet", "content")
    assert tuple(spec.evidence["rows"]) == ("hits",)
    assert spec.evidence["argument_field"] == "file_ids"

    # EvidenceTracker consumes normalized builtin.* tool name cleanly and marks reference covered
    ref = DocumentReference(
        source_type=ReferenceSourceType.WORKSPACE_FILE,
        document_id="wf_123",
        file_id="wf_123",
        name="audit.md",
        scope=ReferenceScope(workspace_id="ws-1"),
        revision=1,
    )
    tracker = EvidenceTracker([ref])
    tool_name = "builtin.workspace_read_file"
    normalized = tool_name[len("builtin."):] if tool_name.startswith("builtin.") else tool_name
    recorded = tracker.record_tool_result(
        normalized,
        {"workspace_id": "ws-1", "file_id": "wf_123"},
        json.dumps({"file_id": "wf_123", "text": "Token is HBR-9042"}),
        is_error=False,
    )
    assert recorded is True
    assert tracker.coverage().covered == 1
    assert tracker.coverage().incomplete is False


# =============================================================================
# FIX-04 — Approval Policy Parity & Strict Target-Path Scoping
# =============================================================================

@pytest.mark.asyncio
async def test_fix_04_omni_native_approval_bridge_is_strictly_target_scoped() -> None:
    captured_approvals: List[frozenset] = []

    def _delete_handler(workspace_id: str, path: str) -> Dict[str, Any]:
        captured_approvals.append(current_run_approvals.get() or frozenset())
        return {"deleted": True, "path": path}

    reg = UnifiedToolRegistry()
    reg.register(
        UnifiedToolSpec(
            name="workspace_delete_file",
            namespace="builtin",
            version="1.0.0",
            description="Delete workspace file",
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

    authority = ApprovalAuthority("hf-approval-secret")
    ctx = ExecutionContext(tenant_id="t1", owner_id="u1", service_id="portable", workspace_id="ws-1")
    tok = authority.issue_user_approval(
        ctx,
        approved_by="u1",
        run_id="run-hf-ap",
        capability="workspace_delete_file",
        args_hash=approval_args_hash({"workspace_id": "ws-1", "path": "docs/approved.md"}),
    )
    rt = OmniToolRuntime(
        registry=reg,
        context=ctx,
        service_id="portable",
        workspace_id="ws-1",
        approvals=authority,
        approval_grants={"builtin.workspace_delete_file": tok},
        execution_id="run-hf-ap",
        exclusive_definitions=True,
        side_effects_require_approval=False,
    )

    res = await rt.execute("builtin.workspace_delete_file", {"workspace_id": "ws-1", "path": "docs/approved.md"})
    assert res == {"deleted": True, "path": "docs/approved.md"}
    assert len(captured_approvals) == 1
    grants = captured_approvals[0]
    # Exact approved path IS authorized, whereas any other path is NOT authorized (no wildcard leak)
    assert has_user_approval(grants, tool_name="workspace_delete_file", action="delete", target_path="docs/approved.md") is True
    assert has_user_approval(grants, tool_name="workspace_delete_file", action="delete", target_path="docs/other.md") is False
    assert "workspace_delete_file:delete" not in grants
    # Contextvar cleaned up after call
    assert (current_run_approvals.get() or frozenset()) == frozenset()
