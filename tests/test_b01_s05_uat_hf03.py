"""WO-B01-S05-UAT-HF03 targeted tests (each fails on QA5 e2e011c and passes on HF03).

WP-A: Runtime catalogue / command SSoT (U03/U11/H01/H06).
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from app.core.auth import ExecutionScope
from app.workspace.runtime import get_runtime as get_workspace_runtime


# --------------------------------------------------------------------------- WP-A: U11 provider URL


def _store(tmp_path, data=None):
    from app.tools.policy import ToolPolicyStore

    path = tmp_path / "tool_policy.json"
    if data is not None:
        path.write_text(json.dumps(data), encoding="utf-8")
    return ToolPolicyStore(path=path)


def test_u11_managed_agtools_provider_follows_the_deployment_address(tmp_path, monkeypatch):
    """QA5 desktop: AGTools runs on its own port but the stored provider kept :8006, so every manifest
    sync failed and no AGTools tool (document.*, web.*, office.*, docx.*) was ever registered."""
    from app.tools import policy as policy_module

    monkeypatch.setenv("AGCORE_AGTOOLS_URL", "http://127.0.0.1:8781/api/v1")
    store = _store(tmp_path)
    prov = store.load()["providers"]["agtools"]
    assert prov["base_url"] == "http://127.0.0.1:8006"  # first-boot managed default
    assert policy_module.resolve_managed_provider_url("agtools", prov) is True
    assert prov["base_url"] == "http://127.0.0.1:8781" and prov["base_url_source"] == "deployment"
    # an administrator's address is never replaced
    admin = {"kind": "http", "base_url": "http://127.0.0.1:9100", "base_url_source": "admin"}
    assert policy_module.resolve_managed_provider_url("agtools", admin) is False and admin["base_url"] == "http://127.0.0.1:9100"
    # a non-default address stored before HF03 (no marker) is also kept
    legacy = {"kind": "http", "base_url": "http://127.0.0.1:9200"}
    assert policy_module.resolve_managed_provider_url("agtools", legacy) is False and legacy["base_url"] == "http://127.0.0.1:9200"
    # only loopback addresses are accepted from the environment (SSRF contract unchanged)
    monkeypatch.setenv("AGCORE_AGTOOLS_URL", "http://10.0.0.5:8781/api/v1")
    fresh = {"kind": "http", "base_url": "http://127.0.0.1:8006"}
    assert policy_module.resolve_managed_provider_url("agtools", fresh) is False


async def test_u11_manifest_sync_registers_agtools_tools_at_the_deployment_address(tmp_path, monkeypatch):
    from app.tools import dynamic_discovery
    from app.workflow.registry import UnifiedToolRegistry

    monkeypatch.setenv("AGCORE_AGTOOLS_URL", "http://127.0.0.1:8781/api/v1")
    monkeypatch.setattr("app.config.settings.AGTOOLS_ENABLED", True)
    monkeypatch.setattr("app.config.settings.AGTOOLS_TOKEN", "t" * 40)
    seen = {}

    async def fake_sync(self, *, manifest_path, manifest_group, headers):
        seen["url"] = self.agtools_base_url
        return []

    monkeypatch.setattr(dynamic_discovery.DynamicCapabilityDiscovery, "sync_agtools_from_http", fake_sync)
    monkeypatch.setattr("app.tools.policy.auth_headers", lambda *a, **k: {})
    store = _store(tmp_path)
    prov = await store.sync_provider("agtools", UnifiedToolRegistry())
    assert seen["url"] == "http://127.0.0.1:8781"  # QA5: http://127.0.0.1:8006 (connection refused)
    assert prov["last_sync_ok"] is True
    assert store.load()["providers"]["agtools"]["base_url"] == "http://127.0.0.1:8781"


def test_u11_policy_v4_adds_manifest_tools_to_the_managed_full_profile_only(tmp_path):
    from app.tools.policy import POLICY_MIGRATION_VERSION

    assert POLICY_MIGRATION_VERSION == 4
    base = {"schema": 1, "providers": {}, "migration_version": 3, "profiles": {
        "admin-full": {"tools": ["document.search", "web.search"], "disabled_tools": ["docx.from_markdown"]},
        "public-safe": {"tools": ["document.search"]},
        "mine": {"custom": True, "tools": ["web.search"]},
    }, "service_bindings": {}}
    store = _store(tmp_path, base)
    profiles = store.load()["profiles"]
    assert {"web.fetch", "docx.to_markdown"} <= set(profiles["admin-full"]["tools"])
    assert "docx.from_markdown" not in profiles["admin-full"]["tools"]  # explicit user removal kept
    assert profiles["public-safe"]["tools"] == ["document.search"]  # no expansion of other profiles
    assert profiles["mine"]["tools"] == ["web.search"]
    # idempotent: a later removal is never re-added
    data = store.load()
    data["profiles"]["admin-full"]["tools"].remove("web.fetch")
    store.save(data)
    assert "web.fetch" not in _store(tmp_path).load()["profiles"]["admin-full"]["tools"]


# --------------------------------------------------------------------------- WP-A: /commands catalogue


def _catalogue_env(monkeypatch, tmp_path, label, profile_tools):
    from app.library.scoped import get_scoped_catalog
    from app.tools.policy import ToolPolicyStore
    from app.workflow.authorization import RuleEnforcer
    from app.workflow.hooks import HookRegistry
    from app.workflow.ledger import ExecutionLedger
    from app.workflow.omni import OmniRuntimeBridge
    from app.workflow.registry import UnifiedToolRegistry, register_native_builtins
    from app.workflow.safety import ApprovalAuthority
    from app.workflow.skills import SkillsEngine
    from app.workspace.tools import install_workspace_tools

    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "*")
    manager = get_workspace_runtime().manager
    alice = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    ws_id = manager.create_workspace(alice, f"hf03-{label}").workspace_id
    store = ToolPolicyStore(path=tmp_path / "policy.json")
    data = store.load()
    data["profiles"]["p"] = {"id": "p", "tools": profile_tools}
    data["service_bindings"] = {"hd2ai-beta": "p"}
    store.save(data)
    monkeypatch.setattr("app.tools.policy.tool_policy", store)
    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    install_workspace_tools(reg)
    service = SimpleNamespace(tool_policy=store, office_availability=lambda: {}, runtime=SimpleNamespace(
        registry=reg, mcp=None, hooks=HookRegistry(), skills=SkillsEngine(register_builtins=False),
        rules=RuleEnforcer({}), office=None,
        approvals=ApprovalAuthority(f"hf03-{label}", default_ttl_seconds=300), execution_ledger=ExecutionLedger()))
    bridge = OmniRuntimeBridge(service)
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)
    get_scoped_catalog()._cache.clear()
    return ws_id


async def _get(path, params=None, headers=True):
    from app.main import app
    from tests.test_r35_fix002_a2_http_gate import _auth_headers

    h = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta") if headers else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        return await client.get(path, params=params or {}, headers=h)


async def test_h06_commands_report_the_runtime_catalogue_with_reasons_and_no_schemas(monkeypatch, tmp_path):
    ws_id = _catalogue_env(monkeypatch, tmp_path, "cat", [
        "math.calculate", "system.get_datetime", "workspace_read_file", "web.search", "document.read_section", "canvas.create"])
    general = (await _get("/api/v1/commands")).json()
    tools = {item["name"]: item for item in general["catalogue"]}
    assert tools["math.calculate"]["available"] is True
    # the profile's legacy spelling is the same runtime tool; without a Workspace it is unavailable, with a reason
    assert tools["workspace.read_file"]["available"] is False
    assert tools["workspace.read_file"]["reason_code"] == "workspace_context_required"
    # named by the profile but no provider registered it: reported, never shown as runnable
    assert tools["web.search"]["reason_code"] == "not_registered" and not tools["web.search"]["available"]
    assert tools["document.read_section"]["reason_code"] == "not_registered"
    assert tools["canvas.create"]["reason_code"] == "feature_disabled"
    # registered but outside the profile
    assert tools["workspace.delete_file"]["available"] is False
    assert all("input_schema" not in item for item in general["catalogue"])
    assert general["catalogue_scope"]["basis"] == "runtime"
    # availability of commands follows the same runtime catalogue (QA5: raw profile list)
    commands = {c["command"]: c for c in general["commands"]}
    assert not commands["/web"]["available"]
    assert "/skills" in commands and "/workflows" in commands
    assert commands["/skills"]["handler"] == {"kind": "selection", "target": "skills"}

    bound = (await _get("/api/v1/commands", {"workspace_id": ws_id})).json()
    btools = {item["name"]: item for item in bound["catalogue"]}
    assert btools["workspace.read_file"]["available"] is True
    assert set(bound["allowed_tools"]) == {n for n, i in btools.items() if i["available"]}
    assert bound["catalogue_scope"]["workspace_bound"] is True


async def test_h06_raw_agent_inventory_requires_authentication(monkeypatch, tmp_path):
    _catalogue_env(monkeypatch, tmp_path, "auth", ["math.calculate"])
    assert (await _get("/api/v1/agent/agents", headers=False)).status_code in (401, 403)  # QA5: 200
    ok = await _get("/api/v1/agent/agents")
    assert ok.status_code == 200 and ok.json()["agents"][0]["inventory"] == "registered"


# --------------------------------------------------------------------------- WP-B: U01/U04/U05


async def test_u01_general_conversation_lists_global_library_workflows(monkeypatch, tmp_path):
    from app.api import workflows_library

    _catalogue_env(monkeypatch, tmp_path, "glob", ["math.calculate"])
    monkeypatch.setattr(workflows_library, "library_workflows", lambda: [
        {"id": "g-wf", "source": "library", "definition": {"name": "G", "workspace_required": True},
         "checksum": "c", "validation": {"errors": [], "warnings": []}}])
    payload = (await _get("/api/v1/commands")).json()
    assert [(w["id"], w["source"], w["workspace_required"]) for w in payload["dynamic"]["workflows"]] == [("g-wf", "library", True)]
    assert payload["dynamic"]["errors"] == {}


async def test_u05_a_listing_failure_is_reported_not_returned_as_an_empty_list(monkeypatch, tmp_path):
    from app.api import workflows_library

    _catalogue_env(monkeypatch, tmp_path, "err", ["math.calculate"])

    def boom():
        raise RuntimeError("library unavailable")

    monkeypatch.setattr(workflows_library, "library_workflows", boom)
    payload = (await _get("/api/v1/commands")).json()
    assert payload["dynamic"]["workflows"] == []
    assert payload["dynamic"]["errors"] == {"workflows": "catalogue_unavailable"}  # QA5: silently empty
