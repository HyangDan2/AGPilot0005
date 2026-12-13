"""Targeted S04 authoring, scoped activation and effective policy regressions."""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import customizations, workflows_library
from app.core.auth import ExecutionScope, require_authenticated_caller
from app.library.project import ProjectCustomizations, set_project_customizations
from app.library.scoped import reset_scoped_state
from app.library.workflows import WorkflowInputError
from app.workflow.authorization import RuleEnforcer, RuleViolation
from app.workflow.hooks import HookDefinition, HookEvent, HookRegistry
from app.workflow.omni import OmniSharedServices, get_omni_bridge, reset_omni_bridge
from app.workspace.manager import WorkspaceFailure
from app.workspace.tools import ensure_agent_writable_path

from tests.test_r2_workspace_am01_folder import env  # noqa: F401 (fixture)


@pytest.fixture()
def project_api(env):  # noqa: F811
    manager = env["manager"]
    baseline_scope = env["scope"]
    scope = ExecutionScope(tenant_id=baseline_scope.tenant_id, owner_id=baseline_scope.owner_id,
                           service_id=baseline_scope.service_id, role="user",
                           authenticated=True, auth_source="dev_local", principal_kind="user")
    workspace = manager.create_workspace(scope, "authoring").workspace_id
    project = ProjectCustomizations(lambda: manager)
    set_project_customizations(project)
    reset_scoped_state()
    reset_omni_bridge()
    app = FastAPI()
    app.include_router(customizations.router, prefix="/api/v1")
    app.include_router(workflows_library.router, prefix="/api/v1")
    caller = {"scope": scope}
    app.dependency_overrides[require_authenticated_caller] = lambda: caller["scope"]
    with TestClient(app) as client:
        yield client, workspace, caller, project
    reset_omni_bridge()
    reset_scoped_state()
    set_project_customizations(None)


def _workflow():
    return {
        "id": "brief-review", "name": "Brief review", "version": "1.0.0",
        "inputs": [{"name": "subject", "type": "string", "required": True}],
        "approval_gates": ["lookup"],
        "steps": [{"step_id": "lookup", "capability": "workspace.rag.search",
                   "input_bindings": {"query": "$context.inputs.subject"}}],
    }


def test_workflow_manual_draft_revision_selection_and_import_remain_scoped(project_api):
    http, workspace, caller, _project = project_api
    base = f"/api/v1/projects/{workspace}/customizations"
    path = "/items/workflows/brief-review"
    original = json.dumps(_workflow())
    preview = http.post(base + path + "/preview", json={"text": original})
    assert preview.status_code == 200 and preview.json()["ok"], preview.text
    assert http.get(base + "/items/workflows").json()["items"] == []

    saved = http.put(base + path, json={"text": original, "draft": True})
    assert saved.status_code == 200, saved.text
    draft = saved.json()
    assert http.put(base + path, json={"text": original, "draft": True}).status_code == 409
    assert not http.get(base + "/items/workflows").json()["items"][0]["enabled"]
    visible = http.get("/api/v1/workflow-library", params={"workspace_id": workspace}).json()["workflows"]
    assert all(item["source"] != "project" for item in visible)

    current = caller["scope"]
    caller["scope"] = replace(current, principal_kind="machine")
    decision = {"enabled": True, "expected_content_hash": draft["content_hash"]}
    assert http.post(base + path + "/activation", json=decision).status_code == 403
    caller["scope"] = current
    activated = http.post(base + path + "/activation", json=decision)
    assert activated.status_code == 200 and activated.json()["enabled"], activated.text

    reference = {"definition_id": "brief-review", "source": "project",
                 "expected_content_hash": draft["content_hash"], "inputs": {"subject": "revenue"}}
    services = get_omni_bridge().shared_services(SimpleNamespace(
        workspace_id=workspace, workflow=reference, message="Review the brief"), current)
    assert '"subject": "revenue"' in services.workflow_guidance
    assert "workflow_guidance" not in services.context
    assert services.tool_runtime.executed == []
    assert services.context["workflow_ref"]["checksum"] == draft["content_hash"]
    assert services.tool_runtime.rules.needs_approval("workspace.rag.search")

    changed = json.dumps({**_workflow(), "name": "Revised brief"})
    edited = http.put(base + path, json={"text": changed, "draft": True,
                                         "expected_content_hash": draft["content_hash"]})
    assert edited.status_code == 200, edited.text
    with pytest.raises(WorkflowInputError, match="workflow_definition_unavailable"):
        workflows_library.workflow_guidance(reference, workspace, current)
    assert http.post(base + path + "/activation", json=decision).status_code == 409
    rollback = http.post(base + path + "/rollback", json={"revision": draft["revision"],
                                                           "expected_content_hash": edited.json()["content_hash"]})
    assert rollback.status_code == 200 and rollback.json()["content_hash"] == draft["content_hash"], rollback.text
    assert not http.get(base + "/items/workflows").json()["items"][0]["enabled"]

    bundle = http.get(base + "/export").json()
    assert draft["path"] in bundle["files"]
    assert not any("/authoring/" in filename for filename in bundle["files"])
    # Import never trusts a caller-supplied activation record, including case variants.
    bundle["files"][".agcore/AUTHORING/workflows/brief-review.json"] = '{"active_checksum":"arbitrary"}'
    result = http.post(base + "/import", json={"bundle": bundle, "overwrite": True}).json()
    assert draft["path"] in result["written"]
    assert [row["code"] for row in result["failed"]] == ["path_not_importable"]
    assert not http.get(base + "/items/workflows").json()["items"][0]["enabled"]
    caller["scope"] = replace(current, owner_id="other")
    assert http.get(base + "/items/workflows").status_code in (403, 404)


def test_skill_import_resolves_package_references_and_activation_pins_package(project_api):
    http, workspace, caller, project = project_api
    base = f"/api/v1/projects/{workspace}/customizations"
    skill_path = ".agcore/skills/brief-format/SKILL.md"
    ref_path = ".agcore/skills/brief-format/references/format.md"
    skill = (
        "---\nname: brief-format\nversion: 1.0.0\ndescription: Review brief format.\n"
        "references:\n  - format.md\n---\nUse the format notes.\n"
    )
    bundle = {"format": "agcore.project-bundle/1", "files": {skill_path: skill, ref_path: "Format guide."}}
    imported = http.post(base + "/import", json={"bundle": bundle})
    assert imported.status_code == 200, imported.text
    assert imported.json()["written"] == [skill_path, ref_path]
    assert not http.get(base + "/items/skills").json()["items"][0]["enabled"]
    primary = http.get(base + "/file", params={"path": skill_path}).json()
    assert http.post(base + "/items/skills/brief-format/activation",
                     json={"enabled": True, "expected_content_hash": primary["content_hash"]}).status_code == 200
    assert http.get(base + "/items/skills").json()["items"][0]["enabled"]
    project.write(workspace, caller["scope"], ref_path, "Unapproved edited guide.")
    assert not http.get(base + "/items/skills").json()["items"][0]["enabled"]
    for protected in (".agcore/workflows/brief-review.json", ".AGCORE./skills/brief-format/SKILL.md"):
        with pytest.raises(WorkspaceFailure) as exc:
            ensure_agent_writable_path(protected)
        assert exc.value.status_code == 403


def test_project_execution_rules_reach_runtime_and_cannot_weaken_library(project_api):
    http, workspace, caller, project = project_api
    scope = caller["scope"]
    base = f"/api/v1/projects/{workspace}/customizations"
    change = http.put(base + "/items/rules/limits", json={"text": json.dumps({
        "rules": [
            {"key": "skills.learning_requires_approval", "value": False},
            {"key": "tools.deny", "value": ["blocked"]},
            {"key": "limits.max_tool_calls", "value": 2},
        ],
    })})
    assert change.status_code == 200, change.text
    rules = change.json()["runtime"]["rules"]["effective"]
    assert rules["skills.learning_requires_approval"] is True
    bridge = get_omni_bridge()
    services = bridge.shared_services(SimpleNamespace(
        message="Hello", workspace_id=workspace,
        workflow={"rules": {"tools.deny": []}}), scope)
    with pytest.raises(RuleViolation, match="rule_tool_denied"):
        services.tool_runtime.rules.check_tool("blocked")
    with pytest.raises(RuleViolation, match="rule_tool_budget_exceeded"):
        services.tool_runtime.rules.check_budget(3)
    project.write(workspace, scope, ".agcore/rules/fault.json", "{")
    with pytest.raises(ValueError, match="rule_load_error"):
        bridge.shared_services(SimpleNamespace(message="Hello", workspace_id=workspace), scope)

    enforcer = RuleEnforcer({"tools.allow": ["safe"], "allow_tools": ["safe", "unsafe"],
                             "limits.max_tool_calls": 5, "max_tool_calls": 1})
    with pytest.raises(RuleViolation, match="rule_tool_not_allowed"):
        enforcer.check_tool("unsafe")
    with pytest.raises(RuleViolation, match="rule_tool_budget_exceeded"):
        enforcer.check_budget(2)


@pytest.mark.asyncio
async def test_lifecycle_hooks_use_caller_permission_and_server_workflow_scope():
    hooks = HookRegistry()
    hits = []
    hooks.register(HookDefinition(hook_id="admin", event=HookEvent.SESSION_END,
                                  required_permission="admin", handler=lambda payload: hits.append("admin")))
    hooks.register(HookDefinition(hook_id="caller", event=HookEvent.SESSION_END,
                                  handler=lambda payload: hits.append(payload["workspace_id"])))
    shared = OmniSharedServices(context={}, hooks=hooks,
                                tool_runtime=SimpleNamespace(workspace_id="trusted", caller_permission="write"))
    await shared.dispatch(HookEvent.SESSION_END, {"workspace_id": "untrusted"})
    assert hits == ["trusted"]
