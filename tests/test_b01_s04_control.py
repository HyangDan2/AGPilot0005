"""S04 control regressions through the existing HTTP/SSE agent entry."""
import json
from types import SimpleNamespace

import httpx
import pytest

from app.core.auth import ExecutionScope
from app.main import app
from app.runtime.runner import runner
from app.schemas.gateway import FunctionCall, ModelReply, ToolCall
from app.workflow.authorization import RuleEnforcer
from app.workflow.hooks import HookRegistry
from app.workflow.ledger import ExecutionLedger
from app.workflow.omni import OmniRuntimeBridge
from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec, register_native_builtins
from app.workflow.safety import ApprovalAuthority
from test_r35_fix002_a2_http_gate import (
    _ScriptedGatewayClient, _auth_headers, _install_gateway, _install_trusted_proxy,
    _parse_sse_events, _wait_for_status,
)


def call(call_id, tool, **arguments):
    return ToolCall(id=call_id, function=FunctionCall(name=tool, arguments=json.dumps(arguments)))


def reply(*tools, content=""):
    return ModelReply(content=content, tool_calls=list(tools),
                      finish_reason="tool_calls" if tools else "stop", model_label="fixture")


def setup(monkeypatch, responses, *, ttl=300):
    _install_trusted_proxy(monkeypatch)
    registry = UnifiedToolRegistry()
    register_native_builtins(registry)
    effects = []
    for name, approval in (("prepare", False), ("apply", True)):
        def record(label, name=name):
            effects.append((name, label))
            return {"ok": True}
        registry.register(UnifiedToolSpec(
            name=name, namespace="fixture", capability=f"fixture.{name}",
            permission="write", side_effect="write", approval_required=approval,
            input_schema={"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]},
        ), handler=record)
    service = SimpleNamespace(
        tool_policy=None, office_availability=lambda: {},
        runtime=SimpleNamespace(
            registry=registry, mcp=None, hooks=HookRegistry(), skills=None, rules=RuleEnforcer({}),
            office=None, approvals=ApprovalAuthority("local-fixture-only", default_ttl_seconds=ttl),
            execution_ledger=ExecutionLedger(),
        ),
    )
    bridge = OmniRuntimeBridge(service)
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)
    gateway = _ScriptedGatewayClient(responses)
    prompts = []
    execute = gateway.execute

    async def capture(**kwargs):
        prompts.append(kwargs)
        return await execute(**kwargs)

    gateway.execute = capture
    _install_gateway(monkeypatch, gateway)
    return effects, prompts


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["approve", "steer", "expire"])
async def test_paused_batch_only_executes_approved_remaining_calls(monkeypatch, action):
    effects, prompts = setup(monkeypatch, [
        reply(call("prior", "fixture.prepare", label="before"),
              call("chosen", "fixture.apply", label="approval"),
              call("tail", "fixture.prepare", label="after")),
        reply(content="Fixture done."),
    ], ttl=1 if action == "expire" else 300)
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Perform fixture"})
        assert started.status_code == 202, started.text
        run_id = started.json()["run_id"]
        base = f"/api/v1/agent/runs/{run_id}"
        paused_pre = await _wait_for_status(client, run_id, headers, {"awaiting_approval", "failed"})
        assert paused_pre["status"] == "awaiting_approval", paused_pre
        # FIX-05 Intentional Policy Change: fixture.prepare has side_effect="write", so it pauses before execution
        assert effects == []
        pa_pre = paused_pre["pending_approval"]
        assert pa_pre["tool_name"] == "fixture.prepare"
        acc_pre = await client.post(f"{base}/approve", headers=headers, json={
            "expected_approval_id": pa_pre["approval_id"], "expected_args_hash": pa_pre["args_hash"],
        })
        assert acc_pre.status_code == 200, acc_pre.text

        paused = await _wait_for_status(client, run_id, headers, {"awaiting_approval", "failed"})
        assert paused["status"] == "awaiting_approval", paused
        assert effects == [("prepare", "before")]
        replay = await client.get(f"{base}/events", headers=headers)
        gate = [event for event in _parse_sse_events(replay.text) if event["event"] == "run.awaiting_approval"][-1]
        assert gate["data"]["expires_at"] > 0
        approval_id = gate["data"]["approval_id"]

        if action == "approve":
            refused = await client.post(f"{base}/approve", headers=headers, json={
                "decision": "deny", "expected_approval_id": "obsolete",
            })
            assert refused.status_code == 409
            accepted = await client.post(f"{base}/approve", headers=headers, json={
                "expected_approval_id": approval_id, "expected_args_hash": gate["data"]["args_hash"],
            })
            assert accepted.status_code == 200, accepted.text
            # Third write in batch (fixture.prepare label="after") requires its own individual approval (G12)
            paused_tail = await _wait_for_status(client, run_id, headers, {"awaiting_approval", "completed", "failed"})
            assert paused_tail["status"] == "awaiting_approval", paused_tail
            pa_tail = paused_tail["pending_approval"]
            assert pa_tail["tool_name"] == "fixture.prepare"
            acc_tail = await client.post(f"{base}/approve", headers=headers, json={
                "expected_approval_id": pa_tail["approval_id"], "expected_args_hash": pa_tail["args_hash"],
            })
            assert acc_tail.status_code == 200, acc_tail.text
            assert accepted.json()["run_id"] == run_id
            duplicate = await client.post(f"{base}/approve", headers=headers, json={"expected_approval_id": approval_id})
            assert duplicate.status_code == 409
        elif action == "steer":
            other = await client.post(f"{base}/steer", headers=_auth_headers(user="other"),
                                      json={"instruction": "unauthorized"})
            assert other.status_code == 404
            steered = await client.post(f"{base}/steer", headers=headers,
                                        json={"instruction": "Continue without the pending change."})
            assert steered.status_code == 202, steered.text
            assert steered.json()["invalidated_approval_id"] == approval_id

        # CLOSE-02 A3-b (PO D4): an expired card leaves the run needing input (renewable), not failed
        final = await _wait_for_status(client, run_id, headers, {"completed", "failed", "partial", "needs_input"})
        assert final["status"] == ("needs_input" if action == "expire" else "completed"), final
        if action == "expire":
            assert final["termination_reason"] == "approval_expired" and final["error"] is None
            stale = await client.post(f"{base}/approve", headers=headers, json={
                "expected_approval_id": approval_id, "expected_args_hash": gate["data"]["args_hash"]})
            assert stale.status_code == 409  # the expired card is never reusable
        if action == "steer":
            assert any(message.content == "Continue without the pending change." for message in prompts[-1]["messages"])
        expected = [("prepare", "before")]
        if action == "approve":
            expected += [("apply", "approval"), ("prepare", "after")]
        assert effects == expected


@pytest.mark.asyncio
async def test_model_task_state_requires_observed_evidence_and_reaches_sse(monkeypatch):
    todo = {"id": "check", "title": "Check fixture", "status": "completed", "evidence_call_ids": ["checked"]}
    setup(monkeypatch, [
        reply(call("premature", "system.task_plan_update", plan="Verify fixture", todos=[todo])),
        reply(call("checked", "math.calculate", expression="6*7")),
        reply(call("plan", "system.task_plan_update", plan="Use the observed fixture result", todos=[todo])),
        reply(content="Verified fixture."),
    ])
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Verify fixture"})
        assert started.status_code == 202, started.text
        run_id = started.json()["run_id"]
        final = await _wait_for_status(client, run_id, headers, {"completed", "failed", "partial"})
        assert final["task_state"] is not None, (final["error"], [(t["tool_call_id"], t["error_code"], t["error_message"]) for t in final["traces"]])
        assert final["task_state"]["todos"][0]["evidence_call_ids"] == ["checked"], final
        assert next(t for t in final["traces"] if t["tool_call_id"] == "premature")["error_code"] == "task_evidence_required"
        replay = await client.get(f"/api/v1/agent/runs/{run_id}/events", headers=headers)
        events = _parse_sse_events(replay.text)
        assert sum(event["event"] == "run.task_state" for event in events) == 1


def test_restore_retained_workspace_revision_as_new_revision():
    from app.workspace.manager import WorkspaceFailure
    from app.workspace.runtime import get_runtime

    manager = get_runtime().manager
    scope = ExecutionScope("tenant-checkpoint", "owner-checkpoint", "agcore-test", "user", True, "trusted_proxy")
    workspace = manager.create_workspace(scope, "checkpoint-fixture")
    file = manager.upload_file(workspace.workspace_id, scope, "notes.txt", [b"first"], overwrite=True)
    changed = manager.upload_file(workspace.workspace_id, scope, "notes.txt", [b"second"], overwrite=True)
    with pytest.raises(WorkspaceFailure) as conflict:
        manager.restore_file_revision(workspace.workspace_id, file.file_id, scope, file.revision, changed.revision + 1)
    assert conflict.value.error.code.value == "revision_conflict"
    restored = manager.restore_file_revision(workspace.workspace_id, file.file_id, scope, file.revision, changed.revision)
    assert restored.revision == changed.revision + 1
    assert manager.read_file(workspace.workspace_id, file.file_id, scope).bytes == b"first"
    assert manager.read_file(workspace.workspace_id, file.file_id, scope, revision=changed.revision).bytes == b"second"


@pytest.mark.asyncio
async def test_ambiguous_external_dispatch_cannot_reexecute_after_human_approval():
    from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
    from app.workflow.safety import ExecutionContext, approval_args_hash

    attempts = []

    async def ambiguous(label):
        attempts.append(label)
        raise TimeoutError()

    registry = UnifiedToolRegistry()
    registry.register(UnifiedToolSpec(
        name="submit", namespace="fixture", capability="fixture.submit",
        permission="write", side_effect="external",
        input_schema={"type":"object","properties":{"label":{"type":"string"}}},
    ), handler=ambiguous)
    scope = ExecutionContext(tenant_id="fixture", owner_id="fixture")
    authority = ApprovalAuthority("fixture-only")
    runtime = OmniToolRuntime(registry=registry, context=scope, approvals=authority, execution_id="run-fixture")
    arguments = {"label": "synthetic"}
    for code in ("side_effect_outcome_unconfirmed", "duplicate_side_effect_blocked"):
        runtime.approval_grants["fixture.submit"] = authority.issue_user_approval(
            scope, approved_by="fixture", run_id="run-fixture", capability="fixture.submit",
            args_hash=approval_args_hash(arguments),
        )
        with pytest.raises(OmniToolError) as error:
            await runtime.execute("fixture.submit", arguments)
        assert error.value.code == code
    assert attempts == ["synthetic"]
