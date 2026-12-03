"""WO-R33 WP-02/WP-03: repository-based project memory and workspace-scoped customisations."""
from __future__ import annotations

import json

import pytest

from app.library.project import ProductMemory, ProjectCustomizations, ProjectError, turn_memory_context
from app.library.scoped import ProjectHookSync, ScopedSkillCatalog, project_rules
from app.workflow.hooks import HookEvent, HookRegistry
from app.workflow.skills import SkillsEngine
from app.workspace.contracts import LocalBrowserEntry

from tests.test_r2_workspace_am01_folder import Scope, _make_folder, _open, env  # noqa: F401 (fixture)

SKILL = """---
name: release-notes
version: 1.0.0
description: Write release notes from the CHANGELOG.
scope: workspace
required_capabilities:
  - workspace.rag.search
---
# Release notes

1. Read CHANGELOG.md first.
2. Group changes by Added / Fixed.
"""


@pytest.fixture()
def project(env, tmp_path):  # noqa: F811
    return ProjectCustomizations(lambda: env["manager"], product_memory=ProductMemory(str(tmp_path / "product.json")))


def _server_ws(env, name="proj"):  # noqa: F811
    return env["manager"].create_workspace(env["scope"], name).workspace_id


def test_memory_lifecycle_index_and_conflicts(env, project):  # noqa: F811
    ws = _server_ws(env)
    assert project.initialize(ws, env["scope"])["created"]
    added = project.add_memory(ws, env["scope"], category="decisions", title="PDF export uses PyMuPDF Story",
                               body="Content PDF export renders through AGTools PyMuPDF Story with subset fonts.",
                               source="conversation:c1")
    entry = added["entry"]
    assert entry["id"].startswith("mem-") and entry["verified"] is False
    index = project.read(ws, env["scope"], ".agcore/MEMORY.md")["text"]
    assert "PDF export uses PyMuPDF Story" in index and entry["id"] in index
    with pytest.raises(ProjectError) as exc:
        project.add_memory(ws, env["scope"], category="decisions", title="PDF export uses PyMuPDF Story",
                           body="duplicate of the same decision")
    assert exc.value.code == "memory_conflict" and exc.value.context["conflicts"][0]["id"] == entry["id"]
    project.update_memory(ws, env["scope"], entry["id"], verified=True, category="architecture")
    entries = project.memory_entries(ws, env["scope"])
    assert [(item["category"], item["verified"]) for item in entries] == [("architecture", True)]
    history = project.history(ws, env["scope"], ".agcore/memory/decisions.md")
    assert len(history) >= 2  # skeleton, add, move-out
    # the entry was added (rev 2) and moved out (rev 3): diff rev 2 -> current shows the move
    diff = project.diff(ws, env["scope"], ".agcore/memory/decisions.md", base=history[1]["revision"])
    assert diff["changed"]
    project.delete_memory(ws, env["scope"], entry["id"])
    assert project.memory_entries(ws, env["scope"]) == []


def test_secrets_never_enter_memory(env, project):  # noqa: F811
    ws = _server_ws(env)
    with pytest.raises(ProjectError) as exc:
        project.add_memory(ws, env["scope"], category="known-issues", title="token",
                           body="api_key = 9f8e7d6c5b4a39281706")
    assert exc.value.code == "credential_not_allowed"


def test_context_assembly_is_relevant_bounded_and_reused_after_restart(env, project, tmp_path):  # noqa: F811
    ws = _server_ws(env)
    project.add_memory(ws, env["scope"], category="decisions", title="배포는 Beta 먼저",
                       body="운영 배포는 항상 Beta 경로에서 검증한 뒤 Public으로 진행한다.", verified=True)
    project.add_memory(ws, env["scope"], category="known-issues", title="Windows stdio MCP",
                       body="Windows에서는 stdio MCP가 fail-closed 이다.")
    context = project.memory_context(ws, env["scope"], "이번 배포 순서를 정리해 줘")
    assert "배포는 Beta 먼저" in context["text"] and "Windows stdio" not in context["text"]
    assert context["tokens"] <= context["budget"]
    tiny = project.memory_context(ws, env["scope"], "배포 순서", budget_tokens=40)
    assert tiny["text"] == "" or tiny["tokens"] <= 40
    # "restart": a brand new service instance reads the same files
    again = ProjectCustomizations(lambda: env["manager"], product_memory=ProductMemory(str(tmp_path / "p.json")))
    assert "배포는 Beta 먼저" in again.memory_context(ws, env["scope"], "배포 순서")["text"]


def test_memory_is_not_visible_from_another_workspace_or_owner(env, project):  # noqa: F811
    first, second = _server_ws(env, "a"), _server_ws(env, "b")
    project.add_memory(first, env["scope"], category="decisions", title="A only", body="secret plan for workspace A")
    assert project.memory_entries(second, env["scope"]) == []
    assert project.memory_context(second, env["scope"], "secret plan")["text"] == ""
    from app.workspace.manager import WorkspaceFailure

    with pytest.raises(WorkspaceFailure):
        project.memory_entries(first, Scope(owner_id="someone_else"))


def test_session_and_product_scopes(env, project, monkeypatch):  # noqa: F811
    from app.library.project import MemoryEntry, session_memory_key

    ws = _server_ws(env)
    scope = env["scope"]
    key = session_memory_key(scope, "conv-1", workspace_id=ws)
    project.sessions.add(key,
                         MemoryEntry(id="ses-1", category="session", title="표 형식", body="표는 항상 마크다운으로"))
    project.product.save(scope.tenant_id, scope.service_id, [MemoryEntry(
        id="prd-1", category="product", title="문서 톤", body="보고서 문서 톤은 간결한 개조식", verified=True)])
    combined = turn_memory_context(project, scope, workspace_id=ws, conversation_id="conv-1", query="보고서 문서 톤 맞춰 줘")
    assert "표는 항상 마크다운으로" in combined["text"] and "개조식" in combined["text"]
    other = turn_memory_context(project, scope, workspace_id=ws, conversation_id="conv-2", query="보고서 문서 톤")
    assert "마크다운" not in other["text"]
    assert turn_memory_context(project, Scope(service_id="other-service"), workspace_id=None,
                               conversation_id=None, query="보고서 문서 톤")["text"] == ""

    from app.runtime import conversation_archive

    monkeypatch.setattr(conversation_archive, "_ARCHIVE", None)
    restart = ProjectCustomizations(lambda: env["manager"])
    assert restart.sessions.list(key)[0].id == "ses-1"
    for other_key in [
        session_memory_key(Scope(tenant_id="another"), "conv-1", workspace_id=ws),
        session_memory_key(Scope(owner_id="another"), "conv-1", workspace_id=ws),
        session_memory_key(Scope(service_id="another"), "conv-1", workspace_id=ws),
        session_memory_key(scope, "conv-1", workspace_id="another"),
        session_memory_key(scope, "conv-1", workspace_id=ws, branch_id="another"),
    ]:
        assert restart.sessions.list(other_key) == []
        assert not restart.sessions.delete(other_key, "ses-1")
    assert restart.sessions.delete(key, "ses-1")
    assert project.sessions.list(key) == []


def test_folder_provider_writes_real_files_and_browser_snapshot_is_read_only(env, project):  # noqa: F811
    folder = _make_folder(env["allowed"], "repo", {"README.md": "# repo\n"})
    ws = _open(env, folder, name="repo").workspace_id
    assert project.access(ws, env["scope"])["adapter"] == "writable_folder"
    project.add_memory(ws, env["scope"], category="lessons-learned", title="Run tests first",
                       body="Always run the unit suite before pushing.")
    assert "Run tests first" in (folder / ".agcore" / "memory" / "lessons-learned.md").read_text(encoding="utf-8")
    assert (folder / ".agcore" / "MEMORY.md").is_file()

    browser = env["manager"].create_local_browser_workspace(
        env["scope"], "Browser", client_handle_id="h-1",
        entries=[LocalBrowserEntry(path=".agcore/memory/decisions.md",
                                   text="# Decisions\n\n## Use pnpm\nThe project uses pnpm.\n")],
    )
    access = project.access(browser.workspace_id, env["scope"])
    assert access["adapter"] == "browser_snapshot" and not access["writable"] and access["limitation"]
    assert [item["title"] for item in project.memory_entries(browser.workspace_id, env["scope"])] == ["Use pnpm"]
    with pytest.raises(ProjectError) as exc:
        project.add_memory(browser.workspace_id, env["scope"], category="decisions", title="x", body="y")
    assert exc.value.code == "project_read_only"


def test_workspace_skills_are_isolated_and_never_shadow_the_library(env, project):  # noqa: F811
    first, second = _server_ws(env, "a"), _server_ws(env, "b")
    base = SkillsEngine()
    catalog = ScopedSkillCatalog(project)
    project.save_item(first, env["scope"], "skills", "release-notes", SKILL)
    project.save_item(second, env["scope"], "skills", "release-notes", SKILL.replace("Group changes", "Sort changes"))
    engine_a = catalog.engine_for(base, first, env["scope"])
    engine_b = catalog.engine_for(base, second, env["scope"])
    assert "Group changes" in engine_a.load_skill("release-notes").instructions
    assert "Sort changes" in engine_b.load_skill("release-notes").instructions
    assert "release-notes" not in [item.name for item in base.discover_skills()]
    assert catalog.engine_for(base, _server_ws(env, "c"), env["scope"]) is base
    # same-version edit -> rebuilt engine, no stale instructions
    current = project.read(first, env["scope"], ".agcore/skills/release-notes/SKILL.md")
    project.save_item(first, env["scope"], "skills", "release-notes", SKILL.replace("Group changes", "Bucket changes"),
                      expected_content_hash=current["content_hash"])
    assert "Bucket changes" in catalog.engine_for(base, first, env["scope"]).load_skill("release-notes").instructions
    # a project skill named like a Library skill is reported, not registered
    shadow = SKILL.replace("name: release-notes", "name: report-generation")
    project.write(first, env["scope"], ".agcore/skills/report-generation/SKILL.md", shadow)
    engine = catalog.engine_for(base, first, env["scope"])
    assert {"skill": "report-generation", "code": "shadows_library_skill"} in engine.project_conflicts
    assert engine.load_skill("report-generation").manifest.source == "builtin"


def test_project_hooks_only_fire_for_their_workspace_and_rules_load_on_every_provider(env, project):  # noqa: F811
    import asyncio

    first, second = _server_ws(env, "a"), _server_ws(env, "b")
    project.save_item(first, env["scope"], "hooks", "guard", json.dumps({"hooks": [
        {"hook_id": "guard", "events": ["before_file_write"], "handler": "security.write_guard",
         "failure_policy": "fail_closed"}]}))
    hooks = HookRegistry()
    registered = ProjectHookSync(project).sync(hooks, first, env["scope"])
    assert registered == [f"project:{first}:guard@before_file_write"]
    from app.workflow.hooks import HookValidationError

    with pytest.raises(HookValidationError):
        asyncio.run(hooks.dispatch(HookEvent.BEFORE_FILE_WRITE, {"workspace_id": first, "path": ".git/x"},
                                   granted_permission="admin"))
    asyncio.run(hooks.dispatch(HookEvent.BEFORE_FILE_WRITE, {"workspace_id": second, "path": ".git/x"},
                               granted_permission="admin"))  # other workspace: not applied
    project.save_item(first, env["scope"], "rules", "style", json.dumps({"rules": [{"key": "report.tone", "value": "concise"}]}))
    assert project_rules(project, first, env["scope"]) [0]["key"] == "report.tone"
    assert project_rules(project, second, env["scope"]) == []


def test_invalid_project_items_are_refused_before_writing(env, project):  # noqa: F811
    ws = _server_ws(env)
    with pytest.raises(ProjectError) as exc:
        project.save_item(ws, env["scope"], "hooks", "bad", json.dumps({"hooks": [
            {"hook_id": "x", "events": ["session_start"], "handler": "subprocess.run"}]}))
    assert exc.value.code == "validation_failed"
    with pytest.raises(ProjectError):
        project.write(ws, env["scope"], "notes/outside.md", "x")
    assert project.overview(ws, env["scope"])["files"]["hooks"] == []
