"""WO-B01-S05-UAT-HF02 · Native I/O, Managed Write, Adaptive Activation & Policy Migration tests."""
from __future__ import annotations

import asyncio
import json
import threading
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
from app.workspace.rootfs import (
    RootPolicyError,
    _bounded_resolve_lenient,
    abounded_stat_probe,
    bounded_stat_probe,
    classify_windows_path,
)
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


def test_abounded_stat_probe_does_not_block_async_event_loop(monkeypatch, tmp_path):
    def slow_lstat(_path):
        time.sleep(0.25)
        raise FileNotFoundError("never")

    monkeypatch.setattr("app.workspace.rootfs.os.lstat", slow_lstat)
    ticks = 0

    async def _run():
        nonlocal ticks
        async def _ticker():
            nonlocal ticks
            for _ in range(4):
                await asyncio.sleep(0.01)
                ticks += 1

        ticker_task = asyncio.create_task(_ticker())
        with pytest.raises(RootPolicyError) as exc:
            await abounded_stat_probe(tmp_path / "async_hung_share", timeout_seconds=0.08)
        assert exc.value.code == "root_probe_timeout"
        await ticker_task

    asyncio.run(_run())
    assert ticks >= 2


def test_bounded_probe_rejects_when_pending_cap_saturated(monkeypatch, tmp_path):
    monkeypatch.setattr("app.workspace.rootfs._PROBE_SEMAPHORE", threading.BoundedSemaphore(0))
    with pytest.raises(RootPolicyError) as exc:
        bounded_stat_probe(tmp_path / "saturated_share", timeout_seconds=0.05)
    assert exc.value.code == "root_probe_busy"


def test_bounded_resolve_lenient_times_out_on_hanging_unc(monkeypatch):
    def slow_resolve(_path):
        time.sleep(0.3)
        return Path(_path)

    monkeypatch.setattr("app.workspace.rootfs._resolve_lenient", slow_resolve)
    with pytest.raises(RootPolicyError) as exc:
        _bounded_resolve_lenient(r"\\dead-server\share\dir", timeout_seconds=0.05)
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


# --- CLOSE-02: Parity, Diagnostics, Hello->Yay Skill E2E & Enterprise Write Approval ---

def test_close02_workspace_capability_parity_and_constraint_diagnostics():
    from app.runtime.langgraph_r1 import _constraint_termination_message
    from app.workspace.tools import install_workspace_tools

    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    install_workspace_tools(reg)

    rt_no_ws = OmniToolRuntime(registry=reg, workspace_id=None, service_id="hd2ai-beta", caller_permission="write")
    rt_ws = OmniToolRuntime(registry=reg, workspace_id="ws-demo-1", service_id="hd2ai-beta", caller_permission="write")

    cat_no_ws = {t["function"]["name"]: t for t in rt_no_ws.definitions()}
    cat_ws = {t["function"]["name"]: t for t in rt_ws.definitions()}

    # Common tools identical across Non-workspace and Workspace
    for common in ("math.calculate", "system.delegate", "system.echo", "system.evidence_restore", "system.get_datetime", "system.task_plan_update"):
        assert common in cat_no_ws and common in cat_ws

    # Workspace-only tools absent in Non-workspace, present in Workspace without exposing workspace_id to LLM
    for authoring in ("project.memory_save", "project.skill_draft_save", "project.workflow_draft_save"):
        assert authoring not in cat_no_ws
        assert authoring in cat_ws
        props = cat_ws[authoring]["function"]["parameters"]["properties"]
        assert "workspace_id" not in props
        assert rt_ws.policy_for(authoring).approval_required is True

    # All workspace write/destructive tools require Enterprise approval
    for wtool in ("workspace.create_file", "workspace.create_directory", "workspace.patch_file", "workspace.move_file", "workspace.delete_file"):
        assert rt_ws.policy_for(wtool).approval_required is True
    # Read-only workspace tools do NOT require approval
    for rtool in ("workspace.read_file", "workspace.list_files", "workspace.find_files"):
        assert rt_ws.policy_for(rtool).approval_required is False

    # Constraint termination messages map to accurate Korean diagnostics
    assert "권한" in _constraint_termination_message("permission_denied")
    assert "승인" in _constraint_termination_message("approval_required")
    assert "제한 시간" in _constraint_termination_message("run_timeout")
    assert "토큰 예산" in _constraint_termination_message("token_budget_exhausted")
    assert "Workspace" in _constraint_termination_message("workspace_required")


@pytest.mark.asyncio
async def test_close02_hello_yay_skill_authoring_e2e_with_approval_activation_and_restart(monkeypatch, tmp_path):
    import httpx
    from types import SimpleNamespace
    from app.main import app
    from app.workflow.authorization import RuleEnforcer
    from app.workflow.ledger import ExecutionLedger
    from app.workflow.safety import ApprovalAuthority
    from app.workflow.hooks import HookRegistry
    from app.workflow.omni import OmniRuntimeBridge
    from app.workspace.tools import install_workspace_tools
    from tests.test_b01_s04_control import _auth_headers, _install_gateway, _ScriptedGatewayClient, _wait_for_status, call, reply

    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "*")
    manager = get_workspace_runtime().manager
    alice = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    ws_id = manager.create_workspace(alice, "close02-hello-yay").workspace_id
    project = ProjectCustomizations(lambda: manager)
    monkeypatch.setattr("app.library.managed_authoring.get_project_customizations", lambda: project)
    monkeypatch.setattr("app.library.project.get_project_customizations", lambda: project)

    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    install_workspace_tools(reg)
    service = SimpleNamespace(
        tool_policy=None,
        office_availability=lambda: {},
        runtime=SimpleNamespace(
            registry=reg, mcp=None, hooks=HookRegistry(), skills=None, rules=RuleEnforcer({}),
            office=None, approvals=ApprovalAuthority("close02-fixture-secret", default_ttl_seconds=300),
            execution_ledger=ExecutionLedger(),
        ),
    )
    bridge = OmniRuntimeBridge(service)
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)

    skill_md = "---\nname: hello-yay\nversion: 1.0.0\ndescription: Respond Yay! to Hello!\n---\nWhen the user says Hello!, respond exactly Yay!.\n"
    gateway = _ScriptedGatewayClient([
        reply(call("call_skill_1", "project.skill_draft_save", skill_id="hello-yay", text=skill_md)),
        reply(content="hello-yay Skill 초안(Draft)을 저장했습니다. 활성화는 Skill Manager에서 진행해 주세요."),
    ])
    _install_gateway(monkeypatch, gateway)

    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        # Run A: Request Hello! -> Yay! skill creation -> MUST pause for approval before writing!
        started = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "Hello!라고 입력하면 Yay!라고 응답하는 Skill을 만들어 줘.",
            "workspace_id": ws_id,
            "conversation_id": "conv-hello-yay-a",
        })
        assert started.status_code == 202, started.text
        run_id = started.json()["run_id"]
        paused = await _wait_for_status(client, run_id, headers, {"awaiting_approval", "completed", "failed"})
        assert paused["status"] == "awaiting_approval", paused

        # Zero write executed before approval
        skill_rel = ".agcore/skills/hello-yay/SKILL.md"
        assert project.read(ws_id, alice, skill_rel) is None

        # Verify authoritative REST snapshot returns pending_approval (Refresh/Reconnect contract)
        pa = paused.get("pending_approval")
        assert pa is not None
        assert pa["operation"] == "save_skill_draft"
        assert pa["target_path"] == "hello-yay"
        assert pa["workspace_id"] == ws_id
        assert "hello-yay" in (pa.get("preview_summary") or "")
        assert "Yay!" in (pa.get("preview_diff") or "")

        # Approve exact bound write
        approved = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
            "decision": "approve",
            "expected_approval_id": pa["approval_id"],
            "expected_args_hash": pa["args_hash"],
        })
        assert approved.status_code == 200, approved.text
        done = await _wait_for_status(client, run_id, headers, {"completed", "partial", "failed"})
        assert done["status"] == "completed", done

        # Draft exists on disk and remains INACTIVE until separate user activation
        saved_doc = project.read(ws_id, alice, skill_rel)
        assert saved_doc is not None and "Yay!" in saved_doc["text"]
        assert project.item_enabled(ws_id, alice, "skills", "hello-yay", {"SKILL.md": saved_doc["text"]}) is False

        # Action B: Separate explicit user activation (stale hash rejected, exact content hash activates)
        with pytest.raises(Exception):
            project.set_item_enabled(ws_id, alice, "skills", "hello-yay", enabled=True, expected_content_hash="stale-hash")
        project.set_item_enabled(ws_id, alice, "skills", "hello-yay", enabled=True, expected_content_hash=saved_doc["content_hash"])

        # Run C (Simulated restart via fresh ProjectCustomizations instance): active skill persists & loads
        fresh_project = ProjectCustomizations(lambda: manager)
        reloaded_doc = fresh_project.read(ws_id, alice, skill_rel)
        assert reloaded_doc is not None and "Yay!" in reloaded_doc["text"]
        assert fresh_project.item_enabled(ws_id, alice, "skills", "hello-yay", {"SKILL.md": reloaded_doc["text"]}) is True


@pytest.mark.asyncio
async def test_close02_enterprise_write_approval_reject_blocks_write(monkeypatch):
    import httpx
    from types import SimpleNamespace
    from app.main import app
    from app.workflow.authorization import RuleEnforcer
    from app.workflow.ledger import ExecutionLedger
    from app.workflow.safety import ApprovalAuthority
    from app.workflow.hooks import HookRegistry
    from app.workflow.omni import OmniRuntimeBridge
    from app.workspace.tools import install_workspace_tools
    from tests.test_b01_s04_control import _auth_headers, _install_gateway, _ScriptedGatewayClient, _wait_for_status, call, reply

    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "*")
    manager = get_workspace_runtime().manager
    alice = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    ws_id = manager.create_workspace(alice, "close02-reject-ws").workspace_id

    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    install_workspace_tools(reg)
    service = SimpleNamespace(
        tool_policy=None,
        office_availability=lambda: {},
        runtime=SimpleNamespace(
            registry=reg, mcp=None, hooks=HookRegistry(), skills=None, rules=RuleEnforcer({}),
            office=None, approvals=ApprovalAuthority("close02-reject-secret", default_ttl_seconds=300),
            execution_ledger=ExecutionLedger(),
        ),
    )
    bridge = OmniRuntimeBridge(service)
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)

    gateway = _ScriptedGatewayClient([
        reply(call("call_wf_1", "workspace.create_file", path="blocked.md", content="should not be written")),
    ])
    _install_gateway(monkeypatch, gateway)

    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "blocked.md 파일을 만들어 줘.",
            "workspace_id": ws_id,
            "conversation_id": "conv-reject-1",
        })
        assert started.status_code == 202
        run_id = started.json()["run_id"]
        paused = await _wait_for_status(client, run_id, headers, {"awaiting_approval", "completed", "failed"})
        assert paused["status"] == "awaiting_approval", paused
        pa = paused["pending_approval"]
        assert pa["operation"] == "create_file" and pa["target_path"] == "blocked.md"

        denied = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
            "decision": "deny",
            "expected_approval_id": pa["approval_id"],
            "expected_args_hash": pa["args_hash"],
        })
        assert denied.status_code == 200
        final = await _wait_for_status(client, run_id, headers, {"completed", "failed", "cancelled"})
        assert final["status"] in {"failed", "cancelled"}
        # Zero files written on disk!
        assert not any(f.name == "blocked.md" for f in manager.list_files(ws_id, alice, recursive=True))


@pytest.mark.asyncio
async def test_fix06_recoverable_tool_arg_error_recovers_and_identical_repeat_stops(monkeypatch):
    import httpx
    from types import SimpleNamespace
    from app.main import app
    from app.runtime.policy.constraints import ConstraintSpec
    from app.schemas.gateway import FunctionCall, ToolCall
    from app.workflow.authorization import RuleEnforcer
    from app.workflow.hooks import HookRegistry
    from app.workflow.ledger import ExecutionLedger
    from app.workflow.omni import OmniRuntimeBridge
    from app.workflow.safety import ApprovalAuthority
    from app.workspace.tools import install_workspace_tools
    from tests.test_b01_s04_control import _auth_headers, _install_gateway, _ScriptedGatewayClient, _wait_for_status, call, reply

    assert ConstraintSpec(service_id="hd2ai-beta", owner_id="alice").max_fallback_depth == 3

    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "*")
    manager = get_workspace_runtime().manager
    alice = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    ws_id = manager.create_workspace(alice, "fix06-recovery-ws").workspace_id
    project = ProjectCustomizations(lambda: manager)
    monkeypatch.setattr("app.library.managed_authoring.get_project_customizations", lambda: project)
    monkeypatch.setattr("app.library.project.get_project_customizations", lambda: project)

    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    install_workspace_tools(reg)
    service = SimpleNamespace(
        tool_policy=None,
        office_availability=lambda: {},
        runtime=SimpleNamespace(
            registry=reg, mcp=None, hooks=HookRegistry(), skills=None, rules=RuleEnforcer({}),
            office=None, approvals=ApprovalAuthority("fix06-secret", default_ttl_seconds=300),
            execution_ledger=ExecutionLedger(),
        ),
    )
    bridge = OmniRuntimeBridge(service)
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)

    bad_call = ToolCall(id="call_bad_1", function=FunctionCall(name="project.skill_draft_save", arguments="{malformed_json"))
    good_md = "---\nname: recovered-skill\nversion: 1.0.0\ndescription: Recovered\n---\nRespond Yay!.\n"
    gateway = _ScriptedGatewayClient([
        reply(bad_call),
        reply(call("call_good_2", "project.skill_draft_save", skill_id="recovered-skill", text=good_md)),
        reply(content="인자 교정 후 recovered-skill 초안을 저장했습니다."),
    ])
    _install_gateway(monkeypatch, gateway)

    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "Hello! -> Yay! Skill 만들어 줘.",
            "workspace_id": ws_id,
            "conversation_id": "conv-fix06-recover",
        })
        assert started.status_code == 202
        run_id = started.json()["run_id"]
        # Turn 1 malformed JSON recovers -> Turn 2 corrected args -> pauses in awaiting_approval (NOT TERMINATE!)
        paused = await _wait_for_status(client, run_id, headers, {"awaiting_approval", "completed", "failed"})
        assert paused["status"] == "awaiting_approval", paused
        pa = paused["pending_approval"]
        assert pa["target_path"] == "recovered-skill"

        approved = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
            "decision": "approve",
            "expected_approval_id": pa["approval_id"],
            "expected_args_hash": pa["args_hash"],
        })
        assert approved.status_code == 200
        done = await _wait_for_status(client, run_id, headers, {"completed", "failed"})
        assert done["status"] == "completed", done
        assert project.read(ws_id, alice, ".agcore/skills/recovered-skill/SKILL.md") is not None

        # Identical repeated malformed arguments MUST still be blocked (RETRY_LOOP_PREVENTED -> failed)
        dup_gw = _ScriptedGatewayClient([
            reply(ToolCall(id="dup_1", function=FunctionCall(name="project.skill_draft_save", arguments="{same_bad"))),
            reply(ToolCall(id="dup_2", function=FunctionCall(name="project.skill_draft_save", arguments="{same_bad"))),
        ])
        _install_gateway(monkeypatch, dup_gw)
        started2 = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "Repeat bad args",
            "workspace_id": ws_id,
            "conversation_id": "conv-fix06-loop",
        })
        assert started2.status_code == 202
        loop_res = await _wait_for_status(client, started2.json()["run_id"], headers, {"completed", "failed"})
        assert loop_res["status"] == "failed", loop_res
        assert loop_res["error"]["code"] == "retry_loop_prevented"
