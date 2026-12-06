"""WO-R3-PREDEV-FIX-03 — capability authorization, adapter scope, MCP egress/process
isolation and the unified Omni tool path.

One class per corrected defect.  Each test asserts the observable contract (error code, run
status, transport state, hook/handler record) rather than internal plumbing:

    FIX-01  capability <-> tool binding; permission / side effect / approval from the tool
    FIX-02  read AND write workspace adapter calls need an authenticated, verified workspace
    FIX-03  DNS pinning (TOCTOU), every HTTP verb on one egress policy, proxy/redirect bans
    FIX-04  absolute-path launcher allowlist, argument/script containment, sandbox probing
    FIX-05  MCP tools / rules / hooks / lazy skills executable on the ordinary Omni path

Run:  /workspace/.venv-r2canvas/bin/python -m pytest tests/test_r3_fix03_hardening.py -v
"""
from __future__ import annotations

import http.server
import json
import os
import sys
import threading
from typing import Any, Dict, List, Mapping, Optional, Sequence

import pytest

from tests.conftest import only_with_sandbox, only_without_sandbox

from app.schemas.gateway import FunctionCall, ToolCall
from app.tools.dispatcher import ToolDispatcher
from app.workflow import (
    HookDefinition,
    HookEvent,
    HookRegistry,
    MCPServerConfig,
    MCPClientManager,
    PlanStep,
    ScopeViolation,
    UnifiedToolRegistry,
    UnifiedToolSpec,
    WorkflowRunRequest,
)
from app.workflow.authorization import (
    AuthorizationError,
    RuleEnforcer,
    RuleViolation,
    ToolAuthorizationPolicy,
)
from app.workflow.isolation import (
    MCPSecurityError,
    SandboxCapability,
    build_sandboxed_argv,
    probe_sandbox,
    resolve_executable,
    resolve_pinned_address,
    sanitize_child_env,
    validate_command,
    validate_exec_arguments,
)
from app.workflow.office_adapter import (
    AdapterCallScope,
    OfficeAdapterError,
    RuntimeOfficeAdapter,
)
from app.workflow.omni_tools import SKILL_LOAD_TOOL, OmniToolRuntime
from app.workflow.omni import OmniRuntimeBridge
from app.workflow.scope import WorkspaceToolPolicy
from app.workflow.transport import MCPTransportError, StreamableHTTPMCPClient

from tests.test_r3_fix01_hardening import (  # noqa: E402 - shared R3 fixtures
    ctx,
    make_service,
    office,
    runtime_for,
    write_step,
)

REPO_ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]
STDIO_COMMAND = f"{sys.executable} {REPO_ROOT / 'tests/fixtures/mcp_stdio_server.py'}"


def _spec(capability: str, *, name: Optional[str] = None, permission: str = "write",
          side_effect: str = "write", approval: bool = False, source: str = "builtin") -> UnifiedToolSpec:
    return UnifiedToolSpec(
        name=name or capability.split(".")[-1],
        namespace=capability.split(".")[0],
        capability=capability,
        permission=permission,
        side_effect=side_effect,
        approval_required=approval,
        source=source,
    )


# ======================================================================================
# FIX-01 — the declared capability and the executed tool must agree
# ======================================================================================
class TestFix03CapabilityBinding:
    def _registry(self, called: List[str]) -> UnifiedToolRegistry:
        registry = UnifiedToolRegistry(bridge_legacy=False)

        async def handler(**kwargs: Any) -> Dict[str, Any]:
            called.append(kwargs.get("path") or kwargs.get("query") or "call")
            return {"ok": True}

        registry.register(_spec("workspace.rag.search", name="rag_search", permission="read", side_effect="read"), handler=handler)
        registry.register(_spec("workspace.file.write", name="write_file"), handler=handler)
        return registry

    async def test_a_granted_capability_cannot_name_another_tool(self):
        called: List[str] = []
        registry = self._registry(called)
        runtime = runtime_for(registry=registry)
        result = await runtime.start(
            WorkflowRunRequest(
                query="검색", capabilities=["workspace.rag.search"], execution_mode="workflow",
                plan_steps=[PlanStep(
                    step_id="s1", capability="workspace.rag.search", tool_name="workspace.write_file",
                    input_bindings={"path": "reports/x.md", "content": "x"}, output_key="s1",
                )],
                context={"workspace_id": "ws-1"},
            ),
            ctx(),
        )
        assert result.status == "failed"
        assert result.error["code"] == "capability_tool_mismatch"
        assert called == []                      # the write handler never ran

    async def test_an_unknown_named_tool_is_refused(self):
        called: List[str] = []
        runtime = runtime_for(registry=self._registry(called))
        result = await runtime.start(
            WorkflowRunRequest(
                query="검색", capabilities=["workspace.rag.search"], execution_mode="workflow",
                plan_steps=[PlanStep(
                    step_id="s1", capability="workspace.rag.search", tool_name="workspace.nope",
                    input_bindings={"query": "x"}, output_key="s1",
                )],
                context={"workspace_id": "ws-1"},
            ),
            ctx(),
        )
        assert result.status == "failed" and result.error["code"] == "unknown_tool"
        assert called == []

    async def test_the_approval_gate_comes_from_the_actual_tool(self):
        called: List[str] = []
        registry = UnifiedToolRegistry(bridge_legacy=False)

        async def handler(**kwargs: Any) -> Dict[str, Any]:
            called.append("ran")
            return {"ok": True}

        registry.register(_spec("workspace.delete_file", name="delete_file", approval=True), handler=handler)
        runtime = runtime_for(registry=registry)
        result = await runtime.start(
            WorkflowRunRequest(
                query="삭제", capabilities=["workspace.delete_file"], execution_mode="workflow",
                plan_steps=[PlanStep(
                    step_id="d1", capability="workspace.delete_file",
                    input_bindings={"path": "reports/old.md"}, output_key="d1",
                )],
                context={"workspace_id": "ws-1"},
            ),
            ctx(),
        )
        # The plan step never asked for approval; the tool's own policy does.
        assert result.status == "awaiting_approval", result.error
        assert called == []
        authorizations = result.trajectory["metadata"]["tool_authorization"]
        assert authorizations["d1"]["approval_required"] is True
        assert authorizations["d1"]["side_effect"] == "write"

    async def test_a_planner_plan_is_authorized_the_same_way(self):
        called: List[str] = []
        runtime = runtime_for(registry=self._registry(called))
        result = await runtime.start(
            WorkflowRunRequest(
                query="휴가 정책 검색", capabilities=["workspace.rag.search"], execution_mode="workflow",
                context={"workspace_id": "ws-1", "params": {"workspace.rag.search": {"query": "휴가"}}},
            ),
            ctx(),
        )
        assert result.status in ("completed", "failed"), result.error
        assert "plan_authorization" in result.trajectory["metadata"]
        assert result.trajectory["metadata"]["plan_authorization"]

    def test_policy_rejects_a_capability_outside_the_grant(self):
        policy = ToolAuthorizationPolicy(UnifiedToolRegistry(bridge_legacy=False))
        step = PlanStep(step_id="s1", capability="workspace.file.write", input_bindings={})
        with pytest.raises(AuthorizationError) as excinfo:
            policy.authorize(step, ["workspace.rag.search"])
        assert excinfo.value.code == "capability_not_granted"


# ======================================================================================
# FIX-02 — the R2.1 adapter contract covers read-only work too
# ======================================================================================
def _scope(**overrides: Any) -> AdapterCallScope:
    values = {
        "tenant_id": "tenant-a", "owner_id": "user-1", "service_id": "agcore", "workspace_id": "ws-1",
    }
    values.update(overrides)
    return AdapterCallScope(**values)


class _RecordingTransport:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def __call__(self, method, url, headers, payload, timeout):
        self.calls.append({"method": method, "url": url, "headers": headers, "payload": payload})
        capability = payload.get("capability") or "workspace.rag.search"
        return 200, {"ok": True, "capability": capability, "data": {"hits": []}}


def _runtime_adapter(**kwargs: Any) -> tuple:
    transport = _RecordingTransport()
    options = {
        "workspace_enabled": lambda _service: True,
        "workspace_verifier": lambda _ws, _scope: None,
    }
    options.update(kwargs)
    adapter = RuntimeOfficeAdapter("https://agtools.internal", transport=transport, **options)
    return adapter, transport


class TestFix03AdapterScope:
    async def test_a_read_only_workspace_call_needs_an_authenticated_scope(self):
        adapter, transport = _runtime_adapter()
        with pytest.raises(OfficeAdapterError) as excinfo:
            await adapter.invoke("workspace.rag.search", {"workspace_id": "ws-1", "query": "x"})
        assert excinfo.value.code == "adapter_scope_required"
        assert transport.calls == []

    async def test_a_step_cannot_read_another_workspace(self):
        adapter, transport = _runtime_adapter()
        with pytest.raises(OfficeAdapterError) as excinfo:
            await adapter.invoke(
                "workspace.rag.search", {"workspace_id": "ws-2", "query": "x"}, call_scope=_scope(),
            )
        assert excinfo.value.code == "workspace_scope_mismatch"
        assert transport.calls == []

    async def test_an_unconfigured_runtime_adapter_fails_closed(self):
        transport = _RecordingTransport()
        adapter = RuntimeOfficeAdapter(
            "https://agtools.internal", transport=transport,
            workspace_enabled=lambda _service: True,
        )
        adapter._workspace_verifier = None      # explicitly unconfigured
        with pytest.raises(OfficeAdapterError) as excinfo:
            await adapter.invoke("workspace.rag.search", {"workspace_id": "ws-1", "query": "x"}, call_scope=_scope())
        assert excinfo.value.code == "workspace_verification_unavailable"
        assert transport.calls == []

    async def test_a_failed_verification_blocks_the_read(self):
        def refuse(_workspace_id: str, _scope: AdapterCallScope) -> None:
            raise OfficeAdapterError("workspace_binding_unverified", "revoked")

        adapter, transport = _runtime_adapter(workspace_verifier=refuse)
        with pytest.raises(OfficeAdapterError) as excinfo:
            await adapter.invoke("workspace.rag.search", {"workspace_id": "ws-1", "query": "x"}, call_scope=_scope())
        assert excinfo.value.code == "workspace_binding_unverified"
        assert transport.calls == []

    async def test_the_verified_scope_travels_with_the_call(self):
        adapter, transport = _runtime_adapter()
        result = await adapter.invoke(
            "workspace.rag.search", {"workspace_id": "ws-1", "query": "x"},
            call_scope=_scope(conversation_id="conv-1"),
        )
        assert result.ok is True
        headers = transport.calls[0]["headers"]
        assert headers["X-HD2Lab-Workspace"] == "ws-1"
        assert headers["X-HD2Lab-Conversation"] == "conv-1"
        assert headers["X-HD2Lab-Tenant"] == "tenant-a"

    async def test_a_disabled_workspace_blocks_a_read_only_adapter_call(self):
        class RuntimeStyle(Office.__class__ if False else object):
            pass

        adapter = _RuntimeStyleAdapter()
        runtime = runtime_for(adapter)
        runtime.workspace_policy = WorkspaceToolPolicy(workspace_enabled=lambda _s: False)
        result = await runtime.start(
            WorkflowRunRequest(
                query="검색", capabilities=["workspace.rag.search"], execution_mode="workflow",
                plan_steps=[PlanStep(
                    step_id="s1", capability="workspace.rag.search",
                    input_bindings={"workspace_id": "$scope.workspace_id", "query": "휴가"},
                    output_key="s1",
                )],
                context={"workspace_id": "ws-1"},
            ),
            ctx(),
        )
        assert result.status == "failed"
        assert result.error["code"] == "workspace_tool_disabled"
        assert adapter.calls == []


class _RuntimeStyleAdapter:
    """A production-shaped adapter (is_mock=False) that records every capability call."""

    is_mock = False
    name = "runtime"
    capabilities = ("workspace.rag.search", "workspace.file.write")

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def availability(self, capability: Optional[str] = None):
        class _A:
            available = True
            detail = None
            status = "available"

        return _A()

    async def invoke(self, capability, params, *, call_scope=None):
        self.calls.append({"capability": capability, "params": dict(params)})
        raise AssertionError("a disabled workspace must never reach the adapter")


# ======================================================================================
# FIX-03 — DNS pinning, every verb, proxies and redirects
# ======================================================================================
class TestFix03HttpEgress:
    def test_the_vetted_ip_is_pinned(self):
        assert resolve_pinned_address("https://mcp.example.com/mcp", resolver=lambda _h: ["93.184.216.34", "127.0.0.1"]) == "93.184.216.34"
        with pytest.raises(MCPSecurityError) as excinfo:
            resolve_pinned_address("https://rebind.example.com/mcp", resolver=lambda _h: ["169.254.169.254"])
        assert excinfo.value.code == "mcp_private_endpoint_blocked"
        with pytest.raises(MCPSecurityError) as excinfo:
            resolve_pinned_address("https://nothing.invalid/mcp", resolver=lambda _h: [])
        assert excinfo.value.code == "mcp_host_unresolvable"

    async def test_every_verb_uses_the_same_egress_policy(self):
        client = StreamableHTTPMCPClient("http://127.0.0.1:9/mcp", timeout_seconds=2)
        for call in (client._post({"jsonrpc": "2.0"}, request_id=None), client._get(), client._delete()):
            with pytest.raises(MCPTransportError) as excinfo:
                if hasattr(call, "__await__"):
                    await call
            assert excinfo.value.code == "mcp_egress_blocked"

    async def test_the_connection_dials_the_pinned_ip_not_the_name(self, monkeypatch):
        import httpcore

        seen: List[str] = []

        class _FakeBackend:
            async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
                seen.append(host)
                raise AssertionError("stop after recording")

            async def connect_unix_socket(self, *args, **kwargs):  # pragma: no cover
                raise AssertionError

            async def sleep(self, seconds):  # pragma: no cover
                return None

        monkeypatch.setattr(httpcore, "AnyIOBackend", lambda: _FakeBackend())
        from app.workflow.transport import _PinnedNetworkBackend

        backend = _PinnedNetworkBackend("93.184.216.34", 443)
        with pytest.raises(AssertionError):
            await backend.connect_tcp("mcp.example.com", 443)
        assert seen == ["93.184.216.34"]

    async def test_a_pinned_request_reaches_the_server_with_the_declared_host(self):
        from tests.fixtures.mcp_http_server import make_server

        server, state, port = make_server()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = StreamableHTTPMCPClient(
                f"http://127.0.0.1:{port}/mcp", timeout_seconds=5,
                allow_private_network=True, validate_target=False,
            )

            async def pinned():
                return "127.0.0.1"

            client._egress_plan = pinned
            info = await client.initialize()
            assert info.get("name") == "fixture-http"
            assert client.last_pinned_ip == "127.0.0.1"
            await client.close()
            assert state.deleted is True
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    async def test_proxy_environment_is_ignored(self, monkeypatch):
        monkeypatch.setenv("HTTP_PROXY", "http://169.254.169.254:8080")
        monkeypatch.setenv("HTTPS_PROXY", "http://169.254.169.254:8080")
        client = StreamableHTTPMCPClient("https://mcp.example.com/mcp", timeout_seconds=2)
        http_client = await client._http()
        try:
            assert getattr(http_client, "_trust_env", False) is False
            mounts = getattr(http_client, "_mounts", {})
            assert not any(str(key).startswith("https://") for key in mounts)
        finally:
            await client.close()


class _DeleteRedirectHandler(http.server.BaseHTTPRequestHandler):
    def do_DELETE(self):  # noqa: N802 - stdlib handler API
        self.send_response(307)
        self.send_header("location", "http://169.254.169.254/latest/meta-data")
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, *args: Any) -> None:  # noqa: D401
        return


class TestFix03Redirect:
    async def test_a_delete_redirect_is_refused_too(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), _DeleteRedirectHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
            client = StreamableHTTPMCPClient(url, timeout_seconds=5, allow_private_network=True)
            with pytest.raises(MCPTransportError) as excinfo:
                await client._delete()
            assert excinfo.value.code == "mcp_redirect_blocked"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


# ======================================================================================
# FIX-04 — launcher allowlist, argument/script containment, sandbox probing
# ======================================================================================
class TestFix03ProcessIsolation:
    def test_a_relative_launcher_is_refused(self):
        with pytest.raises(MCPSecurityError) as excinfo:
            validate_command("./python server.py")
        assert excinfo.value.code == "mcp_command_relative_path_forbidden"

    def test_an_escaping_argument_is_refused(self):
        for argument in ("../server.py", "scripts/../../etc/passwd", "~/server.py"):
            with pytest.raises(MCPSecurityError) as excinfo:
                validate_exec_arguments([argument])
            assert excinfo.value.code == "mcp_command_path_escape"

    def test_a_script_outside_the_declared_roots_is_refused(self, tmp_path):
        outside = tmp_path / "outside.py"
        outside.write_text("print(1)", encoding="utf-8")
        with pytest.raises(MCPSecurityError) as excinfo:
            validate_exec_arguments([str(outside)], script_roots=[str(REPO_ROOT / "tests")])
        assert excinfo.value.code == "mcp_command_script_outside_root"

    def test_the_bare_name_really_resolves_inside_a_trusted_directory(self):
        resolved = resolve_executable("python")
        assert os.path.isabs(resolved) and os.path.realpath(resolved) == resolved

    @only_without_sandbox
    async def test_stdio_without_a_sandbox_is_refused_by_default(self):
        from app.workflow.transport import StdioMCPClient

        client = StdioMCPClient(STDIO_COMMAND, timeout_seconds=5, require_sandbox=True)
        with pytest.raises(MCPTransportError) as excinfo:
            await client.initialize()
        assert excinfo.value.code == "mcp_sandbox_unavailable"
        assert client.pid is None

    @only_with_sandbox
    def test_a_sandbox_host_reports_read_confinement(self):
        capability = probe_sandbox(refresh=True)
        assert capability.available is True and capability.confines_reads is True
        assert capability.as_dict()["mechanism"] in ("bwrap", "unshare", "sandbox-exec")

    @only_without_sandbox
    def test_the_host_reports_no_sandbox_here(self):
        capability = probe_sandbox(refresh=True)
        assert isinstance(capability, SandboxCapability)
        assert capability.available is False          # this container: no bwrap/user+net ns
        assert capability.as_dict()["mechanism"] is None

    def test_bwrap_argv_cuts_the_network_and_keeps_the_endpoint(self, monkeypatch):
        from app.workflow import isolation

        monkeypatch.setattr(isolation, "_which", lambda name: f"/usr/bin/{name}" if name == "bwrap" else None)
        capability = SandboxCapability(
            platform="linux", mechanism="bwrap", network_isolation=True,
            filesystem_isolation=True, process_isolation=True,
        )
        argv = build_sandboxed_argv(capability, "/usr/bin/python", ["server.py"], workdir="/tmp/work")
        assert argv[0] == "/usr/bin/bwrap"
        assert "--unshare-net" in argv and "--die-with-parent" in argv and "--chdir" in argv
        assert argv[-2:] == ["/usr/bin/python", "server.py"]
        isolated = build_sandboxed_argv(capability, "/usr/bin/python", ["server.py"], workdir="/tmp/work", allow_network=True)
        assert "--unshare-net" not in isolated

    def test_loader_variables_never_reach_the_child(self):
        env = sanitize_child_env(
            {"LD_PRELOAD": "/tmp/evil.so", "PYTHONPATH": "/tmp/evil", "PATH": "/usr/bin"},
            extra_allow=("LD_PRELOAD", "PYTHONPATH"),
            base={"PATH": "/usr/bin", "HOME": "/home/tester"},
        )
        assert "LD_PRELOAD" not in env and "PYTHONPATH" not in env
        assert env["PATH"] == "/usr/bin"


# ======================================================================================
# FIX-05 — the ordinary Omni path executes MCP tools, rules, hooks and lazy skills
# ======================================================================================
class _FakeMCPClient:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def initialize(self) -> Dict[str, Any]:
        return {"name": "fake"}

    async def list_tools(self) -> Sequence[Mapping[str, Any]]:
        return [
            {"name": "lookup", "description": "Look up a document", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
            {"name": "purge", "description": "Delete everything", "inputSchema": {"type": "object"}, "annotations": {"destructiveHint": True}},
        ]

    async def list_resources(self) -> Sequence[Mapping[str, Any]]:
        return []

    async def list_prompts(self) -> Sequence[Mapping[str, Any]]:
        return []

    async def read_resource(self, uri: str) -> Any:
        return {}

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any:
        self.calls.append({"name": name, "arguments": dict(arguments)})
        # The real transport decodes a single text part; mirror that here.
        return {"ok": True, "name": name}

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        return None


async def _mcp_manager(*, allow_purge: bool = True) -> tuple:
    registry = UnifiedToolRegistry(bridge_legacy=False)
    client = _FakeMCPClient()
    manager = MCPClientManager(registry, client_factory=lambda _config, _secret: client)
    manager.register_server(MCPServerConfig(
        server_id="docs", command_or_url="https://mcp.example.com/mcp",
        allowed_tools=("lookup", "purge") if allow_purge else ("lookup",),
        tool_policies={"lookup": "read_only", "purge": "destructive"},
        policy_mode="strict", tenant_id="tenant-a", owner_id="user-1",
    ))
    await manager.discover_tools("docs")
    return registry, manager, client


class _NoPolicy:
    def __init__(self, denied: Sequence[str] = ()) -> None:
        self.denied = set(denied)

    def is_tool_allowed(self, name: str, service: Optional[str]) -> tuple:
        return (False, "disallowed_by_profile:test") if name in self.denied else (True, None)


def _shared(runtime: Any, manager: Any, **_kwargs: Any) -> OmniToolRuntime:
    return OmniToolRuntime(
        registry=runtime.registry if runtime is not None else manager.registry,
        mcp=manager,
        skills=_kwargs.pop("skills", None),
        hooks=_kwargs.pop("hooks", None),
        rules=_kwargs.pop("rules", RuleEnforcer({})),
        context=ctx(),
        service_id="agcore",
        legacy_names=_kwargs.pop("legacy_names", ()),
        tool_policy=_kwargs.pop("tool_policy", None),
    )


class TestFix03OmniTools:
    async def test_an_mcp_tool_is_executed_from_the_shared_runtime(self):
        registry, manager, client = await _mcp_manager()
        runtime = runtime_for(registry=registry, mcp=manager)
        shared = _shared(runtime, manager)
        assert shared.handles("mcp.docs.lookup")
        value = await shared.execute("mcp.docs.lookup", {"q": "hello"})
        assert value["untrusted"] is True and value["content"] == {"ok": True, "name": "lookup"}
        assert client.calls[0]["arguments"] == {"q": "hello"}

    async def test_the_model_only_sees_the_capabilities_it_may_use(self):
        registry, manager, _client = await _mcp_manager()
        # A second server belongs to another tenant: its tools are never exposed here.
        other = MCPClientManager(registry, client_factory=lambda _c, _s: _FakeMCPClient())
        other.register_server(MCPServerConfig(
            server_id="other", command_or_url="https://mcp.example.com/mcp",
            allowed_tools=("lookup",), tool_policies={"lookup": "read_only"},
            policy_mode="strict", tenant_id="tenant-b", owner_id="user-9",
        ))
        await other.discover_tools("other")
        # A unified tool outside the caller's service profile is filtered by policy.
        async def handler(**_kwargs: Any) -> Dict[str, Any]:
            return {"ok": True}

        registry.register(_spec("admin.export", name="export", permission="read", side_effect="read"), handler=handler)
        shared = OmniToolRuntime(
            registry=registry, mcp=manager, context=ctx(), service_id="agcore",
            legacy_names=(), tool_policy=_NoPolicy(denied={"admin.export"}),
        )
        names = [item["function"]["name"] for item in shared.definitions()]
        assert "mcp.docs.lookup" in names
        assert "mcp.other.lookup" not in names and "admin.export" not in names
        with pytest.raises(Exception) as excinfo:
            await shared.execute("admin.export", {})
        assert getattr(excinfo.value, "code", "") in ("tool_not_exposed", "capability_not_permitted")

    async def test_rules_are_enforced_at_call_time(self):
        registry, manager, client = await _mcp_manager()
        runtime = runtime_for(registry=registry, mcp=manager)
        shared = _shared(runtime, manager, rules=RuleEnforcer({"tools.deny": ["mcp.docs.purge"]}))
        with pytest.raises(RuleViolation) as excinfo:
            await shared.execute("mcp.docs.purge", {"id": "1"})
        assert excinfo.value.code == "rule_tool_denied"
        assert client.calls == []

    async def test_pre_and_post_tool_hooks_fire_on_the_chat_path(self):
        registry, manager, _client = await _mcp_manager()
        runtime = runtime_for(registry=registry, mcp=manager)
        seen: List[str] = []
        hooks = HookRegistry()
        hooks.register(HookDefinition(
            hook_id="pre", event=HookEvent.BEFORE_TOOL_CALL,
            handler=lambda payload: seen.append("pre:" + str(payload.get("tool_name"))),
        ))
        hooks.register(HookDefinition(
            hook_id="post", event=HookEvent.AFTER_TOOL_CALL,
            handler=lambda payload: seen.append("post:" + str(payload.get("tool_name"))),
        ))
        shared = _shared(runtime, manager, hooks=hooks)
        await shared.execute("mcp.docs.lookup", {"q": "x"})
        assert seen == ["pre:mcp.docs.lookup", "post:mcp.docs.lookup"]

    async def test_a_blocking_hook_stops_the_call(self):
        registry, manager, client = await _mcp_manager()
        runtime = runtime_for(registry=registry, mcp=manager)
        hooks = HookRegistry()

        def block(_payload):
            raise RuntimeError("kill switch")

        hooks.register(HookDefinition(
            hook_id="kill", event=HookEvent.BEFORE_TOOL_CALL,
            handler=block, failure_policy=__import__("app.workflow.hooks", fromlist=["FailurePolicy"]).FailurePolicy.FAIL_CLOSED,
        ))
        shared = _shared(runtime, manager, hooks=hooks)
        with pytest.raises(Exception):
            await shared.execute("mcp.docs.lookup", {"q": "x"})
        assert client.calls == []

    async def test_a_skill_body_is_loaded_only_on_request(self):
        from app.workflow.skills import SkillsEngine

        registry = UnifiedToolRegistry(bridge_legacy=False)
        skills = SkillsEngine()
        shared = _shared(None, type("M", (), {"registry": registry})(), skills=skills)
        shared.registry = registry
        names = [item["function"]["name"] for item in shared.definitions()]
        assert SKILL_LOAD_TOOL in names
        first = skills.loaded_skill_count()
        assert first == 0
        target = skills.discover_skills()[0].name
        payload = await shared.execute(SKILL_LOAD_TOOL, {"name": target})
        assert payload["body"] and payload["name"] == target
        assert skills.loaded_skill_count() >= 1

    def test_natural_language_intent_routes_to_the_workflow(self):
        from app.schemas.agent import AgentRunRequest

        class _Service:
            runtime = type("R", (), {"office": None, "registry": None, "skills": None, "hooks": None, "rules": None, "mcp": None, "tool_policy": None})()
            tool_policy = None

        bridge = OmniRuntimeBridge(_Service())
        assert bridge.detect_workflow_intent(AgentRunRequest(message="단계별로 정리해줘")) is True
        assert bridge.detect_workflow_intent(AgentRunRequest(message="워크플로우로 처리해줘")) is True
        assert bridge.detect_workflow_intent(AgentRunRequest(message="안녕")) is False
        assert bridge.detect_workflow_intent(AgentRunRequest(message="단계별로", execution_mode="chat")) is False


class TestFix03OmniDispatch:
    async def test_the_dispatcher_routes_an_mcp_tool_call(self):
        registry, manager, client = await _mcp_manager()
        shared = _shared(None, manager)
        shared.registry = registry
        dispatcher = ToolDispatcher()
        result = await dispatcher.execute_tool_call(
            ToolCall(id="tc1", function=FunctionCall(name="mcp.docs.lookup", arguments='{"q":"pricing"}')),
            shared=shared,
        )
        assert result.is_error is False
        assert json.loads(result.content)["untrusted"] is True
        assert client.calls[0]["arguments"] == {"q": "pricing"}

    async def test_the_dispatcher_reports_a_rule_denial_as_a_tool_error(self):
        registry, manager, client = await _mcp_manager()
        shared = _shared(None, manager, rules=RuleEnforcer({"tools.deny": ["mcp.docs.purge"]}))
        shared.registry = registry
        dispatcher = ToolDispatcher()
        result = await dispatcher.execute_tool_call(
            ToolCall(id="tc2", function=FunctionCall(name="mcp.docs.purge", arguments='{"id":"1"}')),
            shared=shared,
        )
        assert result.is_error is True
        assert result.trace.error_code == "rule_tool_denied"
        assert client.calls == []


# ======================================================================================
# FIX-05 — natural-language workflow entry through the ordinary agent endpoint
# ======================================================================================
class TestFix03NaturalLanguageEntry:
    def _client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.agent import router as agent_router
        from app.api.workflow import set_workflow_service

        runtime = runtime_for()
        service = make_service(runtime)
        set_workflow_service(service)
        app = FastAPI()
        app.include_router(agent_router, prefix="/api/v1")
        return TestClient(app), set_workflow_service

    def test_a_plain_chat_is_not_hijacked(self):
        client, setter = self._client()
        try:
            response = client.post("/api/v1/agent/runs", json={"message": "안녕"})
            body = response.json()
            assert response.status_code == 202, body
            assert not str(body.get("run_id", "")).startswith("wfrun_")
            assert body.get("executor") != "workflow"
        finally:
            setter(None)

    def test_a_multi_step_request_enters_the_workflow(self):
        """WO-R35-FIX001 AQ-02: general natural-language requests stay on unified AgentRunner;
        explicit execution_mode='workflow' enters the preserved R3 DAG workflow."""
        client, setter = self._client()
        try:
            # 1. General-purpose request must NOT be regex-forced into workflow DAG
            response = client.post(
                "/api/v1/agent/runs", json={"message": "휴가 정책을 단계별로 정리해서 보고서로 만들어줘"},
            )
            body = response.json()
            assert response.status_code in (200, 202), body
            assert body.get("executor") != "workflow"
            assert not str(body.get("run_id", "")).startswith("wfrun_")

            # 2. Explicit execution_mode="workflow" still enters the preserved R3 DAG workflow
            wf_response = client.post(
                "/api/v1/agent/runs",
                json={
                    "message": "휴가 정책을 단계별로 정리해서 보고서로 만들어줘",
                    "execution_mode": "workflow",
                    "capabilities": ["workspace.rag.search"],
                },
            )
            wf_body = wf_response.json()
            assert wf_response.status_code in (200, 202), wf_body
            assert wf_body.get("executor") == "workflow"
            assert str(wf_body.get("run_id", "")).startswith("wfrun_")
        finally:
            setter(None)


# ======================================================================================
# Integration preparation — HOTFIX-08B (4e12f7a) source/partial contract alignment
# ======================================================================================
class TestFix03Hotfix08bContract:
    async def test_declared_sources_are_reported_as_uncovered(self):
        runtime = runtime_for()
        result = await runtime.start(
            WorkflowRunRequest(
                query="휴가 정책 검색", capabilities=["workspace.rag.search"], execution_mode="workflow",
                plan_steps=[PlanStep(
                    step_id="s1", capability="workspace.rag.search",
                    input_bindings={"workspace_id": "$scope.workspace_id", "query": "휴가"}, output_key="s1",
                )],
                context={
                    "workspace_id": "ws-1",
                    "sources": [{"kind": "workspace_file", "id": "f1"}],
                },
            ),
            ctx(),
        )
        assert result.status == "completed", result.error
        assert result.sources == [{"kind": "workspace_file", "id": "f1"}]
        assert result.evidence_coverage["declared"] == 1
        assert result.evidence_coverage["covered"] == 0
        assert result.evidence_coverage["complete"] is False

    def test_the_agent_status_map_understands_partial(self):
        from app.workflow.omni import AGENT_STATUS_MAP

        assert AGENT_STATUS_MAP["partial"] == "partial"
        assert AGENT_STATUS_MAP["completed"] == "completed"

    def test_a_workflow_run_with_uncovered_sources_is_partial_over_rest(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.agent import router as agent_router
        from app.api.workflow import set_workflow_service

        runtime = runtime_for()
        service = make_service(runtime)
        set_workflow_service(service)
        app = FastAPI()
        app.include_router(agent_router, prefix="/api/v1")
        client = TestClient(app)
        try:
            response = client.post(
                "/api/v1/agent/runs",
                json={
                    "message": "휴가 정책 정리", "execution_mode": "workflow",
                    "capabilities": ["workspace.rag.search"],
                    "workflow": {
                        "workspace_id": "ws-1",
                        "sources": [{"kind": "workspace_file", "id": "f1"}],
                        "params": {"workspace.rag.search": {"query": "휴가"}},
                    },
                },
            )
            body = response.json()
            assert response.status_code in (200, 202), body
            assert body["executor"] == "workflow"
            assert body["workflow_status"] == "completed"
            assert body["status"] == "partial"
            assert body["evidence_coverage"]["complete"] is False
        finally:
            set_workflow_service(None)


# ======================================================================================
# R2.1 (AGPilot0006 98113bc) readiness — document-scoped RAG endpoint mapping
# ======================================================================================
class TestFix03R21Readiness:
    async def test_the_agtools_document_scoped_search_endpoint_is_used(self):
        transport = _RecordingTransport()
        adapter = RuntimeOfficeAdapter(
            "https://agtools.internal", transport=transport,
            workspace_enabled=lambda _service: True,
            workspace_verifier=lambda _ws, _scope: None,
            endpoint_overrides=RuntimeOfficeAdapter.AGTOOLS_ENDPOINT_OVERRIDES,
        )
        await adapter.invoke(
            "workspace.rag.search",
            {"workspace_id": "ws-1", "doc_id": "doc 1", "query": "pricing"},
            call_scope=_scope(),
        )
        url = transport.calls[0]["url"]
        assert url == "https://agtools.internal/api/v1/documents/doc%201/search"
        assert transport.calls[0]["payload"]["params"]["doc_id"] == "doc 1"

    async def test_a_missing_path_parameter_is_reported(self):
        adapter = RuntimeOfficeAdapter(
            "https://agtools.internal", transport=_RecordingTransport(),
            workspace_enabled=lambda _service: True,
            workspace_verifier=lambda _ws, _scope: None,
            endpoint_overrides=RuntimeOfficeAdapter.AGTOOLS_ENDPOINT_OVERRIDES,
        )
        with pytest.raises(OfficeAdapterError) as excinfo:
            await adapter.invoke(
                "workspace.rag.search", {"workspace_id": "ws-1", "query": "x"}, call_scope=_scope(),
            )
        assert excinfo.value.code == "missing_parameter"
