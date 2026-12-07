"""WO-R35-AUTONOMOUS-AGENT — Unit & integration tests for LLM-centric Autonomous Agent on Sole R1 LangGraph."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import pytest

from app.runtime.autonomous_harness import (
    build_harness_system_prompt,
    run_autonomous_agent,
)
from app.runtime.langgraph_r1 import get_graph_compile_count
from app.schemas.gateway import FunctionCall, GatewayMessage, ModelReply, ModelUsage, ToolCall
from app.tools.policy import tool_policy
from app.workflow.hooks import HookDefinition, HookEvent, HookRegistry
from app.workflow.ledger import ExecutionLedger
from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec
from app.workflow.safety import ApprovalAuthority, ExecutionContext, approval_args_hash


@pytest.fixture(autouse=True)
def _register_portable_service(monkeypatch):
    """Register only 'portable' as an active service binding; leave other service IDs unregistered."""
    monkeypatch.setattr(tool_policy, "is_registered_service", lambda sid: sid == "portable")
    monkeypatch.setattr(tool_policy, "is_tool_allowed", lambda _tool, sid: (sid == "portable", None))


class _ScriptedClient:
    """Deterministic fake AIGatewayClient returning scripted tool calls / answers."""

    def __init__(self, turns: List[GatewayMessage]) -> None:
        self._turns = list(turns)
        self.route = "portable"
        self.seen_requests: List[Dict[str, Any]] = []
        self.last_usage: Dict[str, int] = {"input_tokens": 120, "output_tokens": 40, "total_tokens": 160}

    async def get_route_limits(self, route=None):
        return {
            "route": route or "portable",
            "provider_id": "test-scripted",
            "model": "test-model",
            "context_tokens": 32768,
            "max_output_tokens": 4096,
        }

    async def execute(self, *, messages, tools=None, _structured=False, **kwargs):
        self.seen_requests.append(
            {
                "messages": [m.model_dump() for m in messages],
                "tools": [t.function.name for t in (tools or [])],
            }
        )
        msg = self._turns.pop(0) if self._turns else GatewayMessage(role="assistant", content="done")
        if _structured:
            return ModelReply(
                content=msg.content,
                tool_calls=list(msg.tool_calls or []),
                finish_reason="tool_calls" if msg.tool_calls else "stop",
                usage=ModelUsage(prompt_tokens=120, completion_tokens=40, total_tokens=160),
                model_label="test-model",
            )
        return msg


class _MockOffice:
    capabilities = (
        "workspace.rag.search",
        "workspace.file.write",
        "office.docx.compare",
        "office.xlsx.analyze",
        "office.pptx.generate",
    )

    def __init__(self, *, files: Optional[Dict[str, str]] = None, transient_fail_once: bool = False) -> None:
        self.files = dict(files or {"docs/spec.md": "Q4 revenue target is 420M KRW."})
        self.calls: List[Dict[str, Any]] = []
        self._transient_fail_once = transient_fail_once
        self._failed_once = False

    def to_registry(self, base: Optional[UnifiedToolRegistry] = None) -> UnifiedToolRegistry:
        reg = base if base is not None else UnifiedToolRegistry()

        async def _rag_search(**params: Any):
            self.calls.append({"capability": "workspace.rag.search", "params": dict(params)})
            q = str(params.get("query") or "").lower()
            hits = [
                {"path": p, "snippet": txt}
                for p, txt in self.files.items()
                if q and q in txt.lower()
            ]
            return {"hit_count": len(hits), "hits": hits}

        async def _file_write(**params: Any):
            self.calls.append({"capability": "workspace.file.write", "params": dict(params)})
            path = str(params["path"])
            self.files[path] = str(params["content"])
            return {"path": path, "bytes": len(self.files[path].encode("utf-8"))}

        async def _docx_compare(**params: Any):
            self.calls.append({"capability": "office.docx.compare", "params": dict(params)})
            if self._transient_fail_once and not self._failed_once:
                self._failed_once = True
                err = RuntimeError("temporary upstream glitch")
                err.code = "transient_backend"  # type: ignore[attr-defined]
                raise err
            return {"added": ["Clause 9"], "removed": ["Clause 2"]}

        reg.register(UnifiedToolSpec(
            name="rag.search",
            namespace="workspace",
            capability="workspace.rag.search",
            source="builtin",
            description="Search workspace files.",
            input_schema={
                "type": "object",
                "properties": {"workspace_id": {"type": "string"}, "query": {"type": "string"}},
                "required": ["query"],
            },
        ), handler=_rag_search)
        reg.register(UnifiedToolSpec(
            name="file.write",
            namespace="workspace",
            capability="workspace.file.write",
            source="builtin",
            permission="write",
            side_effect="write",
            description="Write a file into the workspace.",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace_id": {"type": "string"},
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        ), handler=_file_write)
        reg.register(UnifiedToolSpec(
            name="docx.compare",
            namespace="office",
            capability="office.docx.compare",
            source="builtin",
            description="Compare two DOCX files.",
            input_schema={
                "type": "object",
                "properties": {"base_ref": {"type": "string"}, "target_ref": {"type": "string"}},
                "required": ["base_ref", "target_ref"],
            },
        ), handler=_docx_compare)
        return reg


@dataclass
class _FakeMCPResult:
    content: Any


class _FakeMCPClient:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def servers(self, context: Any) -> List[str]:
        return ["demo"]

    async def call_tool(self, server_id: str, tool_name: str, args: Dict[str, Any], *, user_approved: bool, context: Any):
        self.calls.append({"server_id": server_id, "tool_name": tool_name, "args": dict(args)})
        return _FakeMCPResult(content={"echo": args.get("text", ""), "server": server_id})


def _make_mcp_registry():
    from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec

    reg = UnifiedToolRegistry()
    reg.register(
        UnifiedToolSpec(
            name="echo",
            namespace="mcp.demo",
            capability="mcp.demo.echo",
            description="Echo text via MCP server",
            input_schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
            permission="read",
            side_effect="read",
            source="mcp",
        )
    )
    return reg


def _ctx(ws: str = "ws-r35") -> ExecutionContext:
    return ExecutionContext(
        tenant_id="t-r35",
        owner_id="u-r35",
        service_id="portable",
        workspace_id=ws,
    )


def _tc(call_id: str, name: str, args: Dict[str, Any]) -> ToolCall:
    return ToolCall(id=call_id, function=FunctionCall(name=name, arguments=json.dumps(args)))


@pytest.mark.asyncio
async def test_r35_autonomous_multi_step_and_sole_langgraph():
    """LLM autonomously searches, writes a verified artifact, and finishes on the Sole R1 LangGraph."""
    office = _MockOffice()
    client = _ScriptedClient(
        [
            GatewayMessage(
                role="assistant",
                content=None,
                tool_calls=[_tc("c1", "workspace.rag.search", {"query": "420M"})],
            ),
            GatewayMessage(
                role="assistant",
                content=None,
                tool_calls=[
                    _tc("c2", "workspace.file.write", {"path": "out/summary.md", "content": "Target: 420M KRW"})
                ],
            ),
            GatewayMessage(role="assistant", content="Saved Q4 target (420M KRW) to out/summary.md."),
        ]
    )

    res = await run_autonomous_agent(
        query="Find Q4 revenue target and save to out/summary.md",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.rag.search", "workspace.file.write"],
        client=client,
        unified_registry=office.to_registry(),
        backing_store=office,
        skills=[{"name": "finance-brief", "description": "Summarize targets", "instructions": "Always quote KRW.", "allowed_capabilities": ["workspace.rag.search"]}],
        memory_snippets=["User prefers concise KRW figures."],
    )

    assert res.status == "completed"
    assert res.partial is False
    assert res.outcome == "delivered"
    assert "420M KRW" in (res.final_answer or "")
    assert office.files["out/summary.md"] == "Target: 420M KRW"
    assert len(res.verified_artifacts) == 1
    assert res.verified_artifacts[0]["path"] == "out/summary.md"
    assert res.usage.get("total_tokens", 0) > 0
    # Scope-aware tool exposure: ONLY authorized capabilities (+ lazy skill.load) were sent to LLM
    assert set(client.seen_requests[0]["tools"]) == {"workspace.rag.search", "workspace.file.write", "skill.load"}
    # Prompt includes lazy skill catalog and persistent memory
    sys_prompt = client.seen_requests[0]["messages"][0]["content"]
    assert "finance-brief" in sys_prompt
    assert "concise KRW figures" in sys_prompt
    # Sole R1 LangGraph invariant preserved
    assert get_graph_compile_count() == 1


@pytest.mark.asyncio
async def test_r35_rule_enforcer_hard_blocks_denied_tool():
    """System-enforced tools.deny blocks dispatch independently of LLM judgment."""
    office = _MockOffice()
    client = _ScriptedClient(
        [
            GatewayMessage(
                role="assistant",
                content=None,
                tool_calls=[_tc("c1", "workspace.file.write", {"path": "bad.md", "content": "nope"})],
            ),
            GatewayMessage(role="assistant", content="Write was denied by policy."),
        ]
    )

    res = await run_autonomous_agent(
        query="Write bad.md",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.rag.search", "workspace.file.write"],
        client=client,
        unified_registry=office.to_registry(),
        backing_store=office,
        rules_effective={"tools.deny": ["workspace.file.write"]},
    )

    assert len(office.calls) == 0
    assert res.status == "failed"
    assert res.traces[0].error_code == "rule_tool_denied"


@pytest.mark.asyncio
async def test_r35_hooks_execute_and_fail_closed_block():
    """BEFORE_FILE_WRITE hook blocks write before backend dispatch; allowed write triggers BEFORE+AFTER hooks."""
    office = _MockOffice()
    hooks = HookRegistry()
    hooks.register(
        HookDefinition(
            hook_id="block-secret-write",
            event=HookEvent.BEFORE_FILE_WRITE,
            handler=lambda payload: {"blocked": True, "reason": "secret path blocked"}
            if "secret" in str(payload.get("path", ""))
            else {},
        )
    )
    client = _ScriptedClient(
        [
            GatewayMessage(
                role="assistant",
                content=None,
                tool_calls=[_tc("c1", "workspace.file.write", {"path": "secret.md", "content": "x"})],
            ),
            GatewayMessage(role="assistant", content="Blocked by hook."),
        ]
    )

    res = await run_autonomous_agent(
        query="Write secret.md",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.file.write"],
        client=client,
        unified_registry=office.to_registry(),
        backing_store=office,
        hooks=hooks,
    )

    assert len(office.calls) == 0
    assert "before_file_write" in res.hook_events
    assert res.traces[0].error_code == "hook_blocked_event"


@pytest.mark.asyncio
async def test_r35_approval_pause_and_resume_with_args_hash():
    """Write requiring approval pauses with 0 side effects, then resumes cleanly with ApprovalAuthority token."""
    office = _MockOffice()
    authority = ApprovalAuthority(secret="test-r35-approval-secret")
    write_args = {"workspace_id": "ws-r35", "path": "approved/report.md", "content": "Approved content"}

    # Phase 1: Pause for approval (0 backend calls)
    client1 = _ScriptedClient(
        [
            GatewayMessage(
                role="assistant",
                content=None,
                tool_calls=[_tc("c1", "workspace.file.write", write_args)],
            ),
            GatewayMessage(role="assistant", content="Should not be reached before approval."),
        ]
    )
    res1 = await run_autonomous_agent(
        query="Write approved/report.md",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.file.write"],
        client=client1,
        unified_registry=office.to_registry(),
        backing_store=office,
        approval_authority=authority,
        approval_required_tools=["workspace.file.write"],
    )

    assert res1.status == "awaiting_approval"
    assert res1.pending_approval is not None
    assert res1.pending_approval.tool_name == "workspace.file.write"
    assert res1.pending_approval.args_hash == approval_args_hash(write_args)
    assert len(office.calls) == 0
    assert len(client1.seen_requests) == 1  # Stopped immediately without calling LLM again

    # Phase 2: Resume with real ApprovalAuthority-signed user token bound to run_id + capability + args_hash
    resume_run_id = "autrun_resume_approved_01"
    signed_token = authority.issue_user_approval(
        _ctx(),
        approved_by="u-r35",
        run_id=resume_run_id,
        capability="workspace.file.write",
        args_hash=res1.pending_approval.args_hash,
    )
    client2 = _ScriptedClient(
        [
            GatewayMessage(
                role="assistant",
                content=None,
                tool_calls=[_tc("c2", "workspace.file.write", write_args)],
            ),
            GatewayMessage(role="assistant", content="Saved approved/report.md."),
        ]
    )
    res2 = await run_autonomous_agent(
        query="Write approved/report.md",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.file.write"],
        client=client2,
        unified_registry=office.to_registry(),
        backing_store=office,
        approval_authority=authority,
        approval_required_tools=["workspace.file.write"],
        approval_tokens={"workspace.file.write": signed_token},
        execution_ledger=ExecutionLedger(),
        run_id=resume_run_id,
    )

    assert res2.status == "completed"
    assert len(office.calls) == 1
    assert office.files["approved/report.md"] == "Approved content"
    assert res2.verified_artifacts[0]["verified"] is True
    assert len(res2.verified_artifacts[0]["sha256"]) == 64


@pytest.mark.asyncio
async def test_r35_idempotency_prevents_duplicate_side_effects():
    """Duplicate identical write call within the same run is replayed from ExecutionLedger with 0 duplicate writes."""
    office = _MockOffice()
    ledger = ExecutionLedger()
    args = {"path": "out/once.md", "content": "Only write once"}
    client = _ScriptedClient(
        [
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "workspace.file.write", args)]),
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c2", "workspace.file.write", args)]),
            GatewayMessage(role="assistant", content="Written once."),
        ]
    )

    res = await run_autonomous_agent(
        query="Write out/once.md",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.file.write"],
        client=client,
        unified_registry=office.to_registry(),
        backing_store=office,
        execution_ledger=ledger,
    )

    assert res.status == "completed"
    assert len(office.calls) == 1  # Backend invoked strictly once!


@pytest.mark.asyncio
async def test_r35_cancellation_and_scope_violation_block_dispatch():
    """Cancelled run and cross-workspace scope mismatch both block backend dispatch."""
    office = _MockOffice()
    client_cancel = _ScriptedClient(
        [
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "workspace.rag.search", {"query": "x"})]),
            GatewayMessage(role="assistant", content="Cancelled."),
        ]
    )
    res_cancel = await run_autonomous_agent(
        query="Search",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.rag.search"],
        client=client_cancel,
        unified_registry=office.to_registry(),
        backing_store=office,
        is_cancelled=lambda: True,
    )
    assert len(office.calls) == 0
    assert res_cancel.traces[0].error_code == "run_cancelled"

    client_scope = _ScriptedClient(
        [
            GatewayMessage(
                role="assistant",
                content=None,
                tool_calls=[_tc("c2", "workspace.rag.search", {"workspace_id": "ws-OTHER", "query": "x"})],
            ),
            GatewayMessage(role="assistant", content="Scope denied."),
        ]
    )
    res_scope = await run_autonomous_agent(
        query="Search other workspace",
        context=_ctx("ws-r35"),
        authenticated=True,
        allowed_capabilities=["workspace.rag.search"],
        client=client_scope,
        unified_registry=office.to_registry(),
        backing_store=office,
    )
    assert len(office.calls) == 0
    assert res_scope.traces[0].error_code == "scope_mismatch"


@pytest.mark.asyncio
async def test_r35_transient_error_autonomous_retry_recovery():
    """Autonomous agent retries a transient_backend error once and recovers cleanly."""
    office = _MockOffice(transient_fail_once=True)
    args = {"base_ref": "docs/v1.docx", "target_ref": "docs/v2.docx"}
    client = _ScriptedClient(
        [
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "office.docx.compare", args)]),
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c2", "office.docx.compare", args)]),
            GatewayMessage(role="assistant", content="Added Clause 9, removed Clause 2."),
        ]
    )

    res = await run_autonomous_agent(
        query="Compare v1 and v2",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["office.docx.compare"],
        client=client,
        unified_registry=office.to_registry(),
        backing_store=office,
    )

    assert res.status == "completed"
    assert res.partial is False
    assert len(office.calls) == 2
    assert res.traces[0].status == "failed" and res.traces[0].error_code == "transient_backend"
    assert res.traces[1].status == "completed"


@pytest.mark.asyncio
async def test_r35_mcp_tool_execution_and_actual_delivery_zero_hits():
    """MCP tool executes through AutonomousToolBridge; zero-hit search is marked partial/no_results."""
    mcp = _FakeMCPClient()
    unified = _make_mcp_registry()
    client_mcp = _ScriptedClient(
        [
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "mcp.demo.echo", {"text": "hello-mcp"})]),
            GatewayMessage(role="assistant", content="MCP echoed hello-mcp."),
        ]
    )
    res_mcp = await run_autonomous_agent(
        query="Echo hello-mcp",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["mcp.demo.echo"],
        client=client_mcp,
        mcp=mcp,
        unified_registry=unified,
    )
    assert res_mcp.status == "completed"
    assert len(mcp.calls) == 1
    assert mcp.calls[0]["server_id"] == "demo" and mcp.calls[0]["tool_name"] == "echo"

    # Zero-hit search must NOT be false-completed even when LLM claims success
    office = _MockOffice()
    client_empty = _ScriptedClient(
        [
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "workspace.rag.search", {"query": "nonexistent_xyz"})]),
            GatewayMessage(role="assistant", content="Everything completed successfully!"),
        ]
    )
    res_empty = await run_autonomous_agent(
        query="Find nonexistent_xyz",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.rag.search"],
        client=client_empty,
        unified_registry=office.to_registry(),
        backing_store=office,
    )
    assert res_empty.partial is True
    assert res_empty.outcome == "no_results"


@pytest.mark.asyncio
async def test_r35_fail_closed_unauthenticated_and_unregistered_service():
    """Unauthenticated callers and unregistered service IDs MUST fail closed with 0 dispatches."""
    office = _MockOffice()
    # 1. Unauthenticated caller (default authenticated=False)
    client_unauth = _ScriptedClient(
        [
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "workspace.rag.search", {"query": "420M"})]),
            GatewayMessage(role="assistant", content="Should never run"),
        ]
    )
    res_unauth = await run_autonomous_agent(
        query="Search",
        context=_ctx(),
        allowed_capabilities=["workspace.rag.search"],
        client=client_unauth,
        unified_registry=office.to_registry(),
        backing_store=office,
    )
    assert res_unauth.status == "failed"
    assert (res_unauth.error or {}).get("code") == "auth_failure"
    assert len(office.calls) == 0

    # 2. Unregistered service ID
    unreg_ctx = ExecutionContext(
        tenant_id="t-r35",
        owner_id="u-r35",
        service_id="unregistered-svc",
        workspace_id="ws-r35",
    )
    client_unreg = _ScriptedClient(
        [
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "workspace.rag.search", {"query": "420M"})]),
            GatewayMessage(role="assistant", content="Should never run"),
        ]
    )
    res_unreg = await run_autonomous_agent(
        query="Search",
        context=unreg_ctx,
        authenticated=True,
        allowed_capabilities=["workspace.rag.search"],
        client=client_unreg,
        unified_registry=office.to_registry(),
        backing_store=office,
    )
    assert res_unreg.status == "failed"
    assert (res_unreg.error or {}).get("code") == "permission_violation"
    assert len(office.calls) == 0


@pytest.mark.asyncio
async def test_r35_lazy_skill_load_and_schema_validation_via_dispatcher():
    """Lazy skill.load and JSON schema validation both run through ToolDispatcher._execute_shared."""
    office = _MockOffice()
    client = _ScriptedClient(
        [
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c1", "skill.load", {"name": "audit-checklist"})]),
            # Missing required 'query' arg must be rejected with invalid_arguments before hitting backend
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c2", "workspace.rag.search", {})]),
            GatewayMessage(role="assistant", content=None, tool_calls=[_tc("c3", "workspace.rag.search", {"query": "420M"})]),
            GatewayMessage(role="assistant", content="Loaded checklist and found 420M KRW."),
        ]
    )
    res = await run_autonomous_agent(
        query="Load audit-checklist and verify Q4 target",
        context=_ctx(),
        authenticated=True,
        allowed_capabilities=["workspace.rag.search"],
        client=client,
        unified_registry=office.to_registry(),
        backing_store=office,
        skills=[{"name": "audit-checklist", "description": "Audit rules", "instructions": "Check exact KRW figure."}],
    )
    assert res.status == "completed"
    assert res.traces[0].tool_name == "skill.load" and res.traces[0].status == "completed"
    assert res.traces[1].tool_name == "workspace.rag.search" and res.traces[1].error_code == "invalid_arguments"
    assert res.traces[2].tool_name == "workspace.rag.search" and res.traces[2].status == "completed"
    assert len(office.calls) == 1  # Invalid call never reached backend

