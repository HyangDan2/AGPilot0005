import hashlib
import json
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest

from app.core.auth import ExecutionScope
from app.main import app
from app.runtime import tool_evidence
from app.runtime.conversation_archive import archive
from app.runtime.state import AgentState
from app.runtime.task_state import active_task_run
from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
from app.workflow.registry import UnifiedToolRegistry, register_native_builtins
from test_b01_s04_control import call, reply, setup
from tests.test_b01_s02_u21_attachment_registry import agtools  # noqa: F401
from test_r35_fix002_a2_http_gate import _auth_headers, _parse_sse_events, _wait_for_status

ORIGINAL = ("첫 번째 줄\r\nRaw 😀 data\x00\r\n" * 1200) + "끝"
DIGEST = hashlib.sha256(ORIGINAL.encode()).hexdigest()


def restored(reference):
    parts = []
    offset = 0
    while offset is not None:
        result = tool_evidence.restore_evidence(reference, 1, DIGEST, offset, 911)
        parts.append(result["text"])
        offset = result["next_offset"]
    return "".join(parts)


@pytest.mark.asyncio
async def test_large_tool_result_reaches_agent_receipt_and_new_session(monkeypatch, tmp_path):
    monkeypatch.setenv("AGCORE_CONVERSATION_ARCHIVE_DB", str(tmp_path / "session.sqlite3"))
    async def echo(text):
        assert text == "fixture"
        return {"message": ORIGINAL}

    monkeypatch.setattr("app.tools.builtin.system.echo", echo)
    replies = [reply(call("original", "system.echo", text="fixture")), reply(content="Fixture stored.")]
    _, prompts = setup(monkeypatch, replies)
    # echo returns a JSON object with exact text; the digest represents its dispatch envelope.
    headers = _auth_headers()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        payload = {"message": "Produce the large test result.", "conversation_id": "hf01-fixture"}
        admitted = await client.post("/api/v1/agent/runs", json=payload, headers=headers)
        assert admitted.status_code == 202, admitted.text
        final = await _wait_for_status(client, admitted.json()["run_id"], headers, {"completed", "failed"})
        assert final["status"] == "completed", (final.get("error"), final.get("traces"))
        replay_sse = await client.get(f'/api/v1/agent/runs/{admitted.json()["run_id"]}/events', headers=headers)
        events = _parse_sse_events(replay_sse.text)
        completed = next(event["data"] for event in events if event["event"] == "run.completed")
        receipts = completed["context_report"]["durable_evidence"]
        assert len(receipts) == 1, final
        receipt = receipts[0]
        assert receipt["tool_call_id"] == "original"
        tool_message = next(message for message in prompts[-1]["messages"] if message.role == "tool")
        assert json.loads(tool_message.content).get("original_evidence") == receipt, tool_message.content[:250]
        _, restored_prompts = setup(monkeypatch, [
            reply(call("restore", tool_evidence.RESTORE, reference=receipt["reference"], revision=1,
                       sha256=receipt["sha256"], limit=120)), reply(content="Next session."),
        ])
        replay = await client.post("/api/v1/agent/runs", headers=headers, json={
            **payload, "message": "Use prior evidence when relevant.",
        })
        assert replay.status_code == 202, replay.text
        resumed = await _wait_for_status(client, replay.json()["run_id"], headers, {"completed", "failed"})
        assert resumed["status"] == "completed", resumed.get("error")
        assert next(trace for trace in resumed["traces"] if trace["tool_call_id"] == "restore")["status"] == "completed"
        assert receipt["reference"] in restored_prompts[0]["messages"][-1].content
        restored_message = next(msg for msg in restored_prompts[-1]["messages"] if msg.tool_call_id == "restore")
        assert json.loads(restored_message.content)["text"] == json.dumps({"message": ORIGINAL}, ensure_ascii=False)[:120]



def test_process_restart_exact_unicode_bytes_and_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("AGCORE_CONVERSATION_ARCHIVE_DB", str(tmp_path / "session.sqlite3"))
    registry = UnifiedToolRegistry()
    register_native_builtins(registry)
    scope = ExecutionScope("tenant-a", "alice", "agent-test", "user", True, "trusted_proxy")
    runtime = OmniToolRuntime(registry=registry)
    state = AgentState(run_id="one", conversation_id="fixture", execution_scope=scope, shared_runtime=runtime)
    result = SimpleNamespace(name="system.echo", tool_call_id="call1", content=ORIGINAL, is_error=False)
    receipt = tool_evidence.persist(state, result, tool_evidence.snapshot(state, []))
    assert receipt and receipt["sha256"] == DIGEST
    child = """
import hashlib, sys
from app.core.auth import ExecutionScope
from app.runtime.state import AgentState
from app.runtime.task_state import active_task_run
from app.runtime.tool_evidence import restore_evidence
from app.workflow.omni_tools import OmniToolRuntime
from app.workflow.registry import UnifiedToolRegistry, register_native_builtins
registry = UnifiedToolRegistry()
register_native_builtins(registry)
scope = ExecutionScope("tenant-a", "alice", "agent-test", "user", True, "trusted_proxy")
state = AgentState(run_id="after-restart", conversation_id="fixture", execution_scope=scope,
                   shared_runtime=OmniToolRuntime(registry=registry))
token = active_task_run.set(state)
try:
    digest = hashlib.sha256()
    offset = 0
    while offset is not None:
        part = restore_evidence(sys.argv[1], 1, sys.argv[2], offset, 1351)
        digest.update(part["text"].encode("utf-8"))
        offset = part["next_offset"]
    print(digest.hexdigest())
finally:
    active_task_run.reset(token)
"""
    proc = subprocess.run([sys.executable, "-c", child, receipt["reference"], DIGEST],
                          capture_output=True, text=True, check=True)
    assert proc.stdout.strip() == DIGEST

    for other in (
        state.model_copy(update={"conversation_id": "other"}),
        state.model_copy(update={"execution_scope": ExecutionScope("tenant-b", "alice", "agent-test", "user", True, "trusted_proxy")}),
        state.model_copy(update={"execution_scope": ExecutionScope("tenant-a", "bob", "agent-test", "user", True, "trusted_proxy")}),
        state.model_copy(update={"execution_scope": ExecutionScope("tenant-a", "alice", "other", "user", True, "trusted_proxy")}),
    ):
        token = active_task_run.set(other)
        try:
            with pytest.raises(OmniToolError, match="cannot be restored"):
                restored(receipt["reference"])
        finally:
            active_task_run.reset(token)
    token = active_task_run.set(state)
    try:
        assert restored(receipt["reference"]) == ORIGINAL
        for revision, digest in [(2, DIGEST), (1, "0" * 64)]:
            with pytest.raises(OmniToolError):
                tool_evidence.restore_evidence(receipt["reference"], revision, digest)
        with archive()._connect() as conn:
            conn.execute("UPDATE tool_evidence SET payload=? WHERE id=?", (b"corrupt", receipt["reference"]))
        with pytest.raises(OmniToolError):
            restored(receipt["reference"])
        with archive()._connect() as conn:
            conn.execute("DELETE FROM tool_evidence WHERE id=?", (receipt["reference"],))
        with pytest.raises(OmniToolError):
            restored(receipt["reference"])
    finally:
        active_task_run.reset(token)


def test_compacted_reference_rechecks_attachment_lifecycle(agtools):
    from app.core.attachment_registry import registry as attachment_registry
    from app.schemas.gateway import GatewayMessage
    from app.workspace.binding import bind_conversation_workspace

    registry = UnifiedToolRegistry()
    register_native_builtins(registry)
    scope = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy")
    conversation = "hf01-revocation"
    bind_conversation_workspace(scope, conversation, None)
    store = attachment_registry()
    pending = store.begin_upload(scope, conversation, display_name="test.pdf", size_bytes=7,
                                 detected_type="application/pdf", sha256=DIGEST)
    row = store.finish_upload(pending, upstream_document_id="doc_fixture", parse_status="completed")
    identifier = row["attachment_id"]
    runtime = OmniToolRuntime(registry=registry)
    state = AgentState(run_id="one", conversation_id=conversation, execution_scope=scope, shared_runtime=runtime,
                       workspace_bound=True, available_attachment_ids=[identifier])
    result = SimpleNamespace(name="system.echo", tool_call_id="call1", content=ORIGINAL, is_error=False)
    receipt = tool_evidence.persist(state, result, tool_evidence.snapshot(state, [identifier]))
    messages = [GatewayMessage(role="tool", name=result.name, tool_call_id=result.tool_call_id, content=ORIGINAL)]
    compacted = tool_evidence.project(messages, [receipt], retain_latest_slice=False)
    assert json.loads(compacted[0].content)["original_evidence"] == receipt
    store.set_lifecycle(scope, conversation, identifier, "detached")
    token = active_task_run.set(state)
    try:
        with pytest.raises(OmniToolError):
            restored(receipt["reference"])
    finally:
        active_task_run.reset(token)
