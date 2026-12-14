"""WP-04 Adaptive Harness hardening & defect regression tests (F-S05-01..04)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from app.core.auth import ExecutionScope
from app.library.learning import SkillLearning
from app.library.project import ProjectCustomizations
from app.main import app
from app.runtime.delegation import Budget, BudgetRefused, DelegationProposal
from app.runtime.runner import AgentRunSession, HardDeadline, runner
from app.runtime.state import AgentState
from app.workflow import omni
from app.workflow.registry import UnifiedToolSpec
from app.workspace.runtime import get_runtime
from test_b01_s04_control import call, setup
from test_b01_s05_delegation import batch, dispatch
from test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status


def test_budget_refund_is_idempotent_and_zeroes_child_allocation():
    """F-S05-03: refund must credit unused budget at most once and prevent post-refund use."""
    proposal = DelegationProposal.model_validate({
        "id": "idem-refund", "mode": "sequential", "tasks": [
            {"id": "c1", "role": "reviewer", "objective": "check", "model_calls": 2, "tool_calls": 2, "tokens": 4000},
        ],
    })
    pool = Budget(model_calls=4, tool_calls=6, tokens=12_000)
    allocs = pool.allocate(proposal.tasks)
    child = allocs["c1"]
    child.consume(model_calls=1, tool_calls=1, tokens=1000)
    pool.refund(child)
    pool.refund(child)  # second refund must be a no-op
    assert pool == Budget(model_calls=3, tool_calls=5, tokens=11_000)
    assert child == Budget(model_calls=0, tool_calls=0, tokens=0)
    with pytest.raises(BudgetRefused):
        child.consume(model_calls=1)


@pytest.mark.asyncio
async def test_project_child_does_not_overwrite_terminal_status():
    """F-S05-02: late child state updates cannot overwrite a terminal child projection."""
    parent = AgentRunSession(AgentState(run_id="parent-1"))
    child = AgentRunSession(AgentState(run_id="child-1", status="completed", final_answer="done"))
    child.parent = parent
    parent.children["child-1"] = {"run_id": "child-1", "task_id": "t1", "role": "r", "status": "running"}
    await child.project_child()
    assert parent.children["child-1"]["status"] == "completed"
    # Simulate a late out-of-order status update
    child.state.status = "running"
    await child.project_child()
    assert parent.children["child-1"]["status"] == "completed"


@pytest.mark.asyncio
async def test_parent_deadline_cancels_waiting_child_and_blocks_child_resume(monkeypatch):
    """F-S05-01: expired parent deadline cancels child wait and blocks child approval resume."""
    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "1")
    setup(monkeypatch, [
        dispatch(batch(("restricted", ["fixture.restricted_dl"], []))),
        dispatch(call("read", "fixture.restricted_dl")),
    ])
    registry = omni.get_omni_bridge().registry
    registry.register(
        UnifiedToolSpec(name="restricted_dl", namespace="fixture", capability="fixture.restricted_dl",
                        approval_required=True, input_schema={"type": "object", "properties": {}}),
        handler=lambda: {"ok": True},
    )
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Check deadline"})
        root = response.json()["run_id"]
        for _ in range(50):
            snapshot = (await client.get(f"/api/v1/agent/runs/{root}", headers=headers)).json()
            if snapshot["children"] and snapshot["children"][0]["status"] == "awaiting_approval":
                break
            await asyncio.sleep(0.03)
        assert snapshot["children"][0]["status"] == "awaiting_approval"
        child_id = snapshot["children"][0]["run_id"]
        gate = snapshot["children"][0]["approval"]
        # Force parent deadline expiry; child resume must be rejected with 409
        parent_session = runner.get_session(root)
        parent_session.deadline = HardDeadline(0.001)
        await asyncio.sleep(0.02)
        res = await client.post(
            f"/api/v1/agent/runs/{child_id}/approve",
            headers=headers,
            json={"expected_approval_id": gate["approval_id"], "expected_args_hash": gate["args_hash"]},
        )
        assert res.status_code == 409, res.text
        # Cancel parent to clean up the parked child cleanly
        await client.post(f"/api/v1/agent/runs/{root}/cancel", headers=headers)
        final = await _wait_for_status(client, root, headers, {"completed", "partial", "failed", "cancelled"})
        assert final["children"][0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_learning_experiences_cross_tenant_returns_canonical_404_not_500(monkeypatch, tmp_path):
    """F-S05-04: cross-tenant /learning/experiences and /learning/proposals return 404, never 500."""
    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "1")
    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "*")
    setup(monkeypatch, [])
    manager = get_runtime().manager
    alice = ExecutionScope("tenant-a", "alice", "agcore-test", "user", True, "trusted_proxy", principal_kind="user")
    ws_a = manager.create_workspace(alice, "isolated-alpha").workspace_id
    learner = SkillLearning(ProjectCustomizations(lambda: manager), state_path=str(tmp_path / "learning.json"))
    monkeypatch.setattr("app.library.learning.get_skill_learning", lambda: learner)
    monkeypatch.setattr("app.api.learning.get_skill_learning", lambda: learner)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        # Bob (tenant-b) probing Alice's workspace must get canonical 404, not 500
        bob_headers = _auth_headers(user="bob", tenant="tenant-b")
        resp_exp = await client.get("/api/v1/learning/experiences", headers=bob_headers, params={"workspace_id": ws_a})
        assert resp_exp.status_code == 404, resp_exp.text
        body = resp_exp.json()["detail"]
        assert body["code"] == "workspace_not_found"

        resp_prop = await client.get("/api/v1/learning/proposals", headers=bob_headers, params={"workspace_id": ws_a})
        assert resp_prop.status_code == 404, resp_prop.text
        assert resp_prop.json()["detail"]["code"] == "workspace_not_found"


@pytest.mark.asyncio
async def test_learning_http_approve_blocks_unevaluated_s05_candidate(monkeypatch, tmp_path):
    """WP-04: HTTP POST /learning/proposals/{id}/approve blocks unevaluated S05 candidate with 409."""
    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "1")
    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "*")
    setup(monkeypatch, [
        dispatch(call("calc", "math.calculate", expression="5+6")),
        dispatch(content="Result is 11."),
    ])
    manager = get_runtime().manager
    alice = ExecutionScope("tenant-a", "alice", "agcore-test", "user", True, "trusted_proxy", principal_kind="user")
    ws = manager.create_workspace(alice, "learn-http-gate").workspace_id
    learner = SkillLearning(ProjectCustomizations(lambda: manager), state_path=str(tmp_path / "learning.json"))
    monkeypatch.setattr("app.library.learning.get_skill_learning", lambda: learner)
    monkeypatch.setattr("app.api.learning.get_skill_learning", lambda: learner)

    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "Compute 5+6.", "workspace_id": ws,
        })
        run_id = started.json()["run_id"]
        await asyncio.wait_for(runner.get_session(run_id).terminal.wait(), 5)
        snap = (await client.get(f"/api/v1/agent/runs/{run_id}", headers=headers)).json()
        assert snap["learning_candidates"], snap
        cand = snap["learning_candidates"][0]
        # Attempt direct HTTP approval without evaluation -> must be rejected with 409
        bypass = await client.post(
            f"/api/v1/learning/proposals/{cand['proposal_id']}/approve",
            headers=headers,
            json={"expected_revision": cand["revision"]},
        )
        assert bypass.status_code == 409, bypass.text
        assert bypass.json()["detail"]["code"] == "learning_evaluation_required"


@pytest.mark.asyncio
async def test_flag_off_keeps_single_agent_s04_contract(monkeypatch):
    """WP-04: When AGCORE_S05_ADAPTIVE_ENABLED=0, system.delegate is absent and S04 single run works."""
    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "0")
    setup(monkeypatch, [
        dispatch(call("calc", "math.calculate", expression="2+3")),
        dispatch(content="5."),
    ])
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        res = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Compute 2+3"})
        assert res.status_code == 202
        final = await _wait_for_status(client, res.json()["run_id"], headers, {"completed", "failed"})
        assert final["status"] == "completed"
        assert final["root_run_id"] is None
        assert final["children"] == []
        assert omni.get_omni_bridge().registry.get("system.delegate") is None


@pytest.mark.asyncio
async def test_rollback_guard_blocks_by_default_and_enforces_s04_unknown_fence(tmp_path):
    """F-QA-01: rollback blocks by default on UNKNOWN effects, and carry-forward system-blocks S04 re-execution."""
    from app.workflow.ledger import ExecutionLedger, current_operation_id
    from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
    from app.workflow.registry import UnifiedToolRegistry
    from app.workflow.rollback_guard import RollbackBlockedError, prepare_s04_rollback
    from app.workflow.safety import ExecutionContext

    s04_snapshot = tmp_path / "s04_snapshot.db"
    s05_live = tmp_path / "s05_live.db"
    s04_restored = tmp_path / "s04_restored.db"

    # 1. Seed pre-migration S04 snapshot ledger
    snap_ledger = ExecutionLedger(s04_snapshot, backend="sqlite")
    snap_ledger.claim("s04-prior", "step-1", idempotency_key="s04-prior:step-1")
    snap_ledger.succeed("s04-prior", "step-1", {"ok": True}, idempotency_key="s04-prior:step-1")
    snap_ledger.close()

    # Copy snapshot to S05 live DB
    s05_live.write_bytes(s04_snapshot.read_bytes())

    # 2. Execute S05 side effect that times out -> UNKNOWN in s05_live
    executed_s05 = []
    registry = UnifiedToolRegistry()

    async def send_notice(target: str):
        executed_s05.append(target)
        raise TimeoutError("disconnected_after_dispatch")

    spec = UnifiedToolSpec(
        name="send_notice", namespace="fixture", capability="fixture.send_notice",
        permission="write", side_effect="external",
        input_schema={"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
    )
    registry.register(spec, handler=send_notice)
    s05_ledger = ExecutionLedger(s05_live, backend="sqlite")
    s05_runtime = OmniToolRuntime(
        registry=registry, execution_ledger=s05_ledger, execution_id="run-ext-77",
        side_effects_require_approval=False,
        context=ExecutionContext(tenant_id="tenant-a", owner_id="alice", workspace_id="ws-1"),
    )
    s05_runtime.delegation_budget = Budget(3, 8, 4000)
    tok = current_operation_id.set("op-ext-77")
    try:
        with pytest.raises(OmniToolError):
            await s05_runtime.execute("fixture.send_notice", {"target": "order-9"})
    finally:
        current_operation_id.reset(tok)
    s05_ledger.close()
    assert executed_s05 == ["order-9"]

    # 3. Restore S04 snapshot to s04_restored; default rollback guard MUST block
    s04_restored.write_bytes(s04_snapshot.read_bytes())
    with pytest.raises(RollbackBlockedError) as blocked:
        prepare_s04_rollback(s05_live, s04_restored, carry_forward_unknown=False)
    assert blocked.value.code == "unresolved_unknown_effects"
    assert len(blocked.value.unresolved) == 1

    # 4. Carry-forward UNKNOWN fence into s04_restored (idempotent on repeat)
    r1 = prepare_s04_rollback(s05_live, s04_restored, carry_forward_unknown=True)
    r2 = prepare_s04_rollback(s05_live, s04_restored, carry_forward_unknown=True)
    assert r1["carried_s04_fences"] == 1 and r2["carried_s04_fences"] == 1

    # 5. Simulate S04 HF02 runtime (delegation_budget=None) attempting the same logical operation -> SYSTEM BLOCKED!
    executed_after_rollback = []
    registry_s04 = UnifiedToolRegistry()
    registry_s04.register(spec, handler=lambda target: executed_after_rollback.append(target) or {"sent": True})
    s04_ledger = ExecutionLedger(s04_restored, backend="sqlite")
    s04_runtime = OmniToolRuntime(
        registry=registry_s04, execution_ledger=s04_ledger, execution_id="run-ext-77",
        side_effects_require_approval=False,
        context=ExecutionContext(tenant_id="tenant-a", owner_id="alice", workspace_id="ws-1"),
    )
    with pytest.raises(OmniToolError) as err:
        await s04_runtime.execute("fixture.send_notice", {"target": "order-9"})
    assert err.value.code == "duplicate_side_effect_blocked"
    assert executed_after_rollback == []
    # Pre-migration S04 record remains intact
    assert s04_ledger.lookup("s04-prior", "step-1", idempotency_key="s04-prior:step-1").result == {"ok": True}
    s04_ledger.close()

