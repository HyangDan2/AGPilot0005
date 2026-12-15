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
