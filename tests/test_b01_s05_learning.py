"""Scoped learning gates and legacy activation entry points."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.library.learning import LearningError, SkillLearning
from app.library.learning_s05 import EvaluationCase
from app.library.project import ProjectError
from app.runtime.state import AgentState
from app.schemas.agent import ToolExecutionTrace
from app.workflow.omni import get_omni_bridge
from test_b01_s04_authoring import env, project_api  # noqa: F401


def test_s05_candidate_cannot_bypass_evaluation_and_activation(project_api, tmp_path, monkeypatch):
    http, workspace, caller, project = project_api
    scope = caller["scope"]
    bridge = get_omni_bridge(create=True)
    learner = SkillLearning(project, state_path=str(tmp_path / "learning.json"))
    monkeypatch.setattr("app.library.learning.get_skill_learning", lambda: learner)
    state = AgentState(
        run_id="run-s05-captured", workspace_id=workspace, execution_scope=scope,
        shared_runtime=SimpleNamespace(registry=bridge.registry), status="completed",
        traces=[ToolExecutionTrace(step=1, tool_name="math.calculate", tool_call_id="call-1",
                                    arguments={"expression": "10+4"}, status="completed",
                                    tool_revision=bridge.registry.get("math.calculate").revision_digest())],
    )
    learner.capture_s05(state)
    learner.capture_s05(state)
    [stored] = learner.list_s05_experiences(workspace, scope)
    assert stored["scope"]["tenant_id"] == scope.tenant_id
    assert stored["traces"][0]["arguments"] == ["expression"]
    assert "10+4" not in str(stored)
    candidate = learner.s05_propose(workspace, scope, state.run_id, "workflows")
    assert learner.s05_propose(workspace, scope, state.run_id, "workflows")["proposal_id"] == candidate["proposal_id"]
    proposal_id = candidate["proposal_id"]
    revision = candidate["revision"]
    with pytest.raises(LearningError, match="proposal_not_found"):
        learner.get_scoped(proposal_id, replace(scope, tenant_id="another"))
    with pytest.raises(LearningError, match="learning_evaluation_required"):
        learner.approve(proposal_id, scope)
    assert candidate["status"] == "DRAFT"
    saved = project.save_item(workspace, scope, "workflows", proposal_id, candidate["text"], draft=True)
    with pytest.raises(ProjectError, match="learning_evaluation_required"):
        project.set_item_enabled(workspace, scope, "workflows", proposal_id, enabled=True,
                                 expected_content_hash=saved["content_hash"])
    response = http.get("/api/v1/workflow-library", params={"workspace_id": workspace})
    assert all(item["id"] != proposal_id for item in response.json()["workflows"])
    learner.begin_s05_evaluation(proposal_id, scope, revision)
    fixture_cases = [EvaluationCase(str(index), f"fixture-{index}", index == 2, False, True, True, True, True)
                     for index in range(3)]
    assert learner.record_s05_evaluation(proposal_id, scope, revision, fixture_cases)["status"] == "EVALUATING"
    with pytest.raises(LearningError, match="learning_evaluation_required"):
        learner.approve_s05(proposal_id, scope, expected_revision=revision)

    # Inject trusted evaluator-shaped records to test state transitions only.
    approved_cases = [replace(case, real_provider=True) for case in fixture_cases]
    assert learner.record_s05_evaluation(proposal_id, scope, revision, approved_cases)["status"] == "APPROVAL_PENDING"
    with pytest.raises(LearningError, match="learning_revision_conflict"):
        learner.approve_s05(proposal_id, scope, expected_revision="obsolete")
    assert learner.approve_s05(proposal_id, scope, expected_revision=revision)["status"] == "ACTIVE"
    response = http.get("/api/v1/workflow-library", params={"workspace_id": workspace})
    assert any(item["id"] == proposal_id for item in response.json()["workflows"])
    assert learner.reject(proposal_id, scope)["status"] == "RETIRED"
    response = http.get("/api/v1/workflow-library", params={"workspace_id": workspace})
    assert all(item["id"] != proposal_id for item in response.json()["workflows"])
    restored = learner.approve_s05(proposal_id, scope, expected_revision=revision, restore_previous=True)
    assert restored["status"] == "ACTIVE" and restored["promotion"]["restored"]
    assert len(restored["promotion_history"]) == 2


@pytest.mark.asyncio
async def test_product_run_captures_scoped_candidates_in_evaluation_queue(monkeypatch, tmp_path):
    import asyncio

    import httpx

    from app.core.auth import ExecutionScope
    from app.library.project import ProjectCustomizations
    from app.main import app
    from app.runtime.runner import runner
    from app.workspace.runtime import get_runtime
    from test_b01_s04_control import call, setup
    from test_b01_s05_delegation import dispatch
    from test_r35_fix002_a2_http_gate import _auth_headers

    monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", "1")
    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "*")
    setup(monkeypatch, [
        dispatch(call("calculate", "math.calculate", expression="3+4")),
        dispatch(content="The verified result is 7."),
    ])
    manager = get_runtime().manager
    auth = ExecutionScope("tenant-a", "alice", "agcore-test", "user", True, "trusted_proxy", principal_kind="user")
    workspace = manager.create_workspace(auth, "learning-fixture").workspace_id
    learner = SkillLearning(ProjectCustomizations(lambda: manager), state_path=str(tmp_path / "learning.json"))
    monkeypatch.setattr("app.library.learning.get_skill_learning", lambda: learner)

    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "Calculate and verify.", "workspace_id": workspace,
        })
        assert started.status_code == 202, started.text
        run_id = started.json()["run_id"]
        await asyncio.wait_for(runner.get_session(run_id).terminal.wait(), 5)
        status = (await client.get(f"/api/v1/agent/runs/{run_id}", headers=headers)).json()
        assert status["status"] == "completed", status
        assert {(item["kind"], item["status"]) for item in status["learning_candidates"]} == {
            ("skills", "EVALUATING"), ("workflows", "EVALUATING"),
        }
        denied = await client.get(f"/api/v1/agent/runs/{run_id}", headers=_auth_headers(tenant="outside"))
        assert denied.status_code == 404
