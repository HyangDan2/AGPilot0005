"""WO-B01-S05-UAT-HF02-CLOSE-03 · FIX-07~FIX-11 contract tests."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.auth import ExecutionScope
from app.runtime.event_bus import RunEventBus
from app.schemas.events import SSEEvent
from app.workspace.runtime import get_runtime as get_workspace_runtime
from tests.test_b01_s02_u21_attachment_registry import agtools  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
FE_ROOT = Path(os.environ.get("HDAI_FE_ROOT") or REPO.parent / "AGPilot0011")


def _frames(raw: str) -> list[dict]:
    out = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        frame = {"id": None, "event": None, "data": None}
        for line in block.split("\n"):
            if line.startswith("id:"):
                frame["id"] = line[3:].strip()
            elif line.startswith("event:"):
                frame["event"] = line[6:].strip()
            elif line.startswith("data:"):
                frame["data"] = json.loads(line[5:].strip())
        out.append(frame)
    return out


# --- FIX-07: SSE id field & approval lifecycle ---------------------------------------------

def test_fix07_sse_frame_carries_standard_id_equal_to_json_event_id():
    evt = SSEEvent(run_id="run-x", event_id="run-x-7", event="run.awaiting_approval", status="awaiting_approval",
                   data={"approval_id": "ap-1"})
    raw = evt.to_sse()
    assert raw.startswith("id: run-x-7\nevent: run.awaiting_approval\n")
    (frame,) = _frames(raw)
    assert frame["id"] == frame["data"]["event_id"] == "run-x-7"
    assert frame["data"]["run_id"] == "run-x"


async def test_fix07_resume_rearms_stream_so_early_reconnect_waits_for_resumed_events():
    import asyncio

    bus = RunEventBus("run-r")
    bus.publish("run.started", "running", {})
    pause = bus.publish_pause("run.awaiting_approval", "awaiting_approval", {"approval_id": "a"})
    # Before the decision, reconnecting with the pause cursor closes at once (nothing to wait for).
    closed = [f async for f in bus.open_stream(last_event_id=pause.event_id)]
    assert closed == []
    # After the decision, an early reconnect waits for the resumed run instead of closing empty.
    bus.resume_pause()
    gen = bus.open_stream(last_event_id=pause.event_id)
    nxt = asyncio.ensure_future(gen.__anext__())
    await asyncio.sleep(0.05)
    assert not nxt.done()
    bus.publish("tool.completed", "running", {"tool_name": "workspace.create_file"})
    frame = await asyncio.wait_for(nxt, 2)
    seq = int(pause.event_id.rsplit("-", 1)[1])
    assert frame.startswith(f"id: run-r-{seq + 1}\n")
    bus.publish_terminal("run.completed", "completed", {})
    rest = [f async for f in gen]
    assert rest and "run.completed" in rest[-1]


def _approval_env(monkeypatch, label: str, script):
    from app.workflow.authorization import RuleEnforcer
    from app.workflow.hooks import HookRegistry
    from app.workflow.ledger import ExecutionLedger
    from app.workflow.omni import OmniRuntimeBridge
    from app.workflow.registry import UnifiedToolRegistry, register_native_builtins
    from app.workflow.safety import ApprovalAuthority
    from app.workspace.tools import install_workspace_tools
    from tests.test_r35_fix002_a2_http_gate import _ScriptedGatewayClient, _install_gateway

    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "*")
    manager = get_workspace_runtime().manager
    alice = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    ws_id = manager.create_workspace(alice, f"close03-{label}").workspace_id
    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    install_workspace_tools(reg)
    service = SimpleNamespace(
        tool_policy=None,
        office_availability=lambda: {},
        runtime=SimpleNamespace(
            registry=reg, mcp=None, hooks=HookRegistry(), skills=None, rules=RuleEnforcer({}),
            office=None, approvals=ApprovalAuthority(f"close03-{label}-secret", default_ttl_seconds=300),
            execution_ledger=ExecutionLedger(),
        ),
    )
    bridge = OmniRuntimeBridge(service)
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)
    _install_gateway(monkeypatch, _ScriptedGatewayClient(script))
    return manager, alice, ws_id


async def test_fix07_actual_backend_sse_approval_roundtrip_and_fe_parser_contract(monkeypatch, tmp_path):
    """Real AGCore SSE bytes: run -> awaiting_approval -> approve -> Last-Event-ID replay -> write -> completed.

    The captured bytes are then fed, unchanged, to the real Frontend parser (``agentClient.ts``).
    """
    import httpx
    from app.main import app
    from tests.test_b01_s04_control import call, reply
    from tests.test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status

    manager, alice, ws_id = _approval_env(monkeypatch, "sse", [
        reply(call("call_wf_1", "workspace.create_file", path="approved.md", content="hello approval")),
        reply(content="approved.md 파일을 만들었습니다."),
    ])
    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        first = await client.post("/api/v1/agent/runs", headers={**headers, "Accept": "text/event-stream"}, json={
            "message": "approved.md 파일을 만들어 줘.", "workspace_id": ws_id, "conversation_id": "conv-sse-1",
            "stream": True,
        })
        assert first.status_code == 200, first.text
        assert first.headers["content-type"].startswith("text/event-stream")
        raw_first = first.text
        frames = _frames(raw_first)
        assert frames and all(f["id"] and f["id"] == f["data"]["event_id"] for f in frames)
        run_id = frames[0]["data"]["run_id"]
        assert all(f["id"].startswith(f"{run_id}-") for f in frames)
        pause = frames[-1]
        assert pause["event"] == "run.awaiting_approval"
        gate = pause["data"]
        assert gate["approval_id"] and gate["args_hash"] and gate["tool_name"] == "workspace.create_file"
        assert not any(f.name == "approved.md" for f in manager.list_files(ws_id, alice, recursive=True))

        # Refresh path: the authoritative pending approval matches the streamed one field-for-field.
        snap = (await client.get(f"/api/v1/agent/runs/{run_id}", headers=headers)).json()
        assert snap["status"] == "awaiting_approval"
        for key in ("approval_id", "args_hash", "tool_name", "target_path", "expires_at"):
            assert snap["pending_approval"][key] == gate[key]

        # Another user cannot decide this approval.
        other = _auth_headers(tenant="tenant-a", user="mallory", service="hd2ai-beta")
        stolen = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=other, json={
            "decision": "approve", "expected_approval_id": gate["approval_id"], "expected_args_hash": gate["args_hash"]})
        assert stolen.status_code in (403, 404)

        approved = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
            "decision": "approve", "tool_name": gate["tool_name"], "expected_approval_id": gate["approval_id"],
            "expected_args_hash": gate["args_hash"]})
        assert approved.status_code == 200, approved.text
        # A second click on the same approval is refused and writes nothing more.
        again = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
            "decision": "approve", "tool_name": gate["tool_name"], "expected_approval_id": gate["approval_id"],
            "expected_args_hash": gate["args_hash"]})
        assert again.status_code == 409

        replay = await client.get(f"/api/v1/agent/runs/{run_id}/events",
                                  headers={**headers, "Last-Event-ID": pause["id"]})
        assert replay.status_code == 200
        raw_replay = replay.text
        rframes = _frames(raw_replay)
        assert rframes and rframes[-1]["event"] == "run.completed", raw_replay[-400:]
        seqs = [int(f["id"].rsplit("-", 1)[1]) for f in rframes]
        assert seqs == sorted(seqs) and seqs[0] > int(pause["id"].rsplit("-", 1)[1])
        final = await _wait_for_status(client, run_id, headers, {"completed"})
        assert final["status"] == "completed"
    written = [f for f in manager.list_files(ws_id, alice, recursive=True) if f.name == "approved.md"]
    assert len(written) == 1

    capture = tmp_path / "capture.json"
    capture.write_text(json.dumps({"first": raw_first, "replay": raw_replay, "run_id": run_id,
                                   "approval_id": gate["approval_id"], "args_hash": gate["args_hash"]}),
                       encoding="utf-8")
    harness = FE_ROOT / "hd2ai-beta" / "tests" / "agcore-sse-contract.harness.mjs"
    node = shutil.which("node")
    if not (harness.exists() and node and (FE_ROOT / "hd2ai-beta" / "node_modules" / "typescript").exists()):
        pytest.skip("Frontend checkout with node_modules not available for the cross-repo parser contract")
    out = subprocess.run([node, str(harness), str(capture)], capture_output=True, text=True, timeout=60,
                         cwd=str(FE_ROOT / "hd2ai-beta"))
    assert out.returncode == 0, out.stdout + out.stderr
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["approval_id"] == gate["approval_id"]
    assert result["decision_body"]["expected_approval_id"] == gate["approval_id"]
    assert result["decision_body"]["expected_args_hash"] == gate["args_hash"]
    assert result["reconnect_last_event_id"] == pause["id"]
    assert result["status"] == "completed"
    assert "approved.md" in result["answer"]


async def test_fix07_expired_approval_cannot_be_approved_and_writes_nothing(monkeypatch):
    import httpx
    from app.main import app
    from tests.test_b01_s04_control import call, reply
    from tests.test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status

    manager, alice, ws_id = _approval_env(monkeypatch, "expire", [
        reply(call("call_wf_1", "workspace.create_file", path="late.md", content="late")),
    ])
    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "late.md", "workspace_id": ws_id, "conversation_id": "conv-exp-1"})
        run_id = started.json()["run_id"]
        paused = await _wait_for_status(client, run_id, headers, {"awaiting_approval"})
        pa = paused["pending_approval"]
        from app.runtime.runner import runner
        session = runner.get_session(run_id)
        session.approval_expires_at = 1.0  # already in the past
        late = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
            "decision": "approve", "tool_name": pa["tool_name"], "expected_approval_id": pa["approval_id"],
            "expected_args_hash": pa["args_hash"]})
        assert late.status_code == 409 and "approval_expired" in late.text
    assert not any(f.name == "late.md" for f in manager.list_files(ws_id, alice, recursive=True))


# --- FIX-08: Evidence restore stabilisation ------------------------------------------------

def _tool_msg(call_id, name, content):
    from app.schemas.gateway import GatewayMessage
    return GatewayMessage(role="tool", name=name, tool_call_id=call_id, content=content)


def _assistant_calls(*ids):
    from app.schemas.gateway import FunctionCall, GatewayMessage, ToolCall
    return GatewayMessage(role="assistant", content="", tool_calls=[
        ToolCall(id=i, function=FunctionCall(name="system.echo", arguments="{}")) for i in ids])


def _receipt_for(call_id, content, reference):
    import hashlib
    return {"reference": reference, "sha256": hashlib.sha256(content.encode()).hexdigest(), "revision": 1,
            "size_bytes": len(content.encode()), "tool": "system.echo", "tool_call_id": call_id}


def test_fix08_projection_keeps_originals_and_restored_slices_when_context_fits():
    from app.runtime import tool_evidence
    big = "x" * 20000
    restored = json.dumps({"evidence": _receipt_for("c1", big, "ev-1"), "offset": 0, "next_offset": 4000,
                           "text": big[:4000]})
    messages = [_assistant_calls("c1"), _tool_msg("c1", "system.echo", big),
                _assistant_calls("r1"), _tool_msg("r1", tool_evidence.RESTORE, restored),
                _assistant_calls("c2"), _tool_msg("c2", "math.calculate", "4")]
    receipts = [_receipt_for("c1", big, "ev-1")]
    report = {}
    out = tool_evidence.project(messages, receipts, fits=lambda _m: True, report=report)
    assert [m.content for m in out] == [m.content for m in messages]   # nothing offloaded
    assert report["hidden_receipts"] == [] and report["offloaded_restore_calls"] == []


def test_fix08_projection_under_pressure_offloads_oldest_original_first_and_keeps_pagination():
    from app.runtime import tool_evidence
    a, b = "a" * 20000, "b" * 20000
    page = json.dumps({"evidence": _receipt_for("c1", a, "ev-a"), "offset": 0, "next_offset": 4000, "text": a[:4000]})
    messages = [_assistant_calls("c1"), _tool_msg("c1", "system.echo", a),
                _assistant_calls("c2"), _tool_msg("c2", "system.echo", b),
                _assistant_calls("r1"), _tool_msg("r1", tool_evidence.RESTORE, page),
                _assistant_calls("c3"), _tool_msg("c3", "math.calculate", "4")]
    receipts = [_receipt_for("c1", a, "ev-a"), _receipt_for("c2", b, "ev-b")]
    size = lambda msgs: sum(len(m.content or "") for m in msgs)  # noqa: E731
    report = {}
    out = tool_evidence.project(messages, receipts, fits=lambda m: size(m) <= 30000, report=report)
    assert json.loads(out[1].content) == {"original_evidence": receipts[0]}  # oldest original offloaded
    assert out[3].content == b                                              # newer original kept
    assert out[5].content == page                                           # restored slice kept
    assert [r["reference"] for r in report["hidden_receipts"]] == ["ev-a"]
    # Severe pressure: the slice is offloaded too, keeping its range and next_offset.
    report = {}
    out = tool_evidence.project(messages, receipts, fits=lambda m: size(m) <= 1000, report=report)
    stub = json.loads(out[5].content)
    assert stub["restored_range"] == [0, 4000] and stub["next_offset"] == 4000
    assert report["offloaded_restore_calls"] == ["r1"]


async def test_fix08_multi_page_restore_survives_intermediate_calls_and_blocks_redundant_range(monkeypatch, tmp_path):
    import httpx
    from app.main import app
    from app.runtime import tool_evidence
    from tests.test_b01_s04_control import call, reply, setup
    from tests.test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status
    import hashlib

    monkeypatch.setenv("AGCORE_CONVERSATION_ARCHIVE_DB", str(tmp_path / "session.sqlite3"))
    original = "".join(f"line {i:05d} evidence body for paging checks\n" for i in range(1500))  # ~66 KB

    async def echo(text):
        return {"message": original}

    monkeypatch.setattr("app.tools.builtin.system.echo", echo)
    monkeypatch.setattr(tool_evidence, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex="fix08fixed")))
    envelope = json.dumps({"message": original}, ensure_ascii=False)
    digest = hashlib.sha256(envelope.encode()).hexdigest()
    ref = dict(reference="ev-fix08fixed", revision=1, sha256=digest)
    _, prompts = setup(monkeypatch, [
        reply(call("orig", "system.echo", text="fixture")),
        reply(call("p1", tool_evidence.RESTORE, **ref, offset=0, limit=4000)),
        reply(call("calc", "math.calculate", expression="2+2")),
        reply(call("p1again", tool_evidence.RESTORE, **ref, offset=0, limit=4000)),
        reply(call("p2", tool_evidence.RESTORE, **ref, offset=4000, limit=4000)),
        reply(content="Two pages summarised."),
    ])
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers,
                                    json={"message": "Read the large result page by page.", "conversation_id": "fix08"})
        assert started.status_code == 202, started.text
        final = await _wait_for_status(client, started.json()["run_id"], headers, {"completed", "failed"}, timeout=20)
    assert final["status"] == "completed", (final.get("error"), final.get("traces"))
    traces = {t["tool_call_id"]: t for t in final["traces"]}
    assert traces["p1"]["status"] == "completed" and traces["p2"]["status"] == "completed"
    assert traces["p1again"]["status"] == "completed"
    last = prompts[-1]["messages"]
    tool_texts = {m.tool_call_id: m.content for m in last if m.role == "tool"}
    # The original is offloaded under pressure, but both restored pages are still in the prompt.
    assert json.loads(tool_texts["orig"])["original_evidence"]["reference"] == "ev-fix08fixed"
    assert json.loads(tool_texts["p1"])["text"] == envelope[:4000]
    assert json.loads(tool_texts["p2"])["text"] == envelope[4000:8000]
    again = json.loads(tool_texts["p1again"])
    assert again["already_in_context"] is True and again["held_by_tool_call_id"] == "p1" and "text" not in again


def test_fix08_invalid_receipt_reason_is_specific_and_bounded(monkeypatch, tmp_path):
    from app.runtime import tool_evidence
    from app.runtime.state import AgentState
    from app.runtime.task_state import active_task_run
    from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
    from app.workflow.registry import UnifiedToolRegistry, register_native_builtins

    monkeypatch.setenv("AGCORE_CONVERSATION_ARCHIVE_DB", str(tmp_path / "s.sqlite3"))
    registry = UnifiedToolRegistry()
    register_native_builtins(registry)
    scope = ExecutionScope("tenant-a", "alice", "agent-test", "user", True, "trusted_proxy")
    state = AgentState(run_id="r", conversation_id="c", execution_scope=scope,
                       shared_runtime=OmniToolRuntime(registry=registry), context_report={})
    content = "z" * 20000
    result = SimpleNamespace(name="system.echo", tool_call_id="call1", content=content, is_error=False)
    receipt = tool_evidence.persist(state, result, tool_evidence.snapshot(state, []))
    token = active_task_run.set(state)
    try:
        with pytest.raises(OmniToolError, match="unknown reference"):
            tool_evidence.restore_evidence("ev-missing", 1, receipt["sha256"])
        with pytest.raises(OmniToolError, match="revision/sha256 do not match"):
            tool_evidence.restore_evidence(receipt["reference"], 1, "0" * 64)
        with pytest.raises(OmniToolError, match="invalid range"):
            tool_evidence.restore_evidence(receipt["reference"], 1, receipt["sha256"], offset=999999)
        for _ in range(tool_evidence.MAX_SAME_RANGE_RESTORES):
            tool_evidence.restore_evidence(receipt["reference"], 1, receipt["sha256"], 0, 100)
        with pytest.raises(OmniToolError) as exc:
            tool_evidence.restore_evidence(receipt["reference"], 1, receipt["sha256"], 0, 100)
        assert exc.value.code == "evidence_restore_no_progress"
    finally:
        active_task_run.reset(token)


def test_fix08_non_workspace_session_attachment_evidence_persists_and_restores(agtools, monkeypatch, tmp_path):
    from app.core.attachment_registry import registry as attachment_registry
    from app.runtime import tool_evidence
    from app.runtime.state import AgentState
    from app.runtime.task_state import active_task_run
    from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
    from app.workflow.registry import UnifiedToolRegistry, register_native_builtins
    import hashlib

    monkeypatch.setenv("AGCORE_CONVERSATION_ARCHIVE_DB", str(tmp_path / "s.sqlite3"))
    registry = UnifiedToolRegistry()
    register_native_builtins(registry)
    scope = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy")
    conversation = "fix08-nonworkspace"          # no workspace binding at all
    store = attachment_registry()
    body = b"attachment bytes"
    pending = store.begin_upload(scope, conversation, display_name="a.pdf", size_bytes=len(body),
                                 detected_type="application/pdf", sha256=hashlib.sha256(body).hexdigest())
    row = store.finish_upload(pending, upstream_document_id="doc_fix08", parse_status="completed")
    ident = row["attachment_id"]
    state = AgentState(run_id="r", conversation_id=conversation, execution_scope=scope, context_report={},
                       shared_runtime=OmniToolRuntime(registry=registry), available_attachment_ids=[ident])
    text = "page text " * 3000
    result = SimpleNamespace(name="system.echo", tool_call_id="read1", content=text, is_error=False)
    receipt = tool_evidence.persist(state, result, tool_evidence.snapshot(state, [ident]))
    assert receipt, "non-workspace attachment evidence must be persisted"
    token = active_task_run.set(state)
    try:
        assert tool_evidence.restore_evidence(receipt["reference"], 1, receipt["sha256"], 0, 50)["text"] == text[:50]
        # Another conversation of the same user cannot use it; a detached attachment fails closed.
        other = state.model_copy(update={"conversation_id": "other-conv"})
        inner = active_task_run.set(other)
        try:
            with pytest.raises(OmniToolError):
                tool_evidence.restore_evidence(receipt["reference"], 1, receipt["sha256"], 0, 50)
        finally:
            active_task_run.reset(inner)
        store.set_lifecycle(scope, conversation, ident, "detached")
        with pytest.raises(OmniToolError):
            tool_evidence.restore_evidence(receipt["reference"], 1, receipt["sha256"], 50, 50)
    finally:
        active_task_run.reset(token)


# --- FIX-09: Tool exposure & optimisation policy -------------------------------------------

def _product_runtime(monkeypatch, workspace_id=None):
    from app.workflow.authorization import RuleEnforcer
    from app.workflow.hooks import HookRegistry
    from app.workflow.ledger import ExecutionLedger
    from app.workflow.omni import OmniRuntimeBridge
    from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec, register_native_builtins
    from app.workflow.safety import ApprovalAuthority
    from app.workspace.tools import install_workspace_tools

    monkeypatch.delenv("AGCORE_TOOL_EXPOSURE", raising=False)
    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    install_workspace_tools(reg)
    calls = []
    for index in range(3):
        def handler(query, index=index):
            calls.append((index, query))
            return {"hits": [f"web-{index}:{query}"]}
        reg.register(UnifiedToolSpec(
            name=f"search_{index}", namespace="web", capability=f"web.search_{index}", source="agtools",
            side_effect="read", description="Search the web for public pages. " * 8,
            input_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        ), handler=handler)
    service = SimpleNamespace(tool_policy=None, office_availability=lambda: {}, runtime=SimpleNamespace(
        registry=reg, mcp=None, hooks=HookRegistry(), skills=None, rules=RuleEnforcer({}), office=None,
        approvals=ApprovalAuthority("fix09", default_ttl_seconds=60), execution_ledger=ExecutionLedger()))
    bridge = OmniRuntimeBridge(service)
    scope = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    request = SimpleNamespace(workspace_id=workspace_id, conversation_id="conv-fix09")
    return bridge.build_tool_runtime(request, scope, {}), reg, calls


def _names(defs):
    return [d["function"]["name"] for d in defs]


async def test_fix09_direct_exposure_parity_between_workspace_and_non_workspace(monkeypatch):
    plain, reg, calls = _product_runtime(monkeypatch)
    manager = get_workspace_runtime().manager
    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "*")
    alice = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    ws_id = manager.create_workspace(alice, "fix09-ws").workspace_id
    bound, _, _ = _product_runtime(monkeypatch, workspace_id=ws_id)
    assert plain.progressive_discovery is False and plain.discovery_auto_fallback is True
    registered = {spec.qualified_name for spec in reg.all()} if hasattr(reg, "all") else None
    authorized = {s.qualified_name for s in plain.exposed_specs()}, {s.qualified_name for s in bound.exposed_specs()}
    visible = set(_names(plain.definitions())), set(_names(bound.definitions()))
    # Extension tools are visible from the very first call (no catalogue indirection).
    for name in ("web.search_0", "web.search_1", "web.search_2"):
        assert name in visible[0] and name in visible[1]
    assert "catalog.discover" not in visible[0] | visible[1]
    # The only differences are workspace-scoped capabilities.
    only_bound = visible[1] - visible[0]
    assert only_bound and all(n.startswith(("workspace.", "project.")) for n in only_bound), only_bound
    assert visible[0] <= visible[1]
    assert authorized[0] - authorized[1] == set()
    if registered is not None:
        assert visible[0] <= registered
    # Actually executable in both scopes.
    assert (await plain.execute("web.search_1", {"query": "q"}))["hits"] == ["web-1:q"]
    assert (await bound.execute("web.search_1", {"query": "q"}))["hits"] == ["web-1:q"]


async def test_fix09_auto_fallback_to_discovery_is_recorded_and_still_executes(monkeypatch):
    runtime, _, calls = _product_runtime(monkeypatch)
    estimate = lambda text: len(text) // 4  # noqa: E731
    direct = runtime.plan_exposure(estimate_tokens=estimate, context_window_tokens=200_000,
                                   input_budget_tokens=150_000, prompt_tokens=1_000)
    assert direct["mode"] == "direct" and direct["fallback_reasons"] == []
    assert direct["model_visible_tools"] == direct["authorized_tools"]
    # An unknown provider tool-count limit is never invented.
    assert direct["provider_max_tools"] is None
    tight = runtime.plan_exposure(estimate_tokens=estimate, context_window_tokens=2_000,
                                  input_budget_tokens=150_000, prompt_tokens=1_000)
    assert tight["mode"] == "discovery" and "tool_schema_context_ratio" in tight["fallback_reasons"]
    assert tight["model_visible_tools"] < tight["authorized_tools"]
    visible = _names(runtime.definitions())
    assert "catalog.discover" in visible and "web.search_2" not in visible
    detail = await runtime.execute("catalog.discover", {"name": "web.search_2"})
    assert detail["name"] == "web.search_2"
    assert "web.search_2" in _names(runtime.definitions())
    assert (await runtime.execute("web.search_2", {"query": "z"}))["hits"] == ["web-2:z"]
    # Discovery stays for the rest of the run (stable catalogue).
    again = runtime.plan_exposure(estimate_tokens=estimate, context_window_tokens=200_000,
                                  input_budget_tokens=150_000, prompt_tokens=1_000)
    assert again["mode"] == "discovery" and "discovery_retained_for_run" in again["fallback_reasons"]
    # Declared provider tool-count limit and input contract are separate reasons.
    other, _, _ = _product_runtime(monkeypatch)
    assert "provider_tool_count_limit" in other.plan_exposure(
        estimate_tokens=estimate, context_window_tokens=200_000, input_budget_tokens=150_000,
        prompt_tokens=1_000, max_tools=3)["fallback_reasons"]
    other, _, _ = _product_runtime(monkeypatch)
    assert "provider_input_contract" in other.plan_exposure(
        estimate_tokens=estimate, context_window_tokens=10_000_000, input_budget_tokens=1_500,
        prompt_tokens=1_000)["fallback_reasons"]


def test_fix09_forced_discovery_mode_is_still_available(monkeypatch):
    from app.workflow.omni import OmniRuntimeBridge
    runtime, _, _ = _product_runtime(monkeypatch)
    bridge_service = SimpleNamespace(tool_policy=None, office_availability=lambda: {}, runtime=SimpleNamespace(
        registry=runtime.registry, mcp=None, hooks=runtime.hooks, skills=None, rules=runtime.rules, office=None,
        approvals=runtime.approvals, execution_ledger=runtime.execution_ledger))
    monkeypatch.setenv("AGCORE_TOOL_EXPOSURE", "discovery")
    scope = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    forced = OmniRuntimeBridge(bridge_service).build_tool_runtime(
        SimpleNamespace(workspace_id=None, conversation_id="c"), scope, {})
    assert forced.progressive_discovery is True and forced.discovery_auto_fallback is False
    assert "catalog.discover" in _names(forced.definitions())


async def test_fix09_product_context_budget_uses_provider_contract_not_fixed_8000(monkeypatch):
    import httpx
    from app.main import app
    from tests.test_b01_s04_control import reply, setup
    from tests.test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status

    monkeypatch.delenv("AGCORE_ADAPTIVE_CONTEXT_CAP", raising=False)
    setup(monkeypatch, [reply(content="ok")])
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "hi"})
        final = await _wait_for_status(client, started.json()["run_id"], headers, {"completed", "failed"})
        from app.runtime.runner import runner
        report = runner.get_session(started.json()["run_id"]).state.context_report
        provider_limit = int(report["provider_contract"]["input_budget_tokens"])
        assert report["effective_input_budget_tokens"] == provider_limit > 8000, report["effective_input_budget_tokens"]
        assert report["tool_exposure"]["mode"] == "direct"
        usage = runner.get_session(started.json()["run_id"]).state.usage
        # The fixture provider omits usage: the charge is a recorded estimate including input + schemas.
        assert usage.get("usage_estimated_dispatches", 0) >= 1
        assert usage["usage_estimated_tokens"] >= usage.get("estimated_tool_schema_tokens", 0)
        monkeypatch.setenv("AGCORE_ADAPTIVE_CONTEXT_CAP", "8000")
        setup(monkeypatch, [reply(content="ok")])
        capped = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "hi"})
        await _wait_for_status(client, capped.json()["run_id"], headers, {"completed", "failed"})
        assert runner.get_session(capped.json()["run_id"]).state.context_report["effective_input_budget_tokens"] == 8000
    assert final["status"] == "completed"


# --- FIX-10: Autonomous authoring lifecycle -------------------------------------------------

class _DynamicGateway:
    """Scripted model whose next turn may depend on the latest tool result (no real provider)."""

    def __init__(self, steps):
        from tests.test_r35_fix002_a2_http_gate import _ScriptedGatewayClient
        self._base = _ScriptedGatewayClient([])
        self.route = self._base.route
        self.steps = list(steps)
        self.prompts = []

    async def get_route_limits(self, route=None):
        return await self._base.get_route_limits(route)

    async def execute(self, **kwargs):
        from tests.test_b01_s04_control import reply
        self.prompts.append(kwargs)
        if not self.steps:
            return reply(content="Done.")
        step = self.steps.pop(0)
        return step(kwargs["messages"]) if callable(step) else step


def _last_tool_json(messages, name):
    import os
    if os.environ.get("FIX10_DEBUG"):
        for m in messages:
            if m.role in ("tool", "assistant"):
                print("MSG", m.role, m.name, m.tool_call_id, (m.content or "")[:200].replace("\n", " "),
                      [c.id for c in (m.tool_calls or [])])
    for message in reversed(messages):
        if message.role == "tool" and message.name == name:
            return json.loads(message.content)
    raise AssertionError(f"no {name} result in prompt")


def _authoring_env(monkeypatch, label):
    from app.library.scoped import get_scoped_catalog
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
    ws_id = manager.create_workspace(alice, f"fix10-{label}").workspace_id

    def install(gateway):
        from tests.test_r35_fix002_a2_http_gate import _install_gateway
        reg = UnifiedToolRegistry()
        register_native_builtins(reg)
        install_workspace_tools(reg)
        service = SimpleNamespace(tool_policy=None, office_availability=lambda: {}, runtime=SimpleNamespace(
            registry=reg, mcp=None, hooks=HookRegistry(), skills=SkillsEngine(register_builtins=False),
            rules=RuleEnforcer({}), office=None,
            approvals=ApprovalAuthority(f"fix10-{label}", default_ttl_seconds=300), execution_ledger=ExecutionLedger()))
        bridge = OmniRuntimeBridge(service)
        monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)
        _install_gateway(monkeypatch, gateway)
        get_scoped_catalog()._cache.clear()  # a fresh process has no cached scoped engine
        return bridge

    return manager, alice, ws_id, install


async def _approve_next(client, run_id, headers, expect_tool):
    from tests.test_r35_fix002_a2_http_gate import _wait_for_status
    paused = await _wait_for_status(client, run_id, headers, {"awaiting_approval", "completed", "failed"}, timeout=10)
    assert paused["status"] == "awaiting_approval", (paused.get("error"), paused.get("traces"))
    pa = paused["pending_approval"]
    assert pa["tool_name"] == expect_tool, pa
    ok = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
        "decision": "approve", "tool_name": pa["tool_name"], "expected_approval_id": pa["approval_id"],
        "expected_args_hash": pa["args_hash"]})
    assert ok.status_code == 200, ok.text
    return pa


async def test_fix10_autonomous_skill_lifecycle_save_activate_and_reuse_after_restart(monkeypatch):
    import httpx
    from app.library.project import get_project_customizations
    from app.main import app
    from tests.test_b01_s04_control import call, reply
    from tests.test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status

    manager, alice, ws_id, install = _authoring_env(monkeypatch, "skill")
    bad = "Hello!에는 Yay!로 답한다."                       # model's first try: no frontmatter
    good = ("---\nname: greet-yay\nversion: 1.0.0\ndescription: \"Reply Yay! when the user says Hello!\"\n---\n"
            "When the user message is exactly Hello!, reply exactly: Yay!\n")
    gateway = _DynamicGateway([
        reply(call("s1", "project.skill_draft_save", skill_id="greet-yay", text=bad)),
        reply(call("s2", "project.skill_draft_save", skill_id="greet-yay", text=good)),
        lambda msgs: reply(call("a1", "project.item_activate", kind="skills", item_id="greet-yay",
                                expected_content_hash=_last_tool_json(msgs, "project.skill_draft_save")["content_hash"])),
        reply(content="greet-yay Skill을 저장하고 활성화했습니다."),
    ])
    install(gateway)
    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "Hello!라고 입력하면 Yay!라고 응답하는 Skill을 만들어서 사용할 수 있게 해줘.",
            "workspace_id": ws_id, "conversation_id": "fix10-a"})
        run_id = started.json()["run_id"]
        project = get_project_customizations()
        rel = ".agcore/skills/greet-yay/SKILL.md"
        # The invalid first proposal is refused by the preflight before any approval request; the first
        # approval the user sees is already the corrected, valid draft.
        save_gate = await _approve_next(client, run_id, headers, "project.skill_draft_save")
        assert "name: greet-yay" in save_gate["preview_diff"] and "Yay!" in save_gate["preview_diff"]
        activate_gate = await _approve_next(client, run_id, headers, "project.item_activate")
        assert activate_gate["operation"] == "activate_item" and "greet-yay" in activate_gate["preview_summary"]
        assert "reply exactly: Yay!" in activate_gate["preview_diff"]       # the card shows what goes live
        assert project.item_enabled(ws_id, alice, "skills", "greet-yay",
                                    {"SKILL.md": project.read(ws_id, alice, rel)["text"]}) is False
        done = await _wait_for_status(client, run_id, headers, {"completed", "failed", "partial"}, timeout=10)
        assert done["status"] == "completed", (done.get("error"), done.get("traces"))
    traces = {t["tool_call_id"]: t for t in done["traces"]}
    assert traces["s1"]["status"] != "completed" and "validation_failed" in json.dumps(traces["s1"])
    assert "missing_frontmatter" in json.dumps(traces["s1"]) or "frontmatter" in json.dumps(traces["s1"])
    assert traces["s2"]["status"] == "completed" and traces["a1"]["status"] == "completed"
    saved = project.read(ws_id, alice, rel)
    assert saved["text"] == good
    assert project.item_enabled(ws_id, alice, "skills", "greet-yay", {"SKILL.md": saved["text"]}) is True
    activation = _last_tool_json(gateway.prompts[-1]["messages"], "project.item_activate")
    assert activation["active"] is True and activation["verified"] is True and activation["runtime_visible"] is True

    # "Restart": fresh bridge/engine cache, new conversation; the active skill is discoverable and used.
    reuse = _DynamicGateway([
        reply(call("load", "skill.load", name="greet-yay")),
        lambda msgs: reply(content="Yay!" if "Yay!" in _last_tool_json(msgs, "skill.load").get("instructions", json.dumps(
            _last_tool_json(msgs, "skill.load"))) else "no skill"),
    ])
    install(reuse)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        again = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "Hello!", "workspace_id": ws_id, "conversation_id": "fix10-b"})
        final = await _wait_for_status(client, again.json()["run_id"], headers, {"completed", "failed"}, timeout=10)
    assert final["status"] == "completed", (final.get("error"), final.get("traces"))
    offered = [t.function for t in (reuse.prompts[0].get("tools") or [])]
    loader = next((f for f in offered if f.name == "skill.load"), None)
    assert loader is not None and "greet-yay" in loader.description
    assert final["answer"] == "Yay!"


async def test_fix10_activation_requires_its_own_approval_and_rejects_stale_hash(monkeypatch):
    import httpx
    from app.library.project import get_project_customizations
    from app.main import app
    from tests.test_b01_s04_control import call, reply
    from tests.test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status

    manager, alice, ws_id, install = _authoring_env(monkeypatch, "stale")
    good = "---\nname: note-skill\nversion: 1.0.0\ndescription: Notes\n---\nTake notes.\n"
    project = get_project_customizations()
    saved = project.save_item(ws_id, alice, "skills", "note-skill", good, draft=True)
    install(_DynamicGateway([
        reply(call("a1", "project.item_activate", kind="skills", item_id="note-skill", expected_content_hash="sha256:stale")),
        reply(content="활성화하지 못했습니다."),
    ]))
    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "note-skill 활성화", "workspace_id": ws_id, "conversation_id": "fix10-stale"})
        run_id = started.json()["run_id"]
        final = await _wait_for_status(client, run_id, headers, {"awaiting_approval", "completed", "failed", "partial"},
                                       timeout=10)
        # A stale hash is refused before any approval is requested, and nothing is activated.
        assert final["status"] != "awaiting_approval"
        trace = next(t for t in final["traces"] if t["tool_call_id"] == "a1")
        assert "edit_conflict" in json.dumps(trace) and saved["content_hash"] not in json.dumps(trace)
    assert project.item_enabled(ws_id, alice, "skills", "note-skill", {"SKILL.md": good}) is False
    # The approved path itself is covered by the lifecycle test; activation always needs its own approval:
    from app.workflow.registry import UnifiedToolRegistry, register_native_builtins
    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    assert reg.get("project.item_activate").approval_required is True


def test_fix10_activation_tool_contract_security():
    from app.workflow.registry import UnifiedToolRegistry, register_native_builtins
    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    spec = reg.get("project.item_activate")
    assert spec.approval_required and spec.permission == "write" and spec.side_effect == "write"
    assert spec.requires_workspace_context and spec.context_inputs == ("workspace_id",)
    assert "workspace_id" not in spec.input_schema["required"]
    for name in ("project.skill_draft_save", "project.workflow_draft_save"):
        described = reg.get(name)
        assert "never ask the user" in described.description and "project.item_activate" in described.description
    assert reg.get("project.skill_draft_save").input_schema["properties"]["skill_id"]["pattern"]
    assert reg.get("project.workflow_draft_save").input_schema["properties"]["workflow_id"]["pattern"]


def test_fix10_learning_candidate_cannot_be_activated_by_agent_tool(monkeypatch):
    from app.core.auth import current_execution_scope
    from app.library.learning_s05 import PREFIX
    from app.library.managed_authoring import project_item_activate
    from app.workflow.omni_tools import OmniToolError

    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "*")
    manager = get_workspace_runtime().manager
    alice = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    ws_id = manager.create_workspace(alice, "fix10-learning").workspace_id
    token = current_execution_scope.set(alice)
    try:
        with pytest.raises(OmniToolError) as exc:
            project_item_activate(ws_id, "skills", f"{PREFIX}candidate", "sha256:x")
        assert exc.value.code == "learning_evaluation_required"
        service = ExecutionScope("tenant-a", "svc", "hd2ai-beta", "service", True, "trusted_proxy", principal_kind="service")
        inner = current_execution_scope.set(service)
        try:
            with pytest.raises(OmniToolError) as exc:
                project_item_activate(ws_id, "skills", "any-skill", "sha256:x")
            assert exc.value.code == "human_author_required"
        finally:
            current_execution_scope.reset(inner)
    finally:
        current_execution_scope.reset(token)


async def test_fix10_memory_and_workflow_autonomous_authoring(monkeypatch):
    import httpx
    from app.library.project import get_project_customizations
    from app.main import app
    from tests.test_b01_s04_control import call, reply
    from tests.test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status

    manager, alice, ws_id, install = _authoring_env(monkeypatch, "wf")
    definition = {"version": "1.0.0", "name": "Daily check",
                  "steps": [{"step_id": "now", "name": "Get time", "capability": "system.get_datetime"}]}
    install(_DynamicGateway([
        reply(call("m1", "project.memory_save", title="배포 규칙", body="금요일에는 배포하지 않는다.", category="decisions")),
        reply(call("w1", "project.workflow_draft_save", workflow_id="Daily_Check", definition=definition)),
        reply(call("w2", "project.workflow_draft_save", workflow_id="daily-check", definition=definition)),
        lambda msgs: reply(call("w3", "project.item_activate", kind="workflows", item_id="daily-check",
                                expected_content_hash=_last_tool_json(msgs, "project.workflow_draft_save")["content_hash"])),
        reply(content="메모리와 워크플로를 저장하고 워크플로를 활성화했습니다."),
    ]))
    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        started = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "배포 규칙을 기억하고, 매일 시간을 확인하는 워크플로를 만들어 사용할 수 있게 해줘.",
            "workspace_id": ws_id, "conversation_id": "fix10-wf"})
        run_id = started.json()["run_id"]
        await _approve_next(client, run_id, headers, "project.memory_save")
        await _approve_next(client, run_id, headers, "project.workflow_draft_save")   # only the valid id asks
        await _approve_next(client, run_id, headers, "project.item_activate")
        done = await _wait_for_status(client, run_id, headers, {"completed", "failed", "partial"}, timeout=10)
    assert done["status"] == "completed", (done.get("error"), done.get("traces"))
    traces = {t["tool_call_id"]: t for t in done["traces"]}
    assert "invalid_item_id" in json.dumps(traces["w1"])
    project = get_project_customizations()
    entries = project.memory_entries(ws_id, alice)
    assert any(e["title"] == "배포 규칙" for e in entries)
    from app.api.workflows_library import project_workflows
    assert [w["id"] for w in project_workflows(ws_id, alice)] == ["daily-check"]


async def test_fix10_non_workspace_authoring_explains_required_workspace(monkeypatch):
    from tests.test_b01_s04_control import setup  # noqa: F401
    from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
    from app.workflow.registry import UnifiedToolRegistry, register_native_builtins
    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    runtime = OmniToolRuntime(registry=reg)
    names = [d["function"]["name"] for d in runtime.definitions()]
    assert not any(n.startswith("project.") for n in names)   # requires_workspace_context boundary kept
    with pytest.raises(OmniToolError) as exc:
        await runtime.execute("project.skill_draft_save", {"skill_id": "x-y", "text": "t"})
    assert exc.value.code in ("workspace_context_required", "capability_unavailable")


async def test_fix11_chat_and_direct_read_while_admission_scan_runs(monkeypatch):
    """G10: an agent run (chat + approval-free direct read of a not-yet-scanned file) completes while
    the folder's background admission scan is still blocked mid-scan."""
    import threading

    import httpx
    from app.main import app
    from app.workspace import folder as folderfs
    from tests.test_b01_s04_control import call, reply
    from tests.test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status

    release, entered = threading.Event(), threading.Event()
    original = folderfs.hash_relative

    def gated(root, relative, *, max_bytes=0):
        if threading.current_thread().name.startswith("ws-admission"):
            entered.set()
            release.wait(10)
        return original(root, relative, max_bytes=max_bytes)

    monkeypatch.setattr(folderfs, "hash_relative", gated)
    manager, alice, _ws, install = _authoring_env(monkeypatch, "fix11")
    allowed = manager.settings.allowed_roots[0]
    root = Path(allowed.path.replace("{owner}", "alice").replace("{tenant}", "tenant-a")) / "fix11-big"
    for i in range(60):
        (root / f"d{i // 20}").mkdir(parents=True, exist_ok=True)
        (root / f"d{i // 20}" / f"n{i:02d}.md").write_text(f"note {i}: 색인 중에도 읽힘")
    manager.enable_background_admission()
    try:
        headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            opened = await client.post("/api/v1/workspaces/open-folder", headers=headers, json={"path": str(root)})
            assert opened.status_code == 201, opened.text
            ws_id = opened.json()["workspace_id"]
            assert entered.wait(5)
            status = await client.get(f"/api/v1/workspaces/{ws_id}/index/status", headers=headers)
            assert status.status_code == 200 and status.json()["scan_state"] in ("scanning", "committing")
            install(_DynamicGateway([
                reply(call("r1", "workspace.read_file", path="d2/n59.md")),
                reply(content="d2/n59.md 내용: note 59"),
            ]))
            started = await client.post("/api/v1/agent/runs", headers=headers, json={
                "message": "d2/n59.md 파일을 읽어줘", "workspace_id": ws_id, "conversation_id": "fix11-chat"})
            done = await _wait_for_status(client, started.json()["run_id"], headers, {"completed", "failed", "partial"},
                                          timeout=10)
            assert done["status"] == "completed", (done.get("error"), done.get("traces"))
            read = next(t for t in done["traces"] if t["tool_call_id"] == "r1")
            assert read["status"] == "completed" and read["tool_name"] == "workspace.read_file"
            assert manager.scan_status(ws_id)["state"] in ("scanning", "committing")   # still scanning
            release.set()
    finally:
        release.set()
        manager.shutdown_background()
