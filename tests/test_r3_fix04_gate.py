"""WO-R3-PREDEV-FIX-04 — final handoff gate.

One class per corrected defect, each asserting the observable contract (error code, run
status, transport state, handler/hook record):

    FIX-01  Common Tool Approval        — a side-effecting Omni tool never runs unapproved
    FIX-02  MCP Sandbox Confidentiality — no host-wide read bind; credentials/DBs unreadable
    FIX-03  Unified Execution Policy    — legacy tools obey the same rules/hooks/budget
    FIX-04  Scoped Capability Discovery — REST/Planner/Omni catalogues are scope-filtered
    FIX-05  Backend Contract Alignment  — event replay (Last-Event-ID) and approval reject
    R2.1    Knowledge contract          — federated search body + real evidence coverage

Run:  /workspace/.venv-r2canvas/bin/python -m pytest tests/test_r3_fix04_gate.py -v
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Mapping, Optional

import pytest
from tests.conftest import posix_only
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.auth import ExecutionScope
from app.schemas.gateway import FunctionCall, ToolCall
from app.tools.dispatcher import ToolDispatcher
from app.tools.registry import ToolRegistry
from app.workflow import (
    HookDefinition,
    HookEvent,
    HookRegistry,
    MCPServerConfig,
    MCPClientManager,
    PlanStep,
    UnifiedToolRegistry,
    UnifiedToolSpec,
    WorkflowRunRequest,
)
from app.workflow.authorization import RuleEnforcer
from app.workflow.capability_scope import ScopedCapabilityIndex
from app.workflow.events_journal import EventJournal, EventReplayExpired
from app.workflow.isolation import (
    MCPSecurityError,
    SandboxCapability,
    build_sandboxed_argv,
    probe_sandbox,
    sandbox_read_paths,
)
from app.workflow.omni import OmniRuntimeBridge
from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
from app.workflow.safety import ApprovalAuthority, ExecutionContext, approval_args_hash

from tests.test_r3_fix01_hardening import (  # noqa: E402 - shared R3 fixtures
    ctx,
    make_service,
    office,
    runtime_for,
)
from tests.test_r3_fix03_hardening import _FakeMCPClient, _spec  # noqa: E402

REPO_ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------
def _registry_with_handlers(called: List[str], **specs: Any) -> UnifiedToolRegistry:
    registry = UnifiedToolRegistry(bridge_legacy=False)

    async def handler(**kwargs: Any) -> Dict[str, Any]:
        called.append(str(kwargs.get("path") or kwargs.get("query") or "call"))
        return {"ok": True}

    for name, spec in specs.items():
        registry.register(spec, handler=handler)
    return registry


async def _mcp_with_two_tenants() -> tuple:
    registry = UnifiedToolRegistry(bridge_legacy=False)
    client = _FakeMCPClient()
    manager = MCPClientManager(registry, client_factory=lambda _config, _secret: client)
    manager.register_server(MCPServerConfig(
        server_id="mine", command_or_url="https://mcp.example.com/mcp",
        allowed_tools=("lookup",), tool_policies={"lookup": "read_only"}, policy_mode="strict",
        tenant_id="default_tenant", owner_id="default_user",
    ))
    manager.register_server(MCPServerConfig(
        server_id="other", command_or_url="https://mcp.example.com/mcp",
        allowed_tools=("lookup",), tool_policies={"lookup": "read_only"}, policy_mode="strict",
        tenant_id="tenant-b", owner_id="user-9",
    ))
    await manager.discover_tools("mine")
    await manager.discover_tools("other")
    return registry, manager, client


def _api(runtime: Any = None) -> tuple:
    from app.api.workflow import router as workflow_router
    from app.api.workflow import set_workflow_service

    runtime = runtime or runtime_for()
    service = make_service(runtime)
    set_workflow_service(service)
    app = FastAPI()
    app.include_router(workflow_router, prefix="/api/v1")
    return TestClient(app), runtime, service


def _run_body(**overrides: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "query": "휴가 정책 검색",
        "execution_mode": "workflow",
        "capabilities": ["workspace.rag.search"],
        "context": {
            "workspace_id": "ws-1",
            "params": {"workspace.rag.search": {"query": "휴가", "limit": 3}},
        },
    }
    body.update(overrides)
    return body


def _approval_body(path: str = "reports/gated.md") -> Dict[str, Any]:
    return {
        "query": "요약본 저장",
        "execution_mode": "workflow",
        "capabilities": ["workspace.file.write"],
        "context": {
            "workspace_id": "ws-1",
            "params": {"workspace.file.write": {
                "path": path, "content": "approved", "overwrite": True, "approval_required": True,
            }},
        },
    }


def _run_scope() -> ExecutionContext:
    return ctx()


# ======================================================================================
# FIX-01 — Common Tool Approval on the Omni path
# ======================================================================================
class TestFix04CommonToolApproval:
    async def test_a_side_effecting_unified_tool_is_refused_without_approval(self):
        called: List[str] = []
        registry = _registry_with_handlers(
            called, **{"docs.publish": _spec("docs.publish", name="publish", side_effect="write")},
        )
        shared = OmniToolRuntime(registry=registry, context=ctx(), service_id="agcore")
        with pytest.raises(OmniToolError) as excinfo:
            await shared.execute("docs.publish", {"path": "x.md"})
        assert excinfo.value.code == "approval_required"
        assert excinfo.value.context.get("delegation") == "workflow"
        assert called == []

    async def test_a_read_only_unified_tool_still_runs(self):
        called: List[str] = []
        registry = _registry_with_handlers(
            called,
            **{"docs.read": _spec("docs.read", name="read", permission="read", side_effect="read")},
        )
        shared = OmniToolRuntime(registry=registry, context=ctx(), service_id="agcore")
        value = await shared.execute("docs.read", {"path": "x.md"})
        assert value == {"ok": True} and called == ["x.md"]

    async def test_a_rule_can_force_approval_on_a_read_tool(self):
        called: List[str] = []
        registry = _registry_with_handlers(
            called,
            **{"docs.read": _spec("docs.read", name="read", permission="read", side_effect="read")},
        )
        shared = OmniToolRuntime(
            registry=registry, context=ctx(), service_id="agcore",
            rules=RuleEnforcer({"tools.approval_required": ["docs.read"]}),
        )
        assert shared.approval_required("docs.read") is True
        with pytest.raises(OmniToolError) as excinfo:
            await shared.execute("docs.read", {"path": "x.md"})
        assert excinfo.value.code == "approval_required"
        assert called == []

    async def test_a_verified_user_approval_unlocks_exactly_that_call(self):
        called: List[str] = []
        registry = _registry_with_handlers(
            called, **{"docs.publish": _spec("docs.publish", name="publish", side_effect="write")},
        )
        authority = ApprovalAuthority("test-secret-0123456789")
        args = {"path": "x.md"}
        token = authority.issue_user_approval(
            ctx(), approved_by="user-1", approval_id="ap_1", capability="docs.publish",
            args_hash=approval_args_hash(args),
        )
        shared = OmniToolRuntime(
            registry=registry, context=ctx(), service_id="agcore",
            approvals=authority, approval_grants={"docs.publish": token},
        )
        assert await shared.execute("docs.publish", args) == {"ok": True}
        assert called == ["x.md"]

    async def test_an_approval_for_other_arguments_does_not_unlock_the_tool(self):
        called: List[str] = []
        registry = _registry_with_handlers(
            called, **{"docs.publish": _spec("docs.publish", name="publish", side_effect="write")},
        )
        authority = ApprovalAuthority("test-secret-0123456789")
        token = authority.issue_user_approval(
            ctx(), approved_by="user-1", approval_id="ap_1", capability="docs.publish",
            args_hash=approval_args_hash({"path": "a.md"}),
        )
        shared = OmniToolRuntime(
            registry=registry, context=ctx(), service_id="agcore",
            approvals=authority, approval_grants={"docs.publish": token},
        )
        with pytest.raises(OmniToolError) as excinfo:
            await shared.execute("docs.publish", {"path": "b.md"})
        assert excinfo.value.code == "approval_binding_mismatch"
        assert called == []

    async def test_a_token_cannot_be_verified_without_the_approval_authority(self):
        called: List[str] = []
        registry = _registry_with_handlers(
            called, **{"docs.publish": _spec("docs.publish", name="publish", side_effect="write")},
        )
        shared = OmniToolRuntime(
            registry=registry, context=ctx(), service_id="agcore",
            approval_grants={"docs.publish": object()},
        )
        with pytest.raises(OmniToolError) as excinfo:
            await shared.execute("docs.publish", {"path": "x.md"})
        assert excinfo.value.code == "approval_unverifiable"
        assert called == []

    async def test_a_destructive_mcp_tool_is_refused_on_the_omni_path(self):
        registry = UnifiedToolRegistry(bridge_legacy=False)
        client = _FakeMCPClient()
        manager = MCPClientManager(registry, client_factory=lambda _c, _s: client)
        manager.register_server(MCPServerConfig(
            server_id="docs", command_or_url="https://mcp.example.com/mcp",
            allowed_tools=("purge",), tool_policies={"purge": "destructive"}, policy_mode="strict",
            tenant_id="tenant-a", owner_id="user-1",
        ))
        await manager.discover_tools("docs")
        shared = OmniToolRuntime(registry=registry, mcp=manager, context=ctx(), service_id="agcore")
        with pytest.raises(OmniToolError) as excinfo:
            await shared.execute("mcp.docs.purge", {"id": "1"})
        assert excinfo.value.code == "approval_required"
        assert client.calls == []

    async def test_the_dispatcher_reports_the_missing_approval(self):
        called: List[str] = []
        registry = _registry_with_handlers(
            called, **{"docs.publish": _spec("docs.publish", name="publish", side_effect="write")},
        )
        shared = OmniToolRuntime(registry=registry, context=ctx(), service_id="agcore")
        result = await ToolDispatcher().execute_tool_call(
            ToolCall(id="tc1", function=FunctionCall(name="docs.publish", arguments='{"path":"x.md"}')),
            shared=shared,
        )
        assert result.is_error is True
        assert json.loads(result.content)["code"] == "approval_required"
        assert called == []

    async def test_an_approval_required_tool_is_announced_to_the_model(self):
        called: List[str] = []
        registry = _registry_with_handlers(
            called,
            **{
                "docs.publish": _spec("docs.publish", name="publish", side_effect="write"),
                "docs.read": _spec("docs.read", name="read", permission="read", side_effect="read"),
            },
        )
        shared = OmniToolRuntime(registry=registry, context=ctx(), service_id="agcore")
        described = {item["function"]["name"]: item["function"]["description"] for item in shared.definitions()}
        assert "requires human approval" in described["docs.publish"]
        assert "requires human approval" not in described["docs.read"]


# ======================================================================================
# FIX-02 — MCP sandbox confidentiality
# ======================================================================================
class TestFix04SandboxConfidentiality:
    @posix_only
    async def test_bwrap_exposes_only_the_minimal_read_paths(self, monkeypatch):
        from app.workflow import isolation

        monkeypatch.setattr(isolation, "_which", lambda name: f"/usr/bin/{name}" if name == "bwrap" else None)
        capability = SandboxCapability(
            platform="linux", mechanism="bwrap", network_isolation=True,
            filesystem_isolation=True, process_isolation=True,
        )
        argv = build_sandboxed_argv(capability, "/usr/bin/python", ["server.py"], workdir="/tmp/work")
        binds = [
            (argv[i + 1], argv[i + 2]) for i, item in enumerate(argv) if item == "--ro-bind"
        ]
        assert ("/", "/") not in binds, "a host-wide read-only bind leaks every file"
        assert all(source == target for source, target in binds)
        assert any(source == "/usr/bin" for source, _ in binds)
        assert "--bind" in argv and os.path.realpath("/tmp/work") in argv  # /private/tmp on macOS

    async def test_repository_data_is_never_exposed(self):
        from app.workflow.isolation import protected_paths

        data_dir = os.path.join(str(REPO_ROOT), "data")
        assert os.path.realpath(data_dir) in {os.path.realpath(item) for item in protected_paths()}
        with pytest.raises(MCPSecurityError) as excinfo:
            sandbox_read_paths("/usr/bin/python", extra_read=[data_dir])
        assert excinfo.value.code == "mcp_resource_path_forbidden"

    async def test_a_network_only_namespace_does_not_count_as_read_isolation(self, monkeypatch):
        from app.workflow import isolation

        monkeypatch.setattr(isolation, "_which", lambda name: "/usr/bin/unshare" if name == "unshare" else None)
        monkeypatch.setattr(isolation, "_unshare_usable", lambda: True)
        monkeypatch.setattr(isolation.platform, "system", lambda: "Linux")  # the Linux probe path
        capability = probe_sandbox(refresh=True)
        assert capability.mechanism == "unshare"
        assert capability.confines_reads is False
        with pytest.raises(MCPSecurityError) as excinfo:
            build_sandboxed_argv(capability, "/usr/bin/python", ["server.py"], workdir="/tmp/work")
        assert excinfo.value.code == "mcp_sandbox_read_isolation_unavailable"

    def test_production_refuses_the_unsandboxed_opt_in(self, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        with pytest.raises(ValueError) as excinfo:
            MCPServerConfig(
                server_id="stdio", transport="stdio", command_or_url="/usr/bin/python main.py",
                allow_unsandboxed_stdio=True,
            )
        assert "mcp_unsandboxed_stdio_forbidden" in str(excinfo.value)

    async def test_production_refuses_to_spawn_an_unsandboxed_stdio_server(self, monkeypatch):
        from app.config import settings
        from app.workflow.isolation import stdio_allowed_without_sandbox
        from app.workflow.transport import MCPTransportError, StdioMCPClient

        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        monkeypatch.setenv("AGCORE_MCP_STDIO_ALLOW_UNSANDBOXED", "true")
        assert stdio_allowed_without_sandbox(allow_unsandboxed=True) is False
        client = StdioMCPClient("/usr/bin/python main.py", timeout_seconds=5, allow_unsandboxed_stdio=True)
        with pytest.raises(MCPTransportError) as excinfo:
            await client.initialize()
        assert excinfo.value.code in ("mcp_unsandboxed_stdio_forbidden", "mcp_sandbox_unavailable")
        assert client.pid is None

    @posix_only

    def test_the_sandbox_exec_profile_has_no_unrestricted_file_read(self, monkeypatch):
        from app.workflow import isolation

        monkeypatch.setattr(isolation, "_which", lambda name: f"/usr/bin/{name}" if name == "sandbox-exec" else None)
        capability = SandboxCapability(
            platform="darwin", mechanism="sandbox-exec", network_isolation=True,
            filesystem_isolation=True,
        )
        argv = build_sandboxed_argv(capability, "/usr/bin/python3", ["server.py"], workdir="/tmp/work")
        profile = argv[2]
        assert "(allow file-read*)" not in profile
        assert '(allow file-read* (subpath "/usr/bin"))' in profile


# ======================================================================================
# FIX-03 — one execution policy for legacy and unified tools
# ======================================================================================
def _legacy_registry(called: List[str]) -> ToolRegistry:
    registry = ToolRegistry()

    async def handler(**kwargs: Any) -> Dict[str, Any]:
        called.append(str(kwargs.get("path") or "call"))
        return {"ok": True}

    registry.register(
        name="workspace_list_files", description="list", parameters={"type": "object", "properties": {}},
        handler=handler, is_read_only=True,
    )
    return registry


class TestFix04UnifiedExecutionPolicy:
    async def test_common_rules_refuse_a_legacy_tool(self):
        called: List[str] = []
        legacy = _legacy_registry(called)
        shared = OmniToolRuntime(
            registry=None, context=ctx(), service_id="agcore",
            rules=RuleEnforcer({"tools.deny": ["workspace_list_files"]}),
        )
        dispatcher = ToolDispatcher(tool_registry=legacy)
        result = await dispatcher.execute_tool_call(
            ToolCall(id="tc1", function=FunctionCall(name="workspace_list_files", arguments="{}")),
            shared=shared,
        )
        assert result.is_error is True
        assert json.loads(result.content)["code"] == "rule_tool_denied"
        assert called == []

    async def test_common_hooks_fire_around_a_legacy_tool(self):
        called: List[str] = []
        seen: List[str] = []
        legacy = _legacy_registry(called)
        hooks = HookRegistry()
        hooks.register(HookDefinition(
            hook_id="pre", event=HookEvent.BEFORE_TOOL_CALL,
            handler=lambda payload: seen.append("pre:" + str(payload.get("tool_name"))),
        ))
        hooks.register(HookDefinition(
            hook_id="post", event=HookEvent.AFTER_TOOL_CALL,
            handler=lambda payload: seen.append("post:" + str(payload.get("tool_name"))),
        ))
        shared = OmniToolRuntime(registry=None, hooks=hooks, context=ctx(), service_id="agcore")
        dispatcher = ToolDispatcher(tool_registry=legacy)
        result = await dispatcher.execute_tool_call(
            ToolCall(id="tc1", function=FunctionCall(name="workspace_list_files", arguments="{}")),
            shared=shared,
        )
        assert result.is_error is False, result.content
        assert seen == ["pre:workspace_list_files", "post:workspace_list_files"]

    async def test_the_tool_budget_is_shared_across_both_paths(self):
        called: List[str] = []
        legacy = _legacy_registry(called)
        unified = _registry_with_handlers(
            called, **{"docs.read": _spec("docs.read", name="read", permission="read", side_effect="read")},
        )
        shared = OmniToolRuntime(
            registry=unified, context=ctx(), service_id="agcore",
            rules=RuleEnforcer({"limits.max_tool_calls": 1}),
        )
        dispatcher = ToolDispatcher(tool_registry=legacy)
        first = await dispatcher.execute_tool_call(
            ToolCall(id="tc1", function=FunctionCall(name="workspace_list_files", arguments="{}")),
            shared=shared,
        )
        assert first.is_error is False
        second = await dispatcher.execute_tool_call(
            ToolCall(id="tc2", function=FunctionCall(name="docs.read", arguments='{"path":"x.md"}')),
            shared=shared,
        )
        assert second.is_error is True
        assert json.loads(second.content)["code"] in ("tool_budget_exceeded", "rule_tool_budget_exceeded")

    async def test_a_rule_forced_approval_needs_the_r2_run_grant_for_a_legacy_tool(self):
        from app.core.auth import current_run_approvals

        called: List[str] = []
        legacy = _legacy_registry(called)
        shared = OmniToolRuntime(
            registry=None, context=ctx(), service_id="agcore",
            rules=RuleEnforcer({"tools.approval_required": ["workspace_list_files"]}),
        )
        dispatcher = ToolDispatcher(tool_registry=legacy)
        blocked = await dispatcher.execute_tool_call(
            ToolCall(id="tc1", function=FunctionCall(name="workspace_list_files", arguments="{}")),
            shared=shared,
        )
        assert blocked.is_error is True
        assert json.loads(blocked.content)["code"] == "approval_required"
        token = current_run_approvals.set(frozenset({"workspace_list_files"}))
        try:
            allowed = await dispatcher.execute_tool_call(
                ToolCall(id="tc2", function=FunctionCall(name="workspace_list_files", arguments="{}")),
                shared=shared,
            )
        finally:
            current_run_approvals.reset(token)
        assert allowed.is_error is False
        assert called == ["call"]


# ======================================================================================
# FIX-04 — scoped capability discovery
# ======================================================================================
class TestFix04ScopedCapabilityDiscovery:
    async def test_the_catalogue_hides_another_tenants_server(self):
        registry, manager, _client = await _mcp_with_two_tenants()
        runtime = runtime_for(registry=registry, mcp=manager)
        index = ScopedCapabilityIndex(registry=registry, mcp=manager, office=runtime.office)
        mine = index.permitted_capabilities(ctx(tenant_id="default_tenant", owner_id="default_user"))
        other = index.permitted_capabilities(ctx(tenant_id="tenant-b", owner_id="user-9"))
        assert "mcp.mine.lookup" in mine and "mcp.other.lookup" not in mine
        assert "mcp.other.lookup" in other and "mcp.mine.lookup" not in other

    async def test_an_admin_role_widens_only_the_owner_dimension(self):
        registry, manager, _client = await _mcp_with_two_tenants()
        index = ScopedCapabilityIndex(registry=registry, mcp=manager)
        admin = ExecutionScope(
            tenant_id="default_tenant", owner_id="someone-else", service_id="agcore-test",
            role="admin", authenticated=True, auth_source="dev_local",
            allowed_tenants=frozenset({"default_tenant"}), allowed_services=frozenset({"agcore-test"}),
            principal_kind="user",
        )
        visible = index.server_ids(ctx(tenant_id="default_tenant", owner_id="someone-else"), scope=admin)
        assert "mine" in visible and "other" not in visible

    async def test_no_verified_scope_yields_no_catalogue(self):
        registry, manager, _client = await _mcp_with_two_tenants()
        index = ScopedCapabilityIndex(registry=registry, mcp=manager)
        assert index.permitted_capabilities(None) == []
        self_specs = index.tool_envelopes(None)
        assert self_specs == []

    async def test_the_tools_endpoint_is_scope_filtered(self):
        registry, manager, _client = await _mcp_with_two_tenants()
        client, _runtime, _service = _api(runtime_for(registry=registry, mcp=manager))
        try:
            mine = client.get("/api/v1/agent/workflows/tools")
            assert mine.status_code == 200
            names = {item["qualified_name"] for item in mine.json()["tools"]}
            assert "mcp.mine.lookup" in names and "mcp.other.lookup" not in names
            namespaces = mine.json()["registry"]["namespaces"]
            assert "mcp.mine" in namespaces and "mcp.other" not in namespaces

            other = client.get(
                "/api/v1/agent/workflows/tools",
                headers={"X-HD2Lab-Tenant": "tenant-b", "X-HD2Lab-User": "user-9"},
            )
            other_names = {item["qualified_name"] for item in other.json()["tools"]}
            assert "mcp.other.lookup" in other_names and "mcp.mine.lookup" not in other_names
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)

    async def test_a_run_cannot_name_a_capability_outside_its_scope(self):
        registry, manager, _client = await _mcp_with_two_tenants()
        client, _runtime, _service = _api(runtime_for(registry=registry, mcp=manager))
        try:
            refused = client.post(
                "/api/v1/agent/workflows/runs",
                json=_run_body(capabilities=["mcp.other.lookup"]),
            )
            assert refused.status_code == 403
            detail = refused.json()["detail"]
            assert detail["code"] == "capability_not_permitted"
            assert "mcp.other.lookup" in detail["context"]["refused"]
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)

    async def test_the_planner_is_only_offered_the_caller_capabilities(self):
        registry, manager, _client = await _mcp_with_two_tenants()
        client, _runtime, _service = _api(runtime_for(registry=registry, mcp=manager))
        try:
            refused = client.post(
                "/api/v1/agent/workflows/plan",
                json={"query": "검색", "available_capabilities": ["mcp.other.lookup"]},
            )
            assert refused.status_code == 403
            assert refused.json()["detail"]["code"] == "capability_not_permitted"
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)

    async def test_the_chat_context_lists_only_accessible_servers(self):
        registry, manager, _client = await _mcp_with_two_tenants()

        class _Service:
            tool_policy = None

            def __init__(self, runtime: Any) -> None:
                self.runtime = runtime

        bridge = OmniRuntimeBridge(_Service(runtime_for(registry=registry, mcp=manager)))

        class _Request:
            message = "안녕"
            capabilities: List[str] = []
            conversation_id = "conv-1"
            workspace_id = None
            workflow = {}

        scope = ExecutionScope(
            tenant_id="default_tenant", owner_id="default_user", service_id="agcore-test",
            role="user", authenticated=True, auth_source="dev_local",
            allowed_tenants=frozenset({"default_tenant"}), allowed_services=frozenset({"agcore-test"}),
            principal_kind="user",
        )
        services = bridge.shared_services(_Request(), scope)
        assert services is not None
        assert "mine" in services.context["mcp"]["servers"]
        assert "other" not in services.context["mcp"]["servers"]
        assert all(not name.startswith("mcp.other.") for name in services.context["mcp"]["tools"])


# ======================================================================================
# FIX-05 — event replay and approval reject
# ======================================================================================
class TestFix04EventReplay:
    async def test_replay_returns_the_events_after_last_event_id(self):
        client, runtime, _service = _api()
        try:
            created = client.post("/api/v1/agent/workflows/runs", json=_run_body())
            assert created.status_code == 200, created.text
            run_id = created.json()["run_id"]
            events = runtime.events.events(run_id)
            assert [entry.event for entry in events][:1] == ["workflow.started"]
            first = events[0]

            stream = client.get(f"/api/v1/agent/workflows/runs/{run_id}/events", params={"wait_seconds": 1})
            assert stream.status_code == 200
            assert stream.headers["content-type"].startswith("text/event-stream")
            body = stream.text
            assert f"id: {first.event_id}" in body
            assert "event: workflow.started" in body
            assert "event: workflow.completed" in body

            resumed = client.get(
                f"/api/v1/agent/workflows/runs/{run_id}/events",
                params={"wait_seconds": 1},
                headers={"Last-Event-ID": first.event_id},
            )
            assert resumed.status_code == 200
            assert "event: workflow.started" not in resumed.text
            assert "event: workflow.completed" in resumed.text
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)

    async def test_a_lost_journal_answers_410_instead_of_inventing_history(self):
        client, runtime, _service = _api()
        try:
            created = client.post("/api/v1/agent/workflows/runs", json=_run_body())
            run_id = created.json()["run_id"]
            runtime.events = EventJournal()  # simulate a process restart
            response = client.get(f"/api/v1/agent/workflows/runs/{run_id}/events")
            assert response.status_code == 410
            assert response.json()["detail"]["code"] == "event_replay_expired"
            assert response.json()["detail"]["context"]["snapshot"].endswith(run_id)
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)

    async def test_another_tenants_run_is_not_replayable(self):
        client, _runtime, _service = _api()
        try:
            created = client.post("/api/v1/agent/workflows/runs", json=_run_body())
            run_id = created.json()["run_id"]
            response = client.get(
                f"/api/v1/agent/workflows/runs/{run_id}/events",
                headers={"X-HD2Lab-User": "mallory"},
            )
            assert response.status_code == 404
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)

    def test_the_journal_bounds_what_it_replays(self):
        journal = EventJournal(max_events_per_run=2)
        for index in range(4):
            journal.record("wfrun_1", "workflow.step.started", data={"i": index})
        kept = journal.events("wfrun_1")
        assert [entry.data["i"] for entry in kept] == [2, 3]
        assert journal.since("wfrun_1", kept[0].event_id) == kept[1:]
        with pytest.raises(EventReplayExpired):
            journal.since("wfrun_1", "evt_missing")
        with pytest.raises(EventReplayExpired):
            journal.since("wfrun_unknown")


class TestFix04ApprovalReject:
    async def test_reject_fails_the_step_and_ends_the_run(self):
        adapter = office()
        client, runtime, _service = _api(runtime_for(adapter))
        try:
            created = client.post("/api/v1/agent/workflows/runs", json=_approval_body())
            assert created.status_code == 202, created.text
            run_id = created.json()["run_id"]
            assert created.json()["status"] == "awaiting_approval"
            checkpoint = runtime.store.load_raw(run_id)
            approval_id = checkpoint.pending_approval_id
            assert approval_id

            rejected = client.post(
                f"/api/v1/agent/workflows/runs/{run_id}/reject",
                json={"approval_id": approval_id, "reason": "파일명이 마음에 들지 않음"},
            )
            assert rejected.status_code == 202, rejected.text
            payload = rejected.json()
            assert payload["accepted"] is True
            assert payload["code"] == "approval_rejected"

            stored = runtime.store.load_raw(run_id)
            assert stored.status == "failed"
            assert stored.pending_approval_id is None
            assert any(item.get("code") == "approval_rejected" for item in stored.failures)
            assert (stored.metadata or {}).get("rejection", {}).get("rejected_by") == "default_user"
            # Nothing was written: the side effect never ran.
            assert adapter.side_effects == []
            events = [entry.event for entry in runtime.events.events(run_id)]
            assert "workflow.failed" in events

            again = client.post(f"/api/v1/agent/workflows/runs/{run_id}/reject", json={})
            assert again.status_code == 409
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)

    async def test_reject_needs_a_human_principal(self, monkeypatch):
        from app.config import settings

        client, runtime, _service = _api()
        try:
            created = client.post("/api/v1/agent/workflows/runs", json=_approval_body())
            run_id = created.json()["run_id"]
            run_tenant = (runtime.store.load_raw(run_id).scope or {}).get("tenant_id")
            monkeypatch.setattr(settings, "CREDENTIAL_SCOPES_JSON", json.dumps({
                "bot": {
                    "allowed_services": ["agcore-test"], "allowed_roles": ["admin"],
                    "allowed_tenants": ["*"], "owner_delegation": True,
                },
            }))
            monkeypatch.setattr(settings, "CREDENTIAL_SECRETS_JSON", json.dumps({"bot": ["bot-secret-value-1"]}))
            refused = client.post(
                f"/api/v1/agent/workflows/runs/{run_id}/reject", json={},
                headers={
                    "X-Service-Token": "bot-secret-value-1", "X-HD2Lab-Role": "admin",
                    "X-HD2Lab-Service": "agcore-test", "X-HD2Lab-Tenant": str(run_tenant),
                    "X-HD2Lab-User": "default_user",
                },
            )
            assert refused.status_code == 403
            assert refused.json()["detail"]["code"] == "approval_requires_user_principal"
            assert runtime.store.load_raw(run_id).status == "awaiting_approval"
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)

    async def test_reject_for_another_gate_is_refused(self):
        client, runtime, _service = _api()
        try:
            created = client.post("/api/v1/agent/workflows/runs", json=_approval_body())
            run_id = created.json()["run_id"]
            mismatch = client.post(
                f"/api/v1/agent/workflows/runs/{run_id}/reject", json={"approval_id": "ap_other"},
            )
            assert mismatch.status_code == 409
            assert mismatch.json()["detail"]["code"] == "approval_mismatch"
            assert runtime.store.load_raw(run_id).status == "awaiting_approval"
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)


# ======================================================================================
# R2.1 — knowledge contract and evidence coverage
# ======================================================================================
class TestFix04R21KnowledgeContract:
    def test_the_default_search_route_is_the_r21_knowledge_contract(self):
        from app.workflow.office_adapter import RuntimeOfficeAdapter

        assert RuntimeOfficeAdapter.ENDPOINTS["workspace.rag.search"] == "/api/v1/knowledge/search"
        assert RuntimeOfficeAdapter.KNOWLEDGE_CONTRACT == "dk/v1"
        assert RuntimeOfficeAdapter.AGTOOLS_ENDPOINT_OVERRIDES["workspace.rag.search"].startswith(
            "/api/v1/documents/"
        )

    async def test_declared_sources_are_covered_by_real_hits(self):
        adapter = office(documents={"policies/leave.md": "휴가 정책: 연차 15일"})
        runtime = runtime_for(adapter)
        result = await runtime.start(
            WorkflowRunRequest(
                query="휴가 정책",
                capabilities=["workspace.rag.search"],
                execution_mode="workflow",
                plan_steps=[
                    PlanStep(step_id="s1", capability="workspace.rag.search",
                             input_bindings={"workspace_id": "$scope.workspace_id", "query": "$request.query"},
                             output_key="research"),
                ],
                context={
                    "workspace_id": "ws-1",
                    "sources": [{"kind": "workspace_file", "id": "policies/leave.md", "title": "policies/leave.md"}],
                },
            ),
            ctx(),
        )
        coverage = result.evidence_coverage
        assert coverage["requested"] == 1
        assert coverage["covered"] == 1
        assert coverage["status"] == "covered"
        assert coverage["complete"] is True

    def test_r21_validation_derives_the_coverage_counters(self):
        """On the integration branch the report is R2.1's EvidenceCoverage, counters derived."""
        pytest.importorskip("app.knowledge.references", reason="R2.1 contract package")
        from app.workflow.evidence import WorkflowEvidenceTracker

        tracker = WorkflowEvidenceTracker([
            {"kind": "workspace_file", "id": "wf_1", "title": "a.md"},
            {"kind": "session_attachment", "id": "att-2", "title": "b.pdf"},
        ])
        tracker.observe_search({"hits": [{
            "document_id": "wf_1", "name": "a.md", "chunk_id": "wf_1#0",
            # FIX-05: an identifier alone is not evidence - the hit carries its body.
            "excerpt": "a.md body", "revision": 1,
        }]})
        report = tracker.report()
        assert report["contract_version"] == "dk/v1"
        assert report["extension"] == "evidence-coverage"
        assert report["requested"] == 2 and report["covered"] == 1 and report["missing"] == 1
        assert report["status"] == "partial" and report["complete"] is False
        entry = report["entries"][0]
        assert entry["reference"]["citation_ref"] == "workspace_file:wf_1@1"
        assert entry["status"] == "covered" and entry["chunks"] == ["wf_1#0"]

    async def test_an_untouched_source_makes_the_run_partial(self):
        adapter = office(documents={"policies/leave.md": "휴가 정책: 연차 15일"})
        runtime = runtime_for(adapter)
        result = await runtime.start(
            WorkflowRunRequest(
                query="휴가 정책",
                capabilities=["workspace.rag.search"],
                execution_mode="workflow",
                plan_steps=[
                    PlanStep(step_id="s1", capability="workspace.rag.search",
                             input_bindings={"workspace_id": "$scope.workspace_id", "query": "$request.query"},
                             output_key="research"),
                ],
                context={
                    "workspace_id": "ws-1",
                    "sources": [
                        {"kind": "workspace_file", "id": "policies/leave.md", "title": "policies/leave.md"},
                        {"kind": "session_attachment", "id": "att-42", "title": "계약서.pdf"},
                    ],
                },
            ),
            ctx(),
        )
        coverage = result.evidence_coverage
        assert coverage["requested"] == 2
        assert coverage["covered"] == 1
        assert coverage["status"] == "partial"
        assert coverage["complete"] is False
        assert coverage["declared"] == 2
