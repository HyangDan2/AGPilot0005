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


# --------------------------------------------------------------------------- A5 schema-driven file references
def _xlsx_manifest(nested: bool):
    ref = {"type": "string", "x-workspace-ref": {"content_field": "file_content_base64"}}
    props = {"params": {"type": "object", "properties": {"file_ref": ref}, "required": ["file_ref"]}} if nested \
        else {"file_ref": ref}
    return {"version": "1.0.0", "tools": [{
        "name": "office.xlsx.analyze", "description": "Analyze xlsx", "side_effect": "read", "permission": "read",
        "approval_required": False, "input_schema": {"type": "object", "properties": props},
        "endpoint": {"method": "POST", "path": "/api/v1/xlsx/analyze"}}]}


async def _a5_runtime(monkeypatch, nested=False, bind=True):
    import httpx

    from app.core.auth import ConversationWorkspace, current_execution_scope, current_run_workspace_binding
    from app.tools.dynamic_discovery import DynamicCapabilityDiscovery
    from app.workflow.omni_tools import OmniToolRuntime
    from app.workflow.registry import UnifiedToolRegistry
    from app.workflow.safety import ExecutionContext
    from app.workspace.runtime import get_runtime as get_workspace_runtime
    from tests.test_r36_pre_step2_contract_alignment import _scope

    scope = _scope(owner="close03-a5")
    runtime = get_workspace_runtime()
    ws = runtime.manager.create_workspace(scope, name="close03-a5")
    folder = runtime.manager.create_folder(ws.workspace_id, scope, "같은이름")
    top = runtime.manager.upload_file(ws.workspace_id, scope, "매출 보고서.xlsx", [b"TOP"], overwrite=True)
    runtime.manager.upload_file(ws.workspace_id, scope, "매출 보고서.xlsx", [b"NESTED"], overwrite=True,
                                parent_id=folder.file_id)
    sent = []

    async def fake_request(self, method, url, **kwargs):
        sent.append(kwargs.get("json"))
        return httpx.Response(200, json={"capability": "office.xlsx.analyze", "ok": True, "data": {"echo": kwargs.get("json")}},
                              request=httpx.Request(method, url))

    async def fake_get(self, url, **kwargs):
        return httpx.Response(200, json=_xlsx_manifest(nested))
    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    reg = UnifiedToolRegistry()
    await DynamicCapabilityDiscovery(reg, agtools_base_url="http://127.0.0.1:2150", service_token="t").sync_agtools_from_http(
        manifest_path="/api/v1/tools/manifest", manifest_group="tools_manifest")
    ctx = ExecutionContext(tenant_id=scope.tenant_id, owner_id=scope.owner_id, service_id=scope.service_id,
                           workspace_id=ws.workspace_id if bind else None)
    rt = OmniToolRuntime(registry=reg, context=ctx, service_id=scope.service_id,
                         workspace_id=ws.workspace_id if bind else None, execution_id="run-a5",
                         exclusive_definitions=True, side_effects_require_approval=False)
    tokens = [current_execution_scope.set(scope)]
    if bind:
        tokens.append(current_run_workspace_binding.set(
            ConversationWorkspace(workspace_id=ws.workspace_id, conversation_id="conv-a5")))
    return rt, sent, top, tokens


def _reset(tokens):
    from app.core.auth import current_execution_scope, current_run_workspace_binding

    if len(tokens) > 1:
        current_run_workspace_binding.reset(tokens[1])
    current_execution_scope.reset(tokens[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_a5_a_workspace_path_or_file_id_is_resolved_to_pinned_bytes(monkeypatch, nested):
    import base64

    rt, sent, top, tokens = await _a5_runtime(monkeypatch, nested=nested)
    try:
        for ref, expected in (("매출 보고서.xlsx", b"TOP"), (top.file_id, b"TOP"), ("같은이름/매출 보고서.xlsx", b"NESTED")):
            args = {"params": {"file_ref": ref}} if nested else {"file_ref": ref}
            await rt.execute("office.xlsx.analyze", args)
            body = sent[-1]["params"] if nested else sent[-1]
            assert base64.b64decode(body["file_content_base64"]) == expected
            assert body["file_ref"].startswith("wf_")
    finally:
        _reset(tokens)


@pytest.mark.asyncio
async def test_live_delta_a_workspace_rooted_path_as_listed_is_the_same_file(monkeypatch):
    """HF03 WPA-LIVE-DELTA (L04/L05 Live): workspace tools list "/매출 보고서.xlsx"; the model passed that
    form to office.xlsx.analyze and got file_resolution_failed. It is the same Workspace-relative file."""
    import base64

    from app.workflow.omni_tools import OmniToolError

    rt, sent, _top, tokens = await _a5_runtime(monkeypatch)
    try:
        for ref, expected in (("/매출 보고서.xlsx", b"TOP"), ("/같은이름/매출 보고서.xlsx", b"NESTED")):
            await rt.execute("office.xlsx.analyze", {"file_ref": ref})
            assert base64.b64decode(sent[-1]["file_content_base64"]) == expected
        count = len(sent)
        for bad in ("//매출 보고서.xlsx", "/../escape.xlsx", "/없는파일.xlsx"):
            with pytest.raises(OmniToolError) as caught:
                await rt.execute("office.xlsx.analyze", {"file_ref": bad})
            assert caught.value.code == "file_resolution_failed"
        assert len(sent) == count  # nothing unresolvable went upstream
    finally:
        _reset(tokens)


@pytest.mark.asyncio
@pytest.mark.parametrize("ref,reason", [("없는파일.xlsx", None), ("wf_doesnotexist01", None), ("../escape.xlsx", None)])
async def test_a5_an_unresolvable_reference_fails_closed_before_upstream(monkeypatch, ref, reason):
    from app.workflow.omni_tools import OmniToolError

    rt, sent, _top, tokens = await _a5_runtime(monkeypatch)
    try:
        with pytest.raises(OmniToolError) as caught:
            await rt.execute("office.xlsx.analyze", {"file_ref": ref})
        assert caught.value.code == "file_resolution_failed" and sent == []
    finally:
        _reset(tokens)


@pytest.mark.asyncio
async def test_a5_without_a_workspace_a_reference_is_an_agtools_document_id_checked_upstream(monkeypatch):
    # REV.01 R01: the declared schema takes "a Workspace path or an AGTools document ID"; with no Workspace bound the
    # value goes unchanged (no name pattern, no Workspace bytes) and AGTools' owner check (_owned_ref) decides.
    rt, sent, _top, tokens = await _a5_runtime(monkeypatch, bind=False)
    try:
        for ref in ("doc_abc123def456", "kb-7f3a9"):
            await rt.execute("office.xlsx.analyze", {"file_ref": ref})
            assert sent[-1] == {"file_ref": ref}
    finally:
        _reset(tokens)


@pytest.mark.asyncio
async def test_r01_bytes_are_verified_before_upstream(monkeypatch):
    import base64

    from app.workflow.omni_tools import OmniToolError
    from app.workspace.runtime import get_runtime as get_workspace_runtime

    rt, sent, top, tokens = await _a5_runtime(monkeypatch)
    manager = get_workspace_runtime().manager
    try:
        # inline bytes together with a reference are refused (never attributed to the file)
        with pytest.raises(OmniToolError) as caught:
            await rt.execute("office.xlsx.analyze", {"file_ref": "매출 보고서.xlsx",
                                                     "file_content_base64": base64.b64encode(b"FORGED").decode()})
        assert caught.value.context["reason"] == "ambiguous_file_input" and sent == []
        # bytes that no longer hash to the recorded revision are refused (unsynced external edit)
        real = manager._read_content
        monkeypatch.setattr(manager, "_read_content", lambda *a, **k: b"CHANGED ON DISK")
        with pytest.raises(OmniToolError) as caught:
            await rt.execute("office.xlsx.analyze", {"file_ref": top.file_id})
        assert caught.value.context["reason"] == "content_changed_since_sync" and sent == []
        monkeypatch.setattr(manager, "_read_content", real)
        # size: metadata says too big -> refused before reading
        monkeypatch.setattr(manager.settings, "max_file_bytes", 2, raising=False)
        with pytest.raises(OmniToolError) as caught:
            await rt.execute("office.xlsx.analyze", {"file_ref": top.file_id})
        assert caught.value.context["reason"] == "file_too_large" and sent == []
    finally:
        _reset(tokens)


# --------------------------------------------------------------------------- ADDENDUM 01 F01: quota exclusions
def _quota_env(tmp_path, n_files, name="quota"):
    from app.workspace.tools import ToolInvocationContext, WorkspaceToolAdapter
    from tests.test_b01_s05_uat_hf02_close03_fix11 import _manager
    from tests.test_r2_workspace_am01_folder import Scope, _make_folder

    settings, manager, indexer = _manager(tmp_path, max_files_per_workspace=25)
    scope = Scope()
    files = {f"notes/note-{i:02d}.md": f"# note {i}\n\nbody {i}" for i in range(n_files - 1)}
    files["매출 보고서.md"] = "# 매출\n서울 440"  # sorts after notes/: the one a quota cut drops first
    root = _make_folder(tmp_path / "allowed", name, files)
    ws = manager.open_folder(scope, str(root))
    adapter = WorkspaceToolAdapter(manager, None, None, settings=settings)
    return manager, indexer, scope, ws, adapter, ToolInvocationContext(scope=scope), root


@pytest.mark.parametrize("n,registered,excluded", [(24, 24, 0), (25, 25, 0), (26, 25, 1), (43, 25, 18)])
def test_f01_discovered_registered_indexed_and_excluded_are_separate_counts(tmp_path, n, registered, excluded):
    manager, indexer, scope, ws, adapter, ctx, _root = _quota_env(tmp_path, n)
    s = indexer.status(ws.workspace_id, scope)
    assert (s.discovered_count, s.registered_count, s.excluded_count) == (n, registered, excluded)
    assert s.files_total == registered and s.discovery_complete is True
    assert s.excluded_reasons == ({"quota_exceeded": excluded} if excluded else {})
    assert s.indexed_count == s.ready + s.partial                 # index completion is reported on its own
    assert s.scan_partial is bool(excluded)
    listing = adapter._workspace_find_files({"workspace_id": ws.workspace_id, "glob": "*.md"}, ctx)
    if excluded:
        cov = listing["listing_coverage"]
        assert cov["files_excluded"] == excluded and cov["excluded_reasons"] == {"quota_exceeded": excluded}
        assert "not that it does not exist" in cov["note"]
    else:
        assert "listing_coverage" not in listing                  # a complete listing carries no caveat


def test_f01_a_quota_excluded_file_is_never_reported_as_absent(tmp_path):
    manager, indexer, scope, ws, adapter, ctx, root = _quota_env(tmp_path, 43)
    registered = {f.name for f in manager.list_files(ws.workspace_id, scope, recursive=True)}
    on_disk = {p.name for p in root.rglob("*.md")}
    missing = sorted(on_disk - registered)
    assert len(missing) == 18                                     # quota is kept, not raised
    found = adapter._workspace_find_files({"workspace_id": ws.workspace_id, "query": missing[0]}, ctx)
    assert found["total"] == 0
    assert found["listing_coverage"]["files_excluded"] == 18      # ...and the answer must say so
    listed = adapter._workspace_list_files({"workspace_id": ws.workspace_id, "recursive": True}, ctx)
    assert listed["listing_coverage"]["files_discovered"] == 43


def test_f01_resync_after_deleting_files_registers_the_excluded_ones(tmp_path):
    manager, indexer, scope, ws, adapter, ctx, root = _quota_env(tmp_path, 26)
    assert indexer.status(ws.workspace_id, scope).excluded_count == 1
    for i in range(3):
        (root / "notes" / f"note-{i:02d}.md").unlink()
    (root / "notes" / "note-10.md").write_text("# changed\n\nnew body")
    manager.sync_workspace(ws.workspace_id, scope)
    s = indexer.status(ws.workspace_id, scope)
    # one pass evaluates new files before it commits deletions: whatever it registers, it reports honestly
    assert s.discovered_count == 23 and s.registered_count + s.excluded_count == 23
    manager.sync_workspace(ws.workspace_id, scope)                # the next pass converges
    s = indexer.status(ws.workspace_id, scope)
    assert (s.discovered_count, s.registered_count, s.excluded_count) == (23, 23, 0)
    assert s.scan_partial is False and s.excluded_reasons == {}
    found = adapter._workspace_find_files({"workspace_id": ws.workspace_id, "glob": "*.md"}, ctx)
    assert found["total"] == 23 and "listing_coverage" not in found


def test_f01_counts_are_unknown_until_a_scan_has_finished(tmp_path):
    manager, indexer, scope, ws, adapter, ctx, _root = _quota_env(tmp_path, 5)
    manager.sync_service._state_entry(ws.workspace_id).update({"state": "scanning", "excluded": None, "discovered": None})
    s = indexer.status(ws.workspace_id, scope)
    assert s.discovered_count is None and s.excluded_count is None and s.discovery_complete is None


def test_f01_the_model_is_told_up_front_about_files_outside_the_registered_range(project_env, monkeypatch):
    from app.core.auth import current_execution_scope
    from app.workspace.runtime import get_runtime

    manager = get_runtime().manager
    real = manager.scan_status
    monkeypatch.setattr(manager, "scan_status", lambda wid: {**real(wid), "state": "ready", "discovered": 43,
                                                             "excluded": 18, "excluded_reasons": {"quota_exceeded": 18}})
    services, token = _services(project_env, "매출 보고서.xlsx 분석해줘")
    try:
        text = "\n".join(services.guidance_lines())
        assert "[Workspace 범위]" in text and "18개" in text and "quota_exceeded 18" in text
        assert "현재 등록·색인 범위에서 확인되지 않았다" in text
    finally:
        current_execution_scope.reset(token)
    monkeypatch.setattr(manager, "scan_status", lambda wid: {**real(wid), "state": "ready", "excluded": 0})
    services, token = _services(project_env, "안녕")
    try:
        assert "[Workspace 범위]" not in "\n".join(services.guidance_lines())
    finally:
        current_execution_scope.reset(token)


# --------------------------------------------------------------------------- ADDENDUM 01 F04: run initialization cost
def test_f04_one_initialization_pass_lists_the_control_plane_once_and_reads_each_revision_once(project_env, monkeypatch):
    from app.core.auth import current_execution_scope
    from app.library import project as project_mod

    manager = project_env["project"].manager()
    calls = {"subtree": 0, "read": 0}
    real_subtree, real_read = manager.list_subtree, manager.read_file
    monkeypatch.setattr(manager, "list_subtree", lambda *a, **k: (calls.__setitem__("subtree", calls["subtree"] + 1), real_subtree(*a, **k))[1])
    monkeypatch.setattr(manager, "read_file", lambda *a, **k: (calls.__setitem__("read", calls["read"] + 1), real_read(*a, **k))[1])
    project_mod._cache_clear()
    services, token = _services(project_env, "안녕")
    current_execution_scope.reset(token)
    first = dict(calls)
    assert first["subtree"] == 1                                   # QA3/c02fb3c: one listing per file read
    calls.update(subtree=0, read=0)
    services, token = _services(project_env, "안녕")
    current_execution_scope.reset(token)
    assert calls["subtree"] == 1 and calls["read"] == 0            # unchanged revisions are not read again
    assert services.context["skill_manifest"]["total"] > 0


def test_f04_an_edited_skill_is_read_again_and_access_is_checked_every_pass(project_env, monkeypatch):
    from app.core.auth import current_execution_scope
    from app.library import project as project_mod

    project, ws, scope = project_env["project"], project_env["workspace"], project_env["scope"]
    before = project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")
    project.write(ws, scope, ".agcore/skills/alpha/SKILL.md", before["text"].replace("description:", "description: 수정됨"),
                  expected_content_hash=before["content_hash"])
    after = project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")
    assert after["content_hash"] != before["content_hash"] and "수정됨" in after["text"]
    manager = project.manager()
    monkeypatch.setattr(manager, "list_subtree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("access revoked")))
    with pytest.raises(PermissionError):
        with project_mod.control_plane_pass():
            project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")   # cached text is never served without a listing


def test_f05_one_catalogue_build_lists_the_control_plane_once(project_env, monkeypatch):
    from app.api import commands

    manager = project_env["project"].manager()
    calls = {"subtree": 0}
    real = manager.list_subtree
    monkeypatch.setattr(manager, "list_subtree", lambda *a, **k: (calls.__setitem__("subtree", calls["subtree"] + 1), real(*a, **k))[1])
    out = commands._list_commands_sync(project_env["workspace"], project_env["scope"], True, True)
    assert out["catalogue_status"]["state"] in ("ok", "partial")
    assert calls["subtree"] == 1


# --------------------------------------------------------------------------- ADDENDUM 02 R02: cache integrity
def test_r02_a_cache_hit_still_checks_access_and_lifecycle(project_env, monkeypatch):
    from app.library import project as project_mod
    from app.workspace.manager import WorkspaceFailure

    project, ws, scope = project_env["project"], project_env["workspace"], project_env["scope"]
    manager = project.manager()
    project_mod._cache_clear()
    first = project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")
    assert project_mod.content_cache_stats()["entries"] >= 1           # cached (server-stored revision)
    monkeypatch.setattr(manager, "_file_record",            # the per-read access check (REV.01: no display path)
                        lambda *a, **k: (_ for _ in ()).throw(WorkspaceFailure(project_mod_err(), "revoked")))
    with pytest.raises(WorkspaceFailure):
        project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")       # revoked: no cached text served
    monkeypatch.undo()
    monkeypatch.setattr(manager, "_require_open", lambda record: (_ for _ in ()).throw(WorkspaceFailure(project_mod_err(), "closed")))
    with pytest.raises(WorkspaceFailure):
        project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")       # closed Workspace: no cached text
    monkeypatch.undo()
    assert project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")["text"] == first["text"]


def project_mod_err():
    from app.workspace.contracts import WorkspaceErrorCode

    return WorkspaceErrorCode.FILE_NOT_FOUND


def test_r02_bytes_that_do_not_match_the_revision_are_refused_and_never_cached(project_env, monkeypatch):
    from app.library import project as project_mod
    from app.workspace.manager import WorkspaceFailure

    project, ws, scope = project_env["project"], project_env["workspace"], project_env["scope"]
    manager = project.manager()
    project_mod._cache_clear()
    monkeypatch.setattr(manager, "_read_content", lambda *a, **k: b"tampered bytes")
    with pytest.raises(WorkspaceFailure) as caught:
        project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")
    assert caught.value.error.code.value == "content_conflict"
    assert project_mod.content_cache_stats()["entries"] == 0


def test_r02_folder_backed_files_are_verified_on_every_read_and_not_cached(project_env, monkeypatch):
    from app.library import project as project_mod
    from app.workspace.contracts import ContentOrigin

    project, ws, scope = project_env["project"], project_env["workspace"], project_env["scope"]
    manager = project.manager()
    first = project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")      # real verified bytes (blob) for the stub
    verified = (first["text"].encode("utf-8"), first["revision"], first["content_hash"])
    real_record, reads = manager._file_record, {"n": 0}
    monkeypatch.setattr(manager, "_file_record",
                        lambda *a, **k: {**real_record(*a, **k), "origin": ContentOrigin.EXTERNAL.value})
    monkeypatch.setattr(manager, "read_file_bytes", lambda *a, **k: (reads.__setitem__("n", reads["n"] + 1), verified)[1])
    project_mod._cache_clear()
    for _ in range(3):
        project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")
    assert reads["n"] == 3 and project_mod.content_cache_stats()["entries"] == 0


def test_r02_the_cache_has_a_total_byte_budget(monkeypatch):
    from app.library import project as project_mod

    project_mod._cache_clear()
    monkeypatch.setenv("AGCORE_PROJECT_CONTENT_CACHE_BYTES", str(64 * 1024))
    for i in range(40):
        project_mod._cache_put(("ws", f"f{i}", 1, f"h{i}"), "x" * 8000)
    stats = project_mod.content_cache_stats()
    assert stats["bytes"] <= 64 * 1024 and 0 < stats["entries"] < 40
    assert project_mod._cache_get(("ws", "f0", 1, "h0")) is None        # oldest evicted (LRU)
    assert project_mod._cache_get(("ws", "f39", 1, "h39")) is not None
    project_mod._cache_put(("ws", "big", 1, "hb"), "y" * (200 * 1024))
    assert project_mod._cache_get(("ws", "big", 1, "hb")) is None        # oversized item never cached
    project_mod._cache_clear()


# --------------------------------------------------------------------------- ADDENDUM 02 R03: persisted summary
def _restart(manager):
    manager.sync_service._scan_state.clear()  # the in-memory scan state is what a process restart loses


def test_r03_a_quota_partial_summary_survives_a_restart(tmp_path):
    manager, indexer, scope, ws, adapter, ctx, root = _quota_env(tmp_path, 43)
    before = indexer.status(ws.workspace_id, scope)
    _restart(manager)
    after = indexer.status(ws.workspace_id, scope)
    keys = ("discovered_count", "registered_count", "excluded_count", "excluded_reasons", "discovery_complete", "scan_partial")
    assert {k: getattr(after, k) for k in keys} == {k: getattr(before, k) for k in keys}
    assert (after.discovered_count, after.excluded_count) == (43, 18)
    cov = adapter._workspace_find_files({"workspace_id": ws.workspace_id, "glob": "*.md"}, ctx)["listing_coverage"]
    assert cov["files_excluded"] == 18 and "not that it does not exist" in cov["note"]


def test_r03_a_legacy_record_without_a_summary_is_unknown_not_complete(tmp_path):
    manager, indexer, scope, ws, adapter, ctx, root = _quota_env(tmp_path, 26)
    with manager.store.write() as conn:
        conn.execute("UPDATE workspace_watch_state SET last_scan_summary=NULL")   # a pre-R03 database
    _restart(manager)
    s = indexer.status(ws.workspace_id, scope)
    assert s.discovered_count is None and s.excluded_count is None and s.discovery_complete is None
    listing = adapter._workspace_find_files({"workspace_id": ws.workspace_id, "glob": "*.md"}, ctx)
    assert "does not exist" in listing["listing_coverage"]["note"]


def test_r03_a_corrupt_summary_is_unknown(tmp_path):
    manager, indexer, scope, ws, adapter, ctx, root = _quota_env(tmp_path, 5)
    with manager.store.write() as conn:
        conn.execute("UPDATE workspace_watch_state SET last_scan_summary='{not json'")
    _restart(manager)
    assert indexer.status(ws.workspace_id, scope).discovered_count is None


def test_r03_a_complete_workspace_after_restart_carries_no_caveat(tmp_path):
    manager, indexer, scope, ws, adapter, ctx, root = _quota_env(tmp_path, 10)
    _restart(manager)
    s = indexer.status(ws.workspace_id, scope)
    assert (s.discovered_count, s.excluded_count, s.discovery_complete) == (10, 0, True)
    assert "listing_coverage" not in adapter._workspace_find_files({"workspace_id": ws.workspace_id, "glob": "*.md"}, ctx)


def test_r03_a_coverage_lookup_failure_keeps_the_caveat(tmp_path, monkeypatch):
    manager, indexer, scope, ws, adapter, ctx, root = _quota_env(tmp_path, 10)
    monkeypatch.setattr(manager, "scan_status", lambda *_: (_ for _ in ()).throw(RuntimeError("db down")))
    listing = adapter._workspace_find_files({"workspace_id": ws.workspace_id, "glob": "*.md"}, ctx)
    assert listing["listing_coverage"]["complete"] is None and "does not exist" in listing["listing_coverage"]["note"]


# --------------------------------------------------------------------------- ADDENDUM 02 R06: excluded-file read
def test_r06_reading_an_excluded_file_is_a_structured_scope_limited_error(tmp_path):
    manager, indexer, scope, ws, adapter, ctx, root = _quota_env(tmp_path, 43)
    registered = {f.name for f in manager.list_files(ws.workspace_id, scope, recursive=True)}
    excluded = sorted(str(p.relative_to(root)) for p in root.rglob("*.md") if p.name not in registered)[0]
    count_before = len(manager.list_files(ws.workspace_id, scope, recursive=True))
    out = adapter.invoke("workspace_read_file", {"workspace_id": ws.workspace_id, "path": "/" + excluded}, ctx)
    err = out["error"]
    assert out["status"] == "error" and err["code"] == "quota_exceeded"
    assert err["context"].items() >= {"scope_limited": True, "effect": "not_applied", "retryable": False,
                                   "registered": False, "reason": "quota_exceeded"}.items()
    assert "Do not say it does not exist" in err["message"]
    assert len(manager.list_files(ws.workspace_id, scope, recursive=True)) == count_before   # nothing registered
    # a genuinely absent file and a traversal keep the ordinary failure
    for path in ("/없는파일_zz.md", "../outside.md"):
        out = adapter.invoke("workspace_read_file", {"workspace_id": ws.workspace_id, "path": path}, ctx)
        assert out["status"] == "error" and not (out["error"].get("context") or {}).get("scope_limited")


def _r06_gate(traces, results, answer="등록 범위 밖 파일이라 읽을 수 없습니다"):
    from types import SimpleNamespace

    from app.runtime.delivery_gate import verify_actual_delivery
    from app.schemas.gateway import GatewayMessage
    from tests.test_b01_s02_u26_gate1_locator_recovery import _Registry

    msgs = [GatewayMessage(role="tool", name=t.tool_name, tool_call_id=t.tool_call_id, content=results[t.tool_call_id])
            for t in traces]
    state = SimpleNamespace(traces=traces, messages=msgs, status="completed", final_answer=answer, run_id="r",
                            required_artifacts=[], inferred_required_artifacts=[], shared_context={},
                            workspace_id="w", execution_scope=None, backing_store=None)
    return verify_actual_delivery(state, shared_runtime=SimpleNamespace(registry=_Registry(), pending_approval=None,
                                                                         written_artifacts=[], office=None))


def test_r06_a_scope_limited_read_makes_the_run_partial_not_failed():
    import json

    from tests.test_b01_s02_u26_gate1_locator_recovery import _t

    limited = json.dumps({"error": {"code": "quota_exceeded", "message": "outside", "context": {
        "scope_limited": True, "effect": "not_applied", "retryable": False}}, "code": "quota_exceeded"})
    plain = json.dumps({"error": {"code": "file_not_found", "message": "nope", "context": {}}, "code": "file_not_found"})
    a = _t("workspace.read_file", "quota_exceeded", call="c1", workspace_id="w", path="/매출 보고서.md")
    v = _r06_gate([a], {"c1": limited})
    assert (v.status, v.partial, v.outcome) == ("completed", True, "scope_incomplete")
    b = _t("workspace.read_file", "file_not_found", call="c1", workspace_id="w", path="/없는.md")
    assert _r06_gate([b], {"c1": plain}).outcome == "tool_failed_unrecovered"         # existing policy kept
    assert _r06_gate([a], {"c1": limited}, answer="").outcome == "empty_answer"        # still needs an answer
    retryable = limited.replace('"retryable": false', '"retryable": true')
    assert _r06_gate([a], {"c1": retryable}).outcome == "tool_failed_unrecovered"     # only a final refusal
    w = _t("workspace.patch_file", "quota_exceeded", call="c1", workspace_id="w", path="/x.md")
    assert _r06_gate([w], {"c1": limited}).status == "failed"                          # never a write


# --------------------------------------------------------------------------- ADDENDUM 02 R04: catalogue contract
def _r04_workflow(wid):
    return json.dumps({"id": wid, "name": f"WF {wid}", "version": "1.0.0",
                       "inputs": [{"name": "subject", "type": "string", "required": True}], "approval_gates": ["lookup"],
                       "steps": [{"step_id": "lookup", "capability": "workspace.rag.search",
                                  "input_bindings": {"query": "$context.inputs.subject"}}]})


def _r04_pages(runtime, kind):
    pages, cursor = [], None
    while True:
        # list_catalogue is what skill.list executes (A2 covers the tool wiring); the fixture's rule caps tool calls
        payload = runtime.list_catalogue(kind, cursor)
        pages.append(payload)
        cursor = payload.get("next_cursor")
        if cursor is None:
            return pages


def test_r04_every_mode_pages_the_whole_authoritative_catalogue_with_real_validity(project_env, monkeypatch):
    from app.api.workflows_library import _summary, library_workflows, project_workflows
    from app.core.auth import current_execution_scope

    project, ws, scope = project_env["project"], project_env["workspace"], project_env["scope"]
    monkeypatch.setattr(project_env["manager"].settings, "max_files_per_workspace", 1000, raising=False)
    for i in range(105):
        project.write(ws, scope, f".agcore/workflows/wf-{i:03d}.json", _r04_workflow(f"wf-{i:03d}"))
    project.write(ws, scope, ".agcore/workflows/wf-bad-json.json", "{not json")
    project.write(ws, scope, ".agcore/workflows/wf-mismatch.json", _r04_workflow("another-id"))
    project.write(ws, scope, project._activation_path("workflows", "wf-000"),
                  json.dumps({"active_checksum": "sha256:" + "0" * 64}))          # changed since activation
    services, token = _services(project_env, "hello")
    try:
        runtime = services.tool_runtime
        authority = [*project_workflows(ws, scope, include_disabled=True), *library_workflows()]
        expected = {(i["id"], i["source"]): _summary(i)["valid"] for i in authority}
        for kind in ("workflows", "all"):
            pages = _r04_pages(runtime, kind)
            listed = [(w["id"], w["source"]) for p in pages for w in p.get("workflows", [])]
            assert len(listed) == len(set(listed)) and set(listed) == set(expected)          # no gap, no duplicate
            assert pages[0]["workflows_total"] == len(expected) > 100
            assert all(p["complete"] is False for p in pages[:-1]) and pages[-1]["complete"] is True
            valid = {(w["id"], w["source"]): w["valid"] for p in pages for w in p.get("workflows", [])}
            assert valid == expected                                                    # validity is the API's
            assert valid[("wf-bad-json", "project")] is False and valid[("wf-mismatch", "project")] is False
            disabled = [w for p in pages for w in p.get("workflows", []) if w["id"] == "wf-000"]
            assert disabled and disabled[0]["enabled"] is False
            if kind == "all":
                skills = [s["name"] for p in pages for s in p.get("skills", [])]
                assert len(skills) == len(set(skills)) == pages[0]["skills_total"]
        assert "wf-000" not in {i["id"] for i in project_workflows(ws, scope)}           # run/API path unchanged
    finally:
        current_execution_scope.reset(token)


def test_r04_an_unreadable_workflow_source_is_degraded_not_complete(project_env, monkeypatch):
    import app.api.workflows_library as wl
    from app.core.auth import current_execution_scope

    services, token = _services(project_env, "hello")
    try:
        monkeypatch.setattr(wl, "library_workflows", lambda: (_ for _ in ()).throw(OSError("disk")))
        pages = _r04_pages(services.tool_runtime, "all")
        assert pages[-1]["complete"] is False and pages[0]["workflows_total"] is None
        assert pages[0]["sources"]["workflows"] == "degraded"
    finally:
        current_execution_scope.reset(token)


# --------------------------------------------------------------------------- REV.01 residual contracts
def test_rev01_r01_blob_reads_stop_at_the_cap_while_streaming(project_env, monkeypatch):
    from app.workspace.manager import WorkspaceFailure

    manager, ws, scope = project_env["manager"], project_env["workspace"], project_env["scope"]
    ident = manager.upload_file(ws, scope, "big.bin", [b"x" * 4096, b"y" * 4096, b"z" * 4096])
    seen = {"chunks": 0}
    real_iter = manager.storage.iter_content

    def counting(*a, **k):
        for block in real_iter(*a, chunk_size=4096):
            seen["chunks"] += 1
            yield block
    monkeypatch.setattr(manager.storage, "iter_content", counting)
    monkeypatch.setattr(manager.storage, "read_bytes", lambda *a, **k: pytest.fail("whole-file read under a cap"))
    record, wsrec = manager._file_record(ws, ident.file_id, scope), manager._workspace_record(ws, scope)
    with pytest.raises(WorkspaceFailure) as caught:
        manager._read_content(wsrec, record, int(record["revision"]), max_bytes=5000)
    assert caught.value.error.code.value == "file_too_large" and seen["chunks"] == 2   # stopped at chunk 2 of 3


def test_rev01_r02_a_cache_hit_honours_the_run_pin(project_env):
    from app.library import project as project_mod
    from app.workspace.manager import WorkspaceFailure
    from app.workspace.pins import Pin, current_run_reference_pins

    project, ws, scope = project_env["project"], project_env["workspace"], project_env["scope"]
    project_mod._cache_clear()
    first = project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")          # warm the cache
    fid, rev = first["file_id"], first["revision"]
    for pin, code in ((Pin(revision=rev + 1), "revision_conflict"),
                      (Pin(revision=rev, content_hash="sha256:" + "0" * 64), "content_conflict")):
        token = current_run_reference_pins.set({fid: pin})
        try:
            with pytest.raises(WorkspaceFailure) as caught:
                project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")
            assert caught.value.error.code.value == code
        finally:
            current_run_reference_pins.reset(token)
    token = current_run_reference_pins.set({fid: Pin(revision=rev, content_hash=first["content_hash"])})
    try:
        assert project.read(ws, scope, ".agcore/skills/alpha/SKILL.md")["text"] == first["text"]
    finally:
        current_run_reference_pins.reset(token)


def test_rev01_r06_exclusion_is_reported_only_for_recorded_paths_and_only_to_the_caller(tmp_path, monkeypatch):
    from app.workspace.pins import current_delegated_files
    from tests.test_r2_workspace_am01_folder import Scope

    manager, indexer, scope, ws, adapter, ctx, root = _quota_env(tmp_path, 43)
    registered = {f.name for f in manager.list_files(ws.workspace_id, scope, recursive=True)}
    excluded = sorted(str(p.relative_to(root)) for p in root.rglob("*.md") if p.name not in registered)[0]
    read = lambda path, c=ctx: adapter.invoke("workspace_read_file", {"workspace_id": ws.workspace_id, "path": path}, c)
    assert read(excluded)["error"]["code"] == "quota_exceeded"
    # a file added after the scan is unregistered but NOT a recorded exclusion: no exclusion claim
    (root / "late.md").write_text("late")
    assert not (read("late.md")["error"].get("context") or {}).get("scope_limited")
    # a delegated run sees only its selected files: indistinguishable not-found
    token = current_delegated_files.set(frozenset({"wf_other"}))
    try:
        assert not (read(excluded)["error"].get("context") or {}).get("scope_limited")
    finally:
        current_delegated_files.reset(token)
    # another owner learns nothing (no name, reason or count)
    other = type(ctx)(scope=Scope(owner_id="someone-else"))
    out = read(excluded, other)
    assert out["status"] == "error" and not (out["error"].get("context") or {}).get("scope_limited")
    assert "excluded_count" not in json.dumps(out)
    # a closed Workspace reveals nothing either
    from app.workspace.contracts import WorkspaceErrorCode
    from app.workspace.manager import WorkspaceFailure

    real_open = manager._require_open
    monkeypatch.setattr(manager, "_require_open", lambda record: (_ for _ in ()).throw(
        WorkspaceFailure(WorkspaceErrorCode.WORKSPACE_CLOSED, "closed")))
    assert not (read(excluded)["error"].get("context") or {}).get("scope_limited")


def test_rev01_a1_validation_snapshot_is_one_pass_one_identity_and_never_keeps_failures(project_env):
    from app.workspace import manager as mg
    from app.workspace.manager import WorkspaceFailure

    manager, ws, scope = project_env["manager"], project_env["workspace"], project_env["scope"]
    calls = {"n": 0}
    real = manager.store.get_workspace

    def counting(workspace_id):
        calls["n"] += 1
        return real(workspace_id)
    manager.store.get_workspace = counting
    try:
        with mg.validation_snapshot():
            for _ in range(5):
                manager._workspace_record(ws, scope)
            assert calls["n"] == 1                                   # validated once in this pass
            other = type(scope)(**{**scope.__dict__, "owner_id": "intruder"}) if hasattr(scope, "__dict__") else None
            if other is not None:
                with pytest.raises(WorkspaceFailure):
                    manager._workspace_record(ws, other)            # another identity is checked, and refused
                with pytest.raises(WorkspaceFailure):
                    manager._workspace_record(ws, other)            # a failure is never kept
        manager._workspace_record(ws, scope)
        manager._workspace_record(ws, scope)
        assert calls["n"] >= 4                                       # outside a pass: every call checks again
        assert mg._VALIDATION_SNAPSHOT.get() is None
    finally:
        manager.store.get_workspace = real


def test_rev01_r03_scan_error_and_failed_indexing_keep_the_search_caveat(tmp_path, monkeypatch):
    manager, indexer, scope, ws, adapter, ctx, root = _quota_env(tmp_path, 10)
    search = lambda: adapter.invoke("workspace_search_text", {"workspace_id": ws.workspace_id, "query": "note"}, ctx)
    real_status, real_counts = manager.scan_status, manager.store.status_counts
    monkeypatch.setattr(manager, "scan_status", lambda wid: {**real_status(wid), "state": "error", "error": "root_unavailable"})
    cov = search()["result"]["index_coverage"]
    assert cov["complete"] is False and "scan failed" in cov["note"]
    monkeypatch.setattr(manager, "scan_status", real_status)
    monkeypatch.setattr(manager.store, "status_counts", lambda wid: {**real_counts(wid), "FAILED": 2})
    cov = search()["result"]["index_coverage"]
    assert cov["files_index_failed"] == 2 and "could not be indexed" in cov["note"]
    monkeypatch.setattr(manager.store, "status_counts", real_counts)
    note = (search()["result"].get("index_coverage") or {}).get("note", "")
    assert "scan failed" not in note and "could not be indexed" not in note   # only the real state is reported


# --------------------------------------------------------------------------- Live UAT F-LIVE-07: size-limit exclusion
def test_live07_a_file_over_the_size_limit_is_an_exclusion_never_reported_as_absent(tmp_path):
    """Live UAT L09b: a file over max_file_bytes was discovered, never registered, counted as excluded 0, and the
    model answered "does not exist". It is an exclusion like the quota cut: counted, and a read is a final
    scope-limited refusal that says the file exists."""
    from tests.test_b01_s05_uat_hf02_close03_fix11 import _manager
    from tests.test_r2_workspace_am01_folder import Scope, _make_folder
    from app.workspace.tools import ToolInvocationContext, WorkspaceToolAdapter

    settings, manager, indexer = _manager(tmp_path, max_file_bytes=1024)
    scope = Scope()
    root = _make_folder(tmp_path / "allowed", "size", {"작은.md": "# 작은 파일", "접근_로그.csv": "ts,level\n" + "x" * 4096})
    ws = manager.open_folder(scope, str(root))
    adapter, ctx = WorkspaceToolAdapter(manager, None, None, settings=settings), ToolInvocationContext(scope=scope)
    s = indexer.status(ws.workspace_id, scope)
    assert (s.discovered_count, s.registered_count, s.excluded_count) == (2, 1, 1)
    assert s.excluded_reasons == {"file_too_large": 1}
    found = adapter._workspace_find_files({"workspace_id": ws.workspace_id, "query": "접근_로그.csv"}, ctx)
    assert found["total"] == 0 and found["listing_coverage"]["files_excluded"] == 1
    out = adapter.invoke("workspace_read_file", {"workspace_id": ws.workspace_id, "path": "/접근_로그.csv"}, ctx)
    err = out["error"]
    assert out["status"] == "error" and err["code"] == "file_too_large"
    assert err["context"].items() >= {"scope_limited": True, "effect": "not_applied", "retryable": False,
                                   "registered": False, "reason": "file_too_large"}.items()
    assert "Do not say it does not exist" in err["message"]
    out = adapter.invoke("workspace_read_file", {"workspace_id": ws.workspace_id, "path": "/없는파일_zz.csv"}, ctx)
    assert out["status"] == "error" and not (out["error"].get("context") or {}).get("scope_limited")


def test_live_delta_d03_an_excluded_file_is_named_by_search_and_survives_a_restart(tmp_path):
    """HF03 Live Delta D03 (L09b): after an AGCore restart the scan summary of a pass that excluded a file over
    the size limit was not restored (its last_error was not a known partial code), so the listing said only
    "scan failed"; a name search returned nothing and the model answered "does not exist". The summary is
    restored, find_files names the excluded file with its reason, and a read refused by on-demand
    registration as over the limit is scope-limited even when no scan recorded it yet."""
    from tests.test_b01_s05_uat_hf02_close03_fix11 import _manager
    from tests.test_r2_workspace_am01_folder import Scope, _make_folder
    from app.workspace.tools import ToolInvocationContext, WorkspaceToolAdapter

    settings, manager, indexer = _manager(tmp_path, max_file_bytes=1024)
    scope = Scope()
    root = _make_folder(tmp_path / "allowed", "size", {"작은.md": "# 작은 파일", "접근_로그.csv": "ts,level\n" + "x" * 4096})
    ws = manager.open_folder(scope, str(root))
    adapter, ctx = WorkspaceToolAdapter(manager, None, None, settings=settings), ToolInvocationContext(scope=scope)
    manager.sync_service._scan_state.clear()  # a restart: only the persisted summary remains
    status = manager.scan_status(ws.workspace_id)
    assert status["state"] == "ready" and status.get("restored") is True
    assert status["excluded"] == 1 and status["excluded_reasons"] == {"file_too_large": 1} and status["partial"] is True

    found = adapter._workspace_find_files({"workspace_id": ws.workspace_id, "query": "접근_로그"}, ctx)
    assert found["total"] == 0
    assert found["excluded_matches"] == [{"path": "/접근_로그.csv", "name": "접근_로그.csv",
                                          "reason": "file_too_large", "registered": False}]
    assert "Do not say they do not exist" in found["excluded_note"]
    assert found["listing_coverage"]["files_excluded"] == 1
    assert "excluded_matches" not in adapter._workspace_find_files({"workspace_id": ws.workspace_id, "query": "작은"}, ctx)

    # a file grown over the limit after the scan: on-demand registration confirms it, no scan entry yet
    (root / "새_로그.csv").write_text("ts\n" + "y" * 4096, encoding="utf-8")
    out = adapter.invoke("workspace_read_file", {"workspace_id": ws.workspace_id, "path": "/새_로그.csv"}, ctx)
    assert out["status"] == "error" and out["error"]["code"] == "file_too_large"
    assert out["error"]["context"].items() >= {"scope_limited": True, "effect": "not_applied", "retryable": False,
                                               "reason": "file_too_large"}.items()


def test_live_delta_d04_a_registered_file_grown_over_the_limit_is_refused_as_too_large_not_conflict(tmp_path):
    """HF03 Live Delta D04 (F-LIVE-05, Live UAT L09 #0): a registered folder file grew over max_file_bytes. The
    scan kept its old revision/hash (it cannot hash it) while updating size, so every read hashed new bytes
    against the old revision and failed as content_conflict (a retry signal) and the run FAILED. The read is
    refused from metadata as file_too_large, final and scope-limited; nothing is migrated or deleted."""
    import os

    from tests.test_b01_s05_uat_hf02_close03_fix11 import _manager
    from tests.test_r2_workspace_am01_folder import Scope, _make_folder
    from app.workspace.manager import WorkspaceErrorCode, WorkspaceFailure
    from app.workspace.tools import ToolInvocationContext, WorkspaceToolAdapter

    settings, manager, indexer = _manager(tmp_path, max_file_bytes=1024)
    scope = Scope()
    root = _make_folder(tmp_path / "allowed", "grow", {"대용량_로그.csv": "ts,level\n1,INFO\n"})
    ws = manager.open_folder(scope, str(root))
    adapter, ctx = WorkspaceToolAdapter(manager, None, None, settings=settings), ToolInvocationContext(scope=scope)
    ok = adapter.invoke("workspace_read_file", {"workspace_id": ws.workspace_id, "path": "/대용량_로그.csv"}, ctx)
    assert ok.get("status") != "error" and "INFO" in str(ok)
    target = root / "대용량_로그.csv"
    target.write_text("ts,level\n" + "2,WARN\n" * 400, encoding="utf-8")
    os.utime(target, (target.stat().st_atime, target.stat().st_mtime + 5))
    manager.sync_workspace(ws.workspace_id, scope)
    file_id = manager.store.get_file_by_rel_path(ws.workspace_id, "대용량_로그.csv")["file_id"]
    assert manager.store.get_file(ws.workspace_id, file_id)["revision"] == 1  # unchanged registration
    with pytest.raises(WorkspaceFailure) as caught:
        manager.read_file(ws.workspace_id, file_id, scope)
    assert caught.value.error.code == WorkspaceErrorCode.FILE_TOO_LARGE
    out = adapter.invoke("workspace_read_file", {"workspace_id": ws.workspace_id, "path": "/대용량_로그.csv"}, ctx)
    assert out["status"] == "error" and out["error"]["code"] == "file_too_large"
    assert out["error"]["context"].items() >= {"scope_limited": True, "effect": "not_applied", "retryable": False,
                                               "registered": True, "reason": "file_too_large"}.items()
    assert out["error"].get("retryable") is False


def test_live_delta_d06_a_canvas_artifact_of_the_run_is_verified_by_read_back_not_failed(tmp_path, monkeypatch):
    """HF03 Live Delta D06 (L14, F-LIVE-11): a run that wrote the requested file and also created a Canvas
    artifact ended FAILED (artifact_unverified), because the gate had no byte read-back for a Canvas artifact.
    It is read back through the Canvas store's own visibility-checked contract and hashed against the recorded
    revision hash; a tampered or unknown artifact, or one with no execution scope, still fails closed."""
    from app.canvas.config import load_canvas_settings
    from app.canvas.service import get_canvas_service, reset_canvas_service
    from app.core.auth import ExecutionScope
    from app.runtime.delivery_gate import verify_actual_delivery
    from app.runtime.state import AgentState
    from app.workflow.omni_tools import OmniToolRuntime, extract_written_artifact

    monkeypatch.setenv("AGCORE_CANVAS_ENABLED", "true")
    reset_canvas_service()
    service = get_canvas_service(load_canvas_settings(data_dir=tmp_path / "canvas"), reset=True)
    scope = ExecutionScope(authenticated=True, auth_source="trusted_proxy", tenant_id="t", owner_id="u",
                           service_id="hd2ai-beta", role="user")
    other = ExecutionScope(authenticated=True, auth_source="trusted_proxy", tenant_id="t", owner_id="someone-else",
                           service_id="hd2ai-beta", role="user")
    try:
        artifact, revision, _dup, _meta = service.manager.create(
            scope, title="매출 요약", artifact_type="markdown", content="# 매출 요약\n- 합계 100\n",
            creation_source="tool", actor="ai", actor_id="u")
        tool_result = {"artifact_id": artifact.artifact_id, "revision": revision.revision, "artifact": artifact.model_dump()}

        def verdict(entry, run_scope):
            rt = OmniToolRuntime()
            rt.written_artifacts.append(entry)
            st = AgentState(run_id="r_d06", owner_id="u", tenant_id="t", service_id="hd2ai-beta",
                            status="completed", final_answer="저장했습니다.", execution_scope=run_scope)
            return verify_actual_delivery(st, shared_runtime=rt, backing_store=None)

        entry = extract_written_artifact(tool_result, run_id="r_d06")
        ok = verdict(entry, scope)
        assert ok.status != "failed", ok.reasons
        assert ok.verified_artifacts[0]["kind"] == "canvas_artifact" and ok.verified_artifacts[0]["verified"] is True

        assert verdict({**entry, "sha256": "0" * 64}, scope).reasons == [f"artifact_hash_mismatch:{artifact.artifact_id}"]
        assert verdict(entry, other).reasons[0].startswith(f"artifact_storage_error:{artifact.artifact_id}")
        assert verdict(entry, None).reasons == [f"artifact_unverified:{artifact.artifact_id}"]
        assert verdict({"artifact_id": "art_missing", "run_id": "r_d06"}, scope).status == "failed"
    finally:
        reset_canvas_service()


def test_live_delta_d06_canvas_create_is_described_for_canvas_requests_not_workspace_files():
    """HF03 Live Delta D06 (L14): "save the result as reports/x.md" also produced an unrequested Canvas artifact.
    The tool description no longer offers Canvas for any requested output; it points file saves to Workspace."""
    from app.canvas.tools import CANVAS_TOOL_MANIFEST

    description = next(t for t in CANVAS_TOOL_MANIFEST if t["name"] == "canvas.create_artifact")["description"]
    assert "workspace.create_file" in description and "요청한 결과물만" in description


def test_live_delta_d02_a_browser_binary_is_unreadable_here_not_absent(env):  # noqa: F811
    """HF03 Live Delta D02: in a Local Browser Workspace the browser lists a binary (로고.png) without its
    content. It has no revision, so a read / view_page answered file_not_found and the model said the file
    is missing or broken; the run FAILED. It is the local_browser client_read limit: provider_mismatch,
    final and scope-limited; text files still read normally."""
    from app.workspace.contracts import LocalBrowserEntry
    from app.workspace.manager import WorkspaceErrorCode, WorkspaceFailure
    from app.workspace.tools import ToolInvocationContext, WorkspaceToolAdapter
    from tests.test_r2_workspace_am01_folder import _by_rel

    manager, scope = env["manager"], env["scope"]
    workspace = manager.create_local_browser_workspace(
        scope, "QA", client_handle_id="h-d02",
        entries=[LocalBrowserEntry(path="회의록.md", text="# 회의록\n검증 코드: LBW-7731\n"),
                 LocalBrowserEntry(path="로고.png", size_bytes=1234)],
    )
    rows = _by_rel(env, workspace.workspace_id)
    adapter = WorkspaceToolAdapter(manager, None, None, settings=env["settings"])
    ctx = ToolInvocationContext(scope=scope)
    ok = adapter.invoke("workspace_read_file", {"workspace_id": workspace.workspace_id, "path": "회의록.md"}, ctx)
    assert ok.get("status") != "error" and "LBW-7731" in json.dumps(ok, ensure_ascii=False)

    with pytest.raises(WorkspaceFailure) as caught:
        manager.read_file(workspace.workspace_id, rows["로고.png"].file_id, scope)
    assert caught.value.error.code == WorkspaceErrorCode.PROVIDER_MISMATCH
    for tool in ("workspace_read_file", "workspace_view_page"):
        out = adapter.invoke(tool, {"workspace_id": workspace.workspace_id, "path": "/로고.png"}, ctx)
        assert out["status"] == "error" and out["error"]["code"] == "provider_mismatch", tool
        assert out["error"]["context"].items() >= {
            "scope_limited": True, "effect": "not_applied", "retryable": False, "client_read_required": True,
            "reason": "content_not_captured", "registered": True}.items(), tool
        assert "Do not say it does not exist" in out["error"]["message"]
    # a path that is really absent keeps file_not_found
    out = adapter.invoke("workspace_read_file", {"workspace_id": workspace.workspace_id, "path": "없음.png"}, ctx)
    assert out["error"]["code"] == "file_not_found"


def test_live_delta_d02_a_write_to_a_read_only_browser_folder_is_a_known_refusal(env):  # noqa: F811
    """HF03 Live Delta D02: create_file on a Local Browser Workspace (read-only) reached the model as
    side_effect_outcome_unconfirmed, and the model then asked to create a directory. The read-only refusal
    happens before any write: it carries effect=not_applied / stage=preflight, so the runtime reports it as
    read_only_workspace with its reason."""
    import asyncio

    from app.workspace.contracts import LocalBrowserEntry
    from app.workspace.tools import ToolInvocationContext, WorkspaceToolAdapter

    manager, scope = env["manager"], env["scope"]
    workspace = manager.create_local_browser_workspace(
        scope, "QA", client_handle_id="h-d02w", entries=[LocalBrowserEntry(path="notes/a.txt", text="x")])
    adapter = WorkspaceToolAdapter(manager, None, None, settings=env["settings"])
    for tool, args in (("workspace_create_file", {"path": "notes/메모.txt", "content": "테스트"}),
                       ("workspace_create_directory", {"path": "notes2"})):
        out = adapter.invoke(tool, {"workspace_id": workspace.workspace_id, **args}, ToolInvocationContext(scope=scope))
        assert out["status"] == "error" and out["error"]["code"] == "read_only_workspace", tool
        assert out["error"]["context"].items() >= {"effect": "not_applied", "stage": "preflight",
                                                   "storage_provider": "local_browser"}.items(), tool
        assert "read-only" in out["error"]["message"]
    assert [row.name for row in manager.list_files(workspace.workspace_id, scope, recursive=True)
            if row.name in ("메모.txt", "notes2")] == []


def test_live_delta_d03_the_dispatcher_payload_of_a_scope_limited_read_makes_the_run_partial():
    """HF03 Live Delta D03 / D02: live runs whose only failure was a final scope-limited read refusal still
    ended FAILED (tool_failed_unrecovered). The gate read only a nested {"error": {"context": ...}} form; the
    dispatcher sends {"error": true, "code", "message", "retryable", "context"} (top-level context)."""
    import json

    from tests.test_b01_s02_u26_gate1_locator_recovery import _t

    dispatched = json.dumps({"error": True, "code": "provider_mismatch", "message": "binary not captured",
                             "retryable": False, "context": {"scope_limited": True, "effect": "not_applied",
                                                             "retryable": False, "client_read_required": True}})
    from app.workspace.tools import READ_TOOLS

    assert "workspace_view_page" in READ_TOOLS  # the live registry marks view_page read-only like read_file
    a2 = _t("workspace.read_file", "file_too_large", call="c1", workspace_id="w", path="/접근_로그.csv")
    v = _r06_gate([a2], {"c1": dispatched})
    assert (v.status, v.partial, v.outcome) == ("completed", True, "scope_incomplete")
    plain = json.dumps({"error": True, "code": "file_not_found", "message": "nope", "retryable": False})
    assert _r06_gate([a2], {"c1": plain}).outcome == "tool_failed_unrecovered"         # no claim, still failed
    payload = json.loads(dispatched)
    payload["context"]["retryable"] = True
    retry = json.dumps(payload)
    assert _r06_gate([a2], {"c1": retry}).outcome == "tool_failed_unrecovered"         # only a final refusal
    w = _t("workspace.create_file", "provider_mismatch", call="c1", workspace_id="w", path="/x.md")
    assert _r06_gate([w], {"c1": dispatched}).status == "failed"                       # never a write
