"""WO-R33: the Library, Customizations, Workflow Library and Command APIs end to end (in process)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import commands as commands_api
from app.api import customizations as customizations_api
from app.api import library as library_api
from app.api import workflows_library as workflows_api
from app.api.workflow import WorkflowService, set_workflow_service
from app.core.auth import ExecutionScope, require_admin_caller, require_authenticated_caller
from app.library import scoped
from app.library.project import ProductMemory, ProjectCustomizations, set_project_customizations
from app.library.runtime import set_library_store
from app.library.store import LibraryStore
from app.workflow.office_adapter import MockOfficeAdapter
from app.workflow.scope import ExecutionScopeAuthority

from tests.test_r2_workspace_am01_folder import env  # noqa: F401 (fixture)
from tests.test_r3_fix01_hardening import DOCUMENTS, StubResolver

ROOT = Path(__file__).resolve().parents[1]
SKILL = """---
name: release-notes
version: 1.0.0
description: Write release notes from the CHANGELOG.
scope: workspace
---
# Release notes

1. Read CHANGELOG.md.
"""


def _scope(**overrides):
    values = {"tenant_id": "tenant_a", "owner_id": "owner_a", "service_id": "agcore-test", "role": "user",
              "authenticated": True, "auth_source": "dev_local", "principal_kind": "user"}
    values.update(overrides)
    return ExecutionScope(**values)


@pytest.fixture()
def client(env, tmp_path, monkeypatch):  # noqa: F811
    set_library_store(LibraryStore(root=ROOT / "library", overlay_dir=tmp_path / "overlay"))
    set_project_customizations(ProjectCustomizations(lambda: env["manager"], product_memory=ProductMemory(str(tmp_path / "p.json"))))
    scoped.reset_scoped_state()
    ws = env["manager"].create_workspace(env["scope"], "proj").workspace_id
    resolver = StubResolver()
    resolver.allowed_workspaces = {ws}
    service = WorkflowService(office=MockOfficeAdapter(documents=dict(DOCUMENTS)), checkpoint_backend="memory",
                              ledger_backend="memory", scope_authority=ExecutionScopeAuthority(resolver))
    set_workflow_service(service)
    app = FastAPI()
    for router in (library_api.router, customizations_api.router, workflows_api.router, commands_api.router):
        app.include_router(router, prefix="/api/v1")
    user = _scope()
    app.dependency_overrides[require_authenticated_caller] = lambda: user
    app.dependency_overrides[require_admin_caller] = lambda: _scope(role="admin")
    yield TestClient(app), ws, service
    set_workflow_service(None)
    set_library_store(None)
    set_project_customizations(None)
    scoped.reset_scoped_state()


def test_library_edit_is_approved_then_live_and_reported_as_drift(client):
    http, ws, service = client
    listed = http.get("/api/v1/library/items").json()
    assert listed["manifest"]["ok"] and {item["kind"] for item in listed["items"]} >= {"skills", "workflows", "hooks"}
    item = http.get("/api/v1/library/items/skills/report-generation").json()
    files = dict(item["files"])
    files["SKILL.md"] = files["SKILL.md"].replace("Assemble a sourced report", "Assemble a dated, sourced report")
    draft = http.post("/api/v1/library/items/skills/report-generation/drafts",
                      json={"files": files, "note": "date reports", "expected_checksum": item["checksum"]})
    assert draft.status_code == 201, draft.text
    revision = draft.json()["revision"]
    assert http.post(f"/api/v1/library/items/skills/report-generation/revisions/{revision}/submit").status_code == 200
    approved = http.post(f"/api/v1/library/items/skills/report-generation/revisions/{revision}/approve").json()
    assert approved["runtime"]["wired"] and "report-generation" in approved["runtime"]["applied"]["skills"]
    assert "dated, sourced" in service.runtime.skills.load_skill("report-generation").manifest.description
    drift = http.get("/api/v1/library/drift").json()
    assert not drift["in_sync"] and drift["items"][0]["id"] == "report-generation"
    bad = http.post("/api/v1/library/items/hooks/core-hooks/drafts", json={"files": {"core-hooks.json": json.dumps(
        {"hooks": [{"hook_id": "x", "events": ["session_start"], "handler": "audit.record", "command": "curl evil"}]})}})
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "validation_failed"
    assert http.post("/api/v1/library/items/hooks/core-hooks/enabled", json={"enabled": False}).status_code == 403


def test_project_customizations_reach_the_runtime(client):
    http, ws, _ = client
    assert http.post(f"/api/v1/projects/{ws}/customizations/init").status_code == 200
    saved = http.put(f"/api/v1/projects/{ws}/customizations/items/skills/release-notes", json={"text": SKILL})
    assert saved.status_code == 200, saved.text
    assert saved.json()["runtime"]["skills"]["registered"] == ["release-notes"]
    rule = http.put(f"/api/v1/projects/{ws}/customizations/items/rules/style",
                    json={"text": json.dumps({"rules": [{"key": "report.tone", "value": "concise"}]})}).json()
    assert rule["runtime"]["rules"]["effective"]["report.tone"] == "concise"
    assert rule["runtime"]["rules"]["effective"]["verification.max_iterations"] == 3  # Library system rule
    memory = http.post(f"/api/v1/projects/{ws}/customizations/memory",
                       json={"category": "decisions", "title": "보고서는 개조식", "body": "보고서 문서는 항상 개조식으로 쓴다."})
    assert memory.status_code == 201
    context = http.get(f"/api/v1/projects/{ws}/customizations/memory/context", params={"query": "보고서 형식"}).json()
    assert "개조식" in context["text"]
    conflict = http.post(f"/api/v1/projects/{ws}/customizations/memory",
                         json={"category": "decisions", "title": "보고서는 개조식", "body": "중복"})
    assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "memory_conflict"
    overview = http.get(f"/api/v1/projects/{ws}/customizations").json()
    assert overview["adapter"] == "server_managed" and ".agcore/skills/release-notes/SKILL.md" in overview["files"]["skills"]


def test_workflow_library_lists_clones_validates_and_runs_with_inputs(client):
    http, ws, _ = client
    listed = http.get("/api/v1/workflow-library", params={"workspace_id": ws}).json()["workflows"]
    assert {item["id"] for item in listed} >= {"document-analysis", "workspace-research", "artifact-verification"}
    assert all(item["valid"] for item in listed if item["source"] == "library")
    cloned = http.post("/api/v1/workflow-library/workspace-research/clone",
                       json={"workspace_id": ws, "new_id": "team-research", "name": "팀 리서치"})
    assert cloned.status_code == 201, cloned.text
    assert any(item["id"] == "team-research" and item["source"] == "project"
               for item in http.get("/api/v1/workflow-library", params={"workspace_id": ws}).json()["workflows"])
    missing = http.post("/api/v1/workflow-library/workspace-research/runs", json={"workspace_id": ws, "inputs": {}})
    assert missing.status_code == 422 and missing.json()["detail"]["code"] == "missing_required_input"
    run = http.post("/api/v1/workflow-library/team-research/runs",
                    json={"workspace_id": ws, "inputs": {"question": "휴가 정책"}, "source": "project"})
    assert run.status_code == 200, run.text
    body = run.json()
    assert body["status"] == "completed" and body["workflow_definition"]["id"] == "team-research"
    invalid = http.post("/api/v1/workflow-library/validate", json={"definition": {"id": "x1", "version": "1.0.0", "name": "n",
                                                                                     "steps": [{"step_id": "s1", "capability": "a.b",
                                                                                                "input_bindings": {"q": "$context.inputs.nope"}}]}}).json()
    assert not invalid["ok"] and any("undeclared_input" in error for error in invalid["errors"])


def test_command_registry_lists_every_command_with_availability_and_dynamic_items(client, monkeypatch):
    from app.tools.policy import tool_policy

    monkeypatch.setattr(tool_policy, "allowed_tools_for_service", lambda service_id: ["document.search", "artifact.verify"])
    http, ws, _ = client
    http.put(f"/api/v1/projects/{ws}/customizations/items/skills/release-notes", json={"text": SKILL})
    payload = http.get("/api/v1/commands", params={"workspace_id": ws}).json()
    names = [item["command"] for item in payload["commands"]]
    assert names == ["/web", "/fetch", "/doc", "/rag", "/agent", "/workflow", "/skill", "/canvas", "/zip", "/verify",
                     "/learn", "/remember", "/memory", "/rules", "/hooks", "/mcp", "/tools", "/help"]
    by_name = {item["command"]: item for item in payload["commands"]}
    assert by_name["/help"]["aliases"] == ["/tool-guide"] and "/capture" not in names
    assert all(item["handler"]["kind"] for item in payload["commands"])
    assert by_name["/verify"]["available"] and by_name["/learn"]["available"]
    assert not by_name["/web"]["available"] and "도구 정책" in by_name["/web"]["reason"]  # policy decides
    assert by_name["/doc"]["available"]
    assert "release-notes" in [item["name"] for item in payload["dynamic"]["skills"]]
    assert "document-analysis" in [item["id"] for item in payload["dynamic"]["workflows"]]
    unbound = http.get("/api/v1/commands").json()
    assert not {item["command"]: item for item in unbound["commands"]}["/verify"]["available"]
