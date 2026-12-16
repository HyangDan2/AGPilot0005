"""WO-B01-S05-UAT-HF03-CLOSE-03 WP-A targeted regressions (deterministic; Mock/stub basis)."""
from __future__ import annotations

import json

import pytest

from app.core.auth import ExecutionScope
from app.library.project import ProjectCustomizations, set_project_customizations
from app.library.scoped import get_scoped_catalog, project_rules, reset_scoped_state
from app.workflow.omni import reset_omni_bridge
from app.workspace.manager import WorkspaceManager

from tests.test_r2_workspace_am01_folder import env  # noqa: F401 (fixture)

SKILL = "---\nname: {name}\nversion: 1.0.0\ndescription: {name} 설명\n---\n지침 {name}\n"


@pytest.fixture()
def project_env(env, monkeypatch):  # noqa: F811
    manager = env["manager"]
    base = env["scope"]
    scope = ExecutionScope(tenant_id=base.tenant_id, owner_id=base.owner_id, service_id=base.service_id, role="user",
                           authenticated=True, auth_source="dev_local", principal_kind="user")
    workspace = manager.create_workspace(scope, "close03").workspace_id
    docs = manager.create_folder(workspace, scope, "docs")
    folders = [manager.create_folder(workspace, scope, f"d{n}", parent_id=docs.file_id) for n in range(4)]
    for i in range(40):  # ordinary user files outside the control plane
        manager.upload_file(workspace, scope, f"note{i}.md", [f"note {i}".encode()], parent_id=folders[i % 4].file_id)
    project = ProjectCustomizations(lambda: manager)
    set_project_customizations(project)
    reset_scoped_state()
    reset_omni_bridge()
    for name in ("alpha", "beta"):
        project.write(workspace, scope, f".agcore/skills/{name}/SKILL.md", SKILL.format(name=name))
        project.write(workspace, scope, f".agcore/skills/{name}/ref.md", "참고")
    project.write(workspace, scope, ".agcore/rules/limits.json",
                  json.dumps({"rules": [{"key": "limits.max_tool_calls", "value": 5}]}))
    calls = {"recursive": 0, "shallow": 0}
    original = WorkspaceManager.list_files

    def counted(self, workspace_id, scope_, parent_id=None, recursive=False, include_deleted=False):
        calls["recursive" if recursive else "shallow"] += 1
        return original(self, workspace_id, scope_, parent_id, recursive, include_deleted)
    monkeypatch.setattr(WorkspaceManager, "list_files", counted)
    yield {"manager": manager, "scope": scope, "workspace": workspace, "project": project, "calls": calls}
    reset_scoped_state()
    reset_omni_bridge()
    set_project_customizations(None)


def test_a1_control_plane_reads_never_enumerate_the_whole_workspace(project_env):
    project, ws, scope, calls = project_env["project"], project_env["workspace"], project_env["scope"], project_env["calls"]
    files = project.skill_files(ws, scope)
    assert sorted(files) == ["alpha", "beta"] and files["alpha"]["ref.md"] == "참고"
    assert [item["id"] for item in project.items(ws, scope, "rules")] == ["limits"]
    assert project_rules(project, ws, scope)
    assert calls["recursive"] == 0


def test_a1_control_plane_listing_matches_the_full_listing_and_keeps_access_checks(project_env):
    manager, project = project_env["manager"], project_env["project"]
    ws, scope = project_env["workspace"], project_env["scope"]
    full = {(f.relative_path or f.path or "").lstrip("/") for f in manager.list_files(ws, scope, recursive=True)
            if getattr(f.kind, "value", f.kind) == "file"}
    expected = {rel for rel in full if rel.startswith(".agcore/")}
    assert set(project._files(ws, scope)) == expected
    other = ExecutionScope(tenant_id="t-other", owner_id="o-other", service_id=scope.service_id, role="user",
                           authenticated=True, auth_source="dev_local", principal_kind="user")
    with pytest.raises(Exception):
        project._files(ws, other)


def test_a1_recursive_listing_paths_are_unchanged(project_env):
    manager, ws, scope = project_env["manager"], project_env["workspace"], project_env["scope"]
    listed = manager.list_files(ws, scope, recursive=True)
    for item in listed:
        assert item.path == manager._display_path(ws, manager.store.get_file(ws, item.file_id))


def test_a4_the_commands_catalogue_is_built_off_the_event_loop(monkeypatch):
    import asyncio
    import threading

    from app.api import commands
    from app.core.auth import ExecutionScope as Scope

    seen = {}

    def fake(scope, workspace_id):
        seen["thread"] = threading.current_thread()
        try:
            asyncio.get_running_loop()
            seen["in_loop"] = True
        except RuntimeError:
            seen["in_loop"] = False
        return [], {"state": "ok", "errors": []}
    monkeypatch.setattr(commands, "caller_catalogue_with_status", fake)
    monkeypatch.setattr(commands, "_dynamic", lambda scope, ws: {"workflows": [], "skills": [], "errors": {}})
    scope = Scope(tenant_id="t", owner_id="o", service_id="svc", role="user", authenticated=True,
                  auth_source="dev_local", principal_kind="user")
    out = asyncio.run(commands.list_commands(workspace_id=None, scope=scope))
    assert out["catalogue_status"]["state"] == "ok"
    assert seen["in_loop"] is False and seen["thread"] is not threading.main_thread()


def _services(project_env, message):
    from types import SimpleNamespace

    from app.core.auth import current_execution_scope
    from app.workflow.omni import get_omni_bridge

    scope = project_env["scope"]
    token = current_execution_scope.set(scope)
    try:
        return get_omni_bridge().shared_services(
            SimpleNamespace(workspace_id=project_env["workspace"], message=message), scope), token
    except Exception:
        current_execution_scope.reset(token)
        raise


def _activate_all(project_env):
    project, ws, scope = project_env["project"], project_env["workspace"], project_env["scope"]
    for name in ("alpha", "beta"):
        found = project.read(ws, scope, f".agcore/skills/{name}/SKILL.md")
        project.set_item_enabled(ws, scope, "skills", name, True, expected_content_hash=found["content_hash"]) \
            if hasattr(project, "set_item_enabled") else None


def test_a2_the_model_sees_the_whole_catalogue_without_matching_the_users_words(project_env):
    from app.core.auth import current_execution_scope

    services, token = _services(project_env, "스킬 뭐 있냐?")
    try:
        text = "\n".join(services.guidance_lines())
        manifest = services.context["skill_manifest"]
        names = {item["name"] for item in manifest["items"]}
        assert manifest["total"] == len(services.tool_runtime.skills.discover_skills()) > 0
        assert "[스킬 카탈로그]" in text and "skill.list" in text
        assert names <= {s.name for s in services.tool_runtime.skills.discover_skills()}
    finally:
        current_execution_scope.reset(token)


def test_a2_skill_list_pages_the_catalogue_and_reports_sources(project_env):
    import asyncio

    from app.core.auth import current_execution_scope

    services, token = _services(project_env, "hello")
    try:
        runtime = services.tool_runtime
        assert "skill.list" in runtime.tool_names()
        assert any(d["function"]["name"] == "skill.list" for d in runtime.definitions())
        out = asyncio.run(runtime.execute("skill.list", {"kind": "all"}))
        payload = out.get("result", out) if isinstance(out, dict) else out
        assert payload["skills_total"] == len(runtime.skills.discover_skills())
        assert payload["sources"]["workspace_skills"] in ("ok", "not_bound")
        assert "workflows" in payload
    finally:
        current_execution_scope.reset(token)


def test_a2_an_unreadable_workspace_catalogue_is_degraded_not_empty(project_env, monkeypatch):
    from app.api import commands
    from app.library.scoped import DegradedSkillCatalogue
    from app.workflow.omni import get_omni_bridge

    project = project_env["project"]
    monkeypatch.setattr(project, "skill_files", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    base = get_omni_bridge().skills
    engine = get_scoped_catalog().engine_for(base, project_env["workspace"], project_env["scope"])
    assert isinstance(engine, DegradedSkillCatalogue) and engine.catalogue_degraded["retryable"] is True
    assert [s.name for s in engine.discover_skills()] == [s.name for s in base.discover_skills()]  # Global stays
    out = commands._dynamic(project_env["scope"], project_env["workspace"])
    assert out["errors"]["skills"] == "workspace_catalogue_degraded"
    assert out["skills"]  # Global entries are still listed
