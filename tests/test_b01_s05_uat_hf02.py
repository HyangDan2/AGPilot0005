"""WO-B01-S05-UAT-HF02 · Native I/O, Managed Write, Adaptive Activation & Policy Migration tests."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app.core.auth import ExecutionScope, current_execution_scope
from app.library.managed_authoring import (
    MANAGED_AUTHORING_TOOL_NAMES,
    project_memory_save,
    project_skill_draft_save,
    project_workflow_draft_save,
)
from app.library.project import ProjectCustomizations
from app.runtime.delegation import enabled as adaptive_enabled
from app.tools.policy import POLICY_MIGRATION_VERSION, ToolPolicyStore
from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
from app.workflow.registry import UnifiedToolRegistry, register_native_builtins
from app.workspace.manager import WorkspaceFailure
from app.workspace.rootfs import RootPolicyError, bounded_stat_probe, classify_windows_path
from app.workspace.runtime import get_runtime as get_workspace_runtime
from app.workspace.tools import ensure_agent_writable_path


# --- WP-0: Windows/UNC Path Classification & Bounded Network Probe ---

def test_windows_and_unc_path_classification():
    assert classify_windows_path(r"C:\Users\alice\docs") == ("drive", r"C:\Users\alice\docs")
    assert classify_windows_path(r"\\fileserver\share\team") == ("unc", r"\\fileserver\share\team")
    assert classify_windows_path(r"\\?\C:\VeryLongPath\file.txt") == ("extended_drive", r"C:\VeryLongPath\file.txt")
    assert classify_windows_path(r"\\?\UNC\fileserver\share\doc") == ("extended_unc", r"\\fileserver\share\doc")
    assert classify_windows_path("/Users/alice/docs") == ("posix", "/Users/alice/docs")


def test_bounded_stat_probe_times_out_on_hanging_network_path(monkeypatch, tmp_path):
    def slow_lstat(_path):
        time.sleep(0.4)
        raise FileNotFoundError("never")

    monkeypatch.setattr("app.workspace.rootfs.os.lstat", slow_lstat)
    with pytest.raises(RootPolicyError) as exc:
        bounded_stat_probe(tmp_path / "hung_share", timeout_seconds=0.05)
    assert exc.value.code == "root_probe_timeout"


# --- WP-1: Raw .agcore Write Block + Managed Authoring Tools ---

def test_raw_agcore_write_blocked_with_managed_authoring_guidance():
    with pytest.raises(WorkspaceFailure) as exc:
        ensure_agent_writable_path(".agcore/skills/my-skill/SKILL.md")
    assert exc.value.error.code.value == "forbidden"
    ctx = exc.value.error.context
    assert ctx["reason"] == "project_authoring_requires_manual_review"
    assert set(MANAGED_AUTHORING_TOOL_NAMES) <= set(ctx["managed_authoring_tools"])


def test_managed_authoring_tools_save_memory_skill_workflow_drafts_and_block_bypass(monkeypatch, tmp_path):
    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "*")
    manager = get_workspace_runtime().manager
    alice = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    bob = ExecutionScope("tenant-b", "bob", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    ws = manager.create_workspace(alice, "hf02-authoring").workspace_id
    project = ProjectCustomizations(lambda: manager)
    monkeypatch.setattr("app.library.managed_authoring.get_project_customizations", lambda: project)

    tok = current_execution_scope.set(alice)
    try:
        # 1. Managed Memory save + read-back
        mem = project_memory_save(ws, title="HF02 pref", body="Use managed authoring for workspace notes.")
        assert mem["saved"] is True and mem["kind"] == "memory"

        # 2. Managed Skill Draft save (always draft=True, active=False)
        skill_md = "---\nname: hf02-draft-skill\nversion: 1.0.0\ndescription: Draft skill\nenabled: true\n---\n# Steps\n1. Verify.\n"
        sk = project_skill_draft_save(ws, "hf02-draft-skill", skill_md)
        assert sk["saved"] is True and sk["draft"] is True and sk["active"] is False
        assert not project.item_enabled(ws, alice, "skills", "hf02-draft-skill", {"SKILL.md": skill_md})

        # 3. Managed Workflow Draft save (always draft=True, strips activation bypass fields)
        wf_def = {
            "id": "hf02-draft-wf", "name": "HF02 Draft WF", "schema": "agcore.workflow/1",
            "version": "1.0.0", "description": "Draft workflow", "enabled": True, "active": True,
            "steps": [{"step_id": "s1", "capability": "math.calculate", "input_bindings": {}}],
        }
        wf = project_workflow_draft_save(ws, "hf02-draft-wf", wf_def)
        assert wf["saved"] is True and wf["draft"] is True and wf["active"] is False
        # Revision conflict check on stale expected_content_hash
        with pytest.raises(OmniToolError):
            project_workflow_draft_save(ws, "hf02-draft-wf", wf_def, expected_content_hash="stale-hash")
    finally:
        current_execution_scope.reset(tok)

    # 4. Cross-tenant write denied
    tok_bob = current_execution_scope.set(bob)
    try:
        with pytest.raises(Exception):
            project_memory_save(ws, title="intrude", body="should fail")
    finally:
        current_execution_scope.reset(tok_bob)

    # 5. Read-only delegated child CANNOT call managed authoring tools
    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    runtime = OmniToolRuntime(registry=reg)
    for name in MANAGED_AUTHORING_TOOL_NAMES:
        spec = reg.get(name)
        assert spec is not None and spec.permission == "write" and spec.side_effect == "write"
        assert runtime.permits_delegated_read(spec) is False


# --- WP-2: Adaptive Default Activation & Versioned 1-Time Policy Migration ---

def test_adaptive_enabled_by_default_and_honors_explicit_disable(monkeypatch):
    monkeypatch.delenv("AGCORE_S05_ADAPTIVE_ENABLED", raising=False)
    assert adaptive_enabled() is True
    for off_val in ("0", "false", "no", "off"):
        monkeypatch.setenv("AGCORE_S05_ADAPTIVE_ENABLED", off_val)
        assert adaptive_enabled() is False


def test_versioned_policy_migration_runs_once_and_respects_manual_disable(tmp_path):
    policy_file = tmp_path / "tool-policy.json"
    # Simulate pre-HF02 persisted policy without system.delegate or managed authoring tools
    legacy = {
        "providers": {},
        "profiles": {
            "admin-full": {
                "id": "admin-full",
                "name": "관리자 전체",
                "tools": ["math.calculate", "workspace_read_file"],
            },
            "custom-ops": {
                "id": "custom-ops",
                "custom": True,
                "tools": ["math.calculate"],
            },
        },
        "service_bindings": {"hd2ai-beta": "admin-full"},
    }
    policy_file.write_text(json.dumps(legacy), encoding="utf-8")

    store = ToolPolicyStore(path=policy_file)
    migrated = store.load()
    assert migrated["migration_version"] == POLICY_MIGRATION_VERSION
    assert "system.delegate" in migrated["profiles"]["admin-full"]["tools"]
    for name in MANAGED_AUTHORING_TOOL_NAMES:
        assert name in migrated["profiles"]["admin-full"]["tools"]
    # Custom profile untouched
    assert migrated["profiles"]["custom-ops"]["tools"] == ["math.calculate"]

    # Operator manually removes system.delegate -> subsequent reload MUST NOT re-add it!
    migrated["profiles"]["admin-full"]["tools"].remove("system.delegate")
    store.save(migrated)
    reloaded = ToolPolicyStore(path=policy_file).load()
    assert "system.delegate" not in reloaded["profiles"]["admin-full"]["tools"]
    assert reloaded["migration_version"] == POLICY_MIGRATION_VERSION
