"""S05 delegation checks through the same Agent HTTP entry as S04."""
import asyncio

import httpx
import pytest

from app.main import app
from app.runtime.delegation import Budget, BudgetRefused, DelegationProposal
from app.schemas.gateway import ModelUsage
from test_b01_s04_control import call, reply, setup
from test_r35_fix002_a2_http_gate import _auth_headers, _parse_sse_events, _wait_for_status


def dispatch(*tools, content=""):
    return reply(*tools, content=content).model_copy(update={
        "usage": ModelUsage(prompt_tokens=100, completion_tokens=30, total_tokens=130),
    })


def batch(*tasks, mode="sequential"):
    return call("delegation", "system.delegate", id="first", mode=mode, tasks=[
        {"id": task_id, "role": "reviewer", "objective": task_id, "capabilities": capabilities,
         "depends_on": dependencies, "model_calls": 2, "tool_calls": 1, "tokens": 4000}
        for task_id, capabilities, dependencies in tasks
    ])


def test_budget_rejects_entire_overcommitted_batch():
    proposal = DelegationProposal.model_validate({
        "id": "budget", "mode": "parallel", "tasks": [
            {"id": str(index), "role": "reviewer", "objective": "verify", "model_calls": 2}
            for index in range(2)
        ],
    })
    pool = Budget(model_calls=3, tool_calls=5, tokens=18_000)
    with pytest.raises(BudgetRefused):
        pool.allocate(proposal.tasks)
    assert pool == Budget(model_calls=3, tool_calls=5, tokens=18_000)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sequential", "parallel"])
async def test_read_only_children_use_existing_entry(monkeypatch, mode):
    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "1")
    deps = ["first"] if mode == "sequential" else []
    tasks = (("first", ["math.calculate"], []), ("second", ["math.calculate"], deps))
    _, prompts = setup(monkeypatch, [
        dispatch(batch(*tasks, mode=mode)),
        dispatch(call("compute1", "math.calculate", expression="6*7")),
        *([
            dispatch(content="Result 42."),
            dispatch(call("compute2", "math.calculate", expression="2*8")),
        ] if mode == "sequential" else [
            dispatch(call("compute2", "math.calculate", expression="2*8")),
            dispatch(content="Result 42."),
        ]),
        dispatch(content="Result 16."),
        dispatch(content="Results from both authorized checks."),
    ])
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Review tasks"})
        assert response.status_code == 202, response.text
        root = response.json()["run_id"]
        final = await _wait_for_status(client, root, headers, {"completed", "partial", "failed"})
        assert final["status"] == "completed", final
        assert final["root_run_id"] == root
        assert [(item["task_id"], item["status"]) for item in final["children"]] == [
            ("first", "completed"), ("second", "completed"),
        ]
        assert all(item["run_id"] != root for item in final["children"])
        events = _parse_sse_events((await client.get(f"/api/v1/agent/runs/{root}/events", headers=headers)).text)
        assert len([event for event in events if event["event"] == "run.child"]) == 4
        assert len(prompts) == 6


@pytest.mark.asyncio
async def test_parallel_delegation_refuses_side_effect_capability(monkeypatch):
    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "1")
    effects, _ = setup(monkeypatch, [
        dispatch(batch(("first", ["fixture.prepare"], []), mode="parallel")),
        dispatch(content="The delegated change was blocked."),
    ])
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Review tasks"})
        final = await _wait_for_status(client, response.json()["run_id"], headers, {"completed", "partial", "failed"})
        assert any(item["error_code"] == "delegation_scope_exceeded" for item in final["traces"]), final
        assert effects == []
        assert final["children"] == []


@pytest.mark.asyncio
async def test_parent_cancel_waits_for_child_cleanup(monkeypatch):
    from app.runtime.runner import runner
    from app.workflow import omni
    from app.workflow.registry import UnifiedToolSpec

    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "1")
    started = asyncio.Event()
    released = asyncio.Event()
    setup(monkeypatch, [
        dispatch(batch(("wait", ["fixture.wait"], []))),
        dispatch(call("read", "fixture.wait")),
    ])

    async def wait():
        started.set()
        try:
            await asyncio.Future()
        finally:
            released.set()

    registry = omni.get_omni_bridge().registry
    registry.register(UnifiedToolSpec(name="wait", namespace="fixture", capability="fixture.wait",
                                      input_schema={"type": "object", "properties": {}}), handler=wait)
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Check fixture"})
        root = response.json()["run_id"]
        try:
            await asyncio.wait_for(started.wait(), 3)
        except TimeoutError:
            statuses = {key: (val.state.status, val.state.error, [trace.model_dump() for trace in val.state.traces])
                        for key, val in runner.sessions.items() if key == root or val.state.parent_run_id == root}
            pytest.fail(str(statuses))
        stop = await client.post(f"/api/v1/agent/runs/{root}/cancel", headers=headers)
        assert stop.status_code == 200, stop.text
        assert released.is_set()
        sessions = runner.get_session(root).children
        assert all(runner.get_session(child).task.done() for child in sessions)
        final = await _wait_for_status(client, root, headers, {"cancelled"})
        assert all(item["status"] == "cancelled" for item in final["children"])


@pytest.mark.asyncio
async def test_child_approval_is_bound_to_child(monkeypatch):
    from app.workflow import omni
    from app.workflow.registry import UnifiedToolSpec

    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "1")
    setup(monkeypatch, [
        dispatch(batch(("restricted", ["fixture.restricted"], []))),
        dispatch(call("read", "fixture.restricted")),
        dispatch(content="Child read verified."),
        dispatch(content="Verified result."),
    ])
    reads = []
    registry = omni.get_omni_bridge().registry
    registry.register(
        UnifiedToolSpec(name="restricted", namespace="fixture", capability="fixture.restricted",
                        approval_required=True, input_schema={"type": "object", "properties": {}}),
        handler=lambda: reads.append(True) or {"ok": True},
    )
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Check fixture"})
        root = response.json()["run_id"]
        for _ in range(50):
            snapshot = (await client.get(f"/api/v1/agent/runs/{root}", headers=headers)).json()
            if snapshot["children"] and snapshot["children"][0]["status"] == "awaiting_approval":
                break
            await asyncio.sleep(0.03)
        gate = snapshot["children"][0]["approval"]
        child = snapshot["children"][0]["run_id"]
        assert child == gate["run_id"] and reads == []
        request = {"expected_approval_id": gate["approval_id"], "expected_args_hash": gate["args_hash"]}
        wrong = await client.post(f"/api/v1/agent/runs/{root}/approve", headers=headers, json=request)
        assert wrong.status_code == 409
        accepted = await client.post(f"/api/v1/agent/runs/{child}/approve", headers=headers, json=request)
        assert accepted.status_code == 200, accepted.text
        final = await _wait_for_status(client, root, headers, {"completed", "partial", "failed"})
        assert final["status"] == "completed" and reads == [True]


@pytest.mark.asyncio
async def test_task_state_revision_rejects_lost_update(monkeypatch):
    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "1")
    setup(monkeypatch, [
        dispatch(call("one", "system.task_plan_update", plan="first", todos=[], expected_revision=0),
                 call("two", "system.task_plan_update", plan="competing", todos=[], expected_revision=0)),
        dispatch(content="Plan updated with revision guard."),
    ])
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Update plan"})
        final = await _wait_for_status(client, response.json()["run_id"], headers, {"completed", "partial", "failed"})
        assert final["task_state"]["revision"] == 1, final
        assert sum(trace["error_code"] == "task_revision_conflict" for trace in final["traces"]) == 1
        assert sum(trace["status"] == "completed" for trace in final["traces"]) == 1


@pytest.mark.asyncio
async def test_first_provider_429_closes_root_model_boundary(monkeypatch):
    from test_r35_fix002_a2_http_gate import _ScriptedGatewayClient

    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "1")
    attempts = []

    async def limited(self, **kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            return dispatch(batch(("first", [], []), ("second", [], []), mode="parallel"))
        request = httpx.Request("POST", "http://fixture.invalid/chat/completions")
        raise httpx.HTTPStatusError("rate limited", request=request,
                                    response=httpx.Response(429, request=request))

    monkeypatch.setattr(_ScriptedGatewayClient, "execute", limited)
    setup(monkeypatch, [])
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Check fixture"})
        final = await _wait_for_status(client, response.json()["run_id"], headers, {"completed", "partial", "failed"})
        assert final["status"] == "failed"
        assert len(attempts) == 2


@pytest.mark.asyncio
async def test_parent_does_not_complete_when_required_child_fails(monkeypatch):
    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "1")
    effects, _ = setup(monkeypatch, [
        dispatch(batch(("must-read", ["math.calculate"], []))),
        dispatch(call("unapproved", "fixture.prepare", label="forbidden")),
        dispatch(content="Completed."),
    ])
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Check fixture"})
        final = await _wait_for_status(client, response.json()["run_id"], headers, {"completed", "partial", "failed"})
        assert final["status"] == "partial", final
        assert final["children"][0]["status"] == "failed"
        assert effects == []


def test_cyclic_delegation_is_rejected():
    with pytest.raises(ValueError, match="acyclic"):
        DelegationProposal.model_validate({
            "id": "cycle", "mode": "parallel", "tasks": [
                {"id": "first", "role": "reviewer", "objective": "verify", "depends_on": ["second"]},
                {"id": "second", "role": "reviewer", "objective": "verify", "depends_on": ["first"]},
            ],
        })
