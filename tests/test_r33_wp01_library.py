"""WO-R33 WP-01: AGCore Built-in Library (files in Git, approved overlay, runtime application)."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.library.definitions import validate_item
from app.library.hook_handlers import security_write_guard
from app.library.runtime import LibraryRuntime
from app.library.store import LibraryError, LibraryStore
from app.workflow.hooks import HookEvent, HookRegistry, HookValidationError
from app.workflow.skills import BUILTIN_SKILL_NAMES, SkillsEngine, _python_builtin_packages, builtin_packages

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def store(tmp_path):
    return LibraryStore(root=ROOT / "library", overlay_dir=tmp_path / "overlay")


def test_builtin_skills_come_from_library_files_with_identical_content():
    from_files = {package.manifest.name: package.materialise() for package in builtin_packages()}
    from_code = {package.manifest.name: package.materialise() for package in _python_builtin_packages()}
    assert set(from_files) == set(BUILTIN_SKILL_NAMES)
    for name, loaded in from_files.items():
        assert loaded.instructions == from_code[name].instructions
        assert loaded.references == from_code[name].references
        assert loaded.manifest.model_dump() == from_code[name].manifest.model_dump()


def test_manifest_matches_git_tree_and_every_item_validates(store):
    check = subprocess.run([sys.executable, str(ROOT / "scripts" / "library_manifest.py"), "--check"],
                           capture_output=True, text=True)
    assert check.returncode == 0, check.stderr
    assert store.verify_manifest()["ok"]
    kinds = {item["kind"] for item in store.list_items()}
    assert kinds == {"skills", "rules", "hooks", "workflows", "tools", "mcp"}
    workflows = [item["id"] for item in store.list_items("workflows")]
    assert sorted(workflows) == sorted(["document-analysis", "document-comparison", "workspace-research",
                                        "spreadsheet-analysis", "report-generation", "presentation-generation",
                                        "artifact-verification"])
    for item in store.list_items():
        report = validate_item(item["kind"], item["id"], store.effective_files(item["kind"], item["id"]))
        assert report.ok, (item, report)


def test_library_carries_no_credentials_and_hooks_carry_no_code():
    assert validate_item("mcp", "mcp", {"mcp.json": json.dumps({"servers": [
        {"server_id": "x", "transport": "http", "endpoint": "https://mcp.example", "headers": {"Authorization": "Bearer abcdefghijklmnopqrstuvwx"}}]})}
    ).get("errors")
    assert validate_item("rules", "r", {"r.json": json.dumps({"rules": [{"key": "a", "value": "sk-ant-abcdefghijklmnopqrstu"}]})}).get("errors")
    shell = validate_item("hooks", "h", {"h.json": json.dumps({"hooks": [
        {"hook_id": "x", "events": ["session_start"], "handler": "audit.record", "command": "rm -rf /"}]})})
    assert any("hook_code_not_allowed" in error for error in shell["errors"])
    untrusted = validate_item("hooks", "h", {"h.json": json.dumps({"hooks": [
        {"hook_id": "x", "events": ["session_start"], "handler": "os.system"}]})})
    assert any("untrusted_hook_handler" in error for error in untrusted["errors"])
    bad_cap = validate_item("skills", "s", {"SKILL.md": "---\nname: s1\nversion: 1.0.0\ndescription: d\n"
                                                        "required_capabilities:\n  - workspace.rag.search6. State the date\n---\nbody\n"})
    assert any("invalid_capability_name" in error for error in bad_cap["errors"])
    bad_yaml = validate_item("skills", "s", {"SKILL.md": "---\nname: s\nversion: 1.0.0\ndescription: a: b\n---\nbody\n"})
    assert any("invalid_frontmatter_yaml" in error for error in bad_yaml["errors"])


def test_edit_needs_approval_and_is_reported_as_drift(store):
    files = store.effective_files("skills", "report-generation")
    edited = dict(files)
    edited["SKILL.md"] = files["SKILL.md"].replace("Assemble a sourced report", "Assemble a sourced, dated report")
    draft = store.save_draft("skills", "report-generation", edited, author="po", note="date every report",
                             expected_checksum=store.describe("skills", "report-generation")["checksum"])
    assert draft["status"] == "draft"
    assert store.effective_files("skills", "report-generation") == files  # not live before approval
    with pytest.raises(LibraryError) as exc:
        store.approve("skills", "report-generation", draft["revision"], actor="po")
    assert exc.value.code == "invalid_transition"
    store.submit("skills", "report-generation", draft["revision"], actor="po")
    store.approve("skills", "report-generation", draft["revision"], actor="po")
    assert store.effective_files("skills", "report-generation") == edited
    drift = store.drift()
    assert not drift["in_sync"]
    assert [item["id"] for item in drift["items"]] == ["report-generation"]
    assert drift["items"][0]["drift"] == "production_ahead_of_git"
    bundle = store.export_bundle()
    assert [item["id"] for item in bundle["items"]] == ["report-generation"]
    assert "dated report" in store.diff("skills", "report-generation")["diff"]
    store.revert_to_git("skills", "report-generation", actor="po")
    assert store.effective_files("skills", "report-generation") == files
    assert store.drift()["in_sync"]


def test_stale_edit_is_refused_and_import_only_creates_drafts(store, tmp_path):
    files = store.effective_files("workflows", "workspace-research")
    with pytest.raises(LibraryError) as exc:
        store.save_draft("workflows", "workspace-research", files, author="po", expected_checksum="sha256:stale")
    assert exc.value.code == "edit_conflict"
    result = store.import_bundle({"format": "agcore.library-bundle/1", "items": [
        {"kind": "workflows", "id": "workspace-research", "files": files}]}, author="po")
    assert result["created"] and not result["failed"]
    assert store.describe("workflows", "workspace-research")["source"] == "git"  # still Git until approved


def test_protected_hooks_cannot_be_disabled(store):
    with pytest.raises(LibraryError) as exc:
        store.set_enabled("hooks", "core-hooks", False, actor="po")
    assert exc.value.code == "protected_item_cannot_be_disabled"


def test_runtime_applies_published_edits_without_restart_and_drops_stale_cache(store):
    skills, hooks = SkillsEngine(), HookRegistry()
    runtime = LibraryRuntime(store, skills=skills, hooks=hooks)
    assert "library:core.security.write_guard@before_file_write" in runtime.status()["hooks_registered"]
    assert {rule["key"] for rule in runtime.rules} >= {"verification.max_iterations", "memory.context_budget_tokens"}
    before = skills.load_skill("workspace-research").instructions
    files = dict(store.effective_files("skills", "workspace-research"))
    files["SKILL.md"] = files["SKILL.md"].replace("Answer in one paragraph", "Answer in two short paragraphs")
    draft = store.save_draft("skills", "workspace-research", files, author="po")
    store.submit("skills", "workspace-research", draft["revision"], actor="po")
    store.approve("skills", "workspace-research", draft["revision"], actor="po")
    after = skills.load_skill("workspace-research").instructions  # same version 1.0.0
    assert before != after and "two short paragraphs" in after
    store.set_enabled("skills", "workspace-research", False, actor="po")
    assert "workspace-research" not in [item.name for item in skills.discover_skills()]


def test_write_guard_blocks_protected_paths_through_the_registry(store):
    hooks = HookRegistry()
    LibraryRuntime(store, hooks=hooks)
    ok = asyncio.run(hooks.dispatch(HookEvent.BEFORE_FILE_WRITE, {"path": "reports/a.md"}, granted_permission="admin"))
    assert not ok.blocked
    for path in (".agcore/hooks/x.json", "../etc/passwd", ".git/config", ".agcore/mcp.json"):
        with pytest.raises(HookValidationError):
            asyncio.run(hooks.dispatch(HookEvent.BEFORE_FILE_WRITE, {"path": path}, granted_permission="admin"))
    with pytest.raises(PermissionError):
        security_write_guard({"path": "C:/Windows/x"})
