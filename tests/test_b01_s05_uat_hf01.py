"""WO-B01-S05-UAT-HF01 · Cross-capability verification tests (WP-C..H + Rollback Guard)."""
from __future__ import annotations

import asyncio
import sqlite3
import time

import httpx
import pytest

from app.core.auth import ExecutionScope
from app.main import app
from app.runtime.output_format import OutputFormatContract, verify_output_format
from app.runtime.projection import sanitize_public_sse_payload, strip_internal_metadata
from app.runtime.queue import MAX_PENDING_PER_SESSION, QueueError, SessionMessageQueue
from app.runtime.runner import AgentRunSession, HardDeadline, runner
from app.runtime.state import AgentState
from app.workflow.rollback_guard import RollbackBlockedError, execute_guarded_s04_rollback, prepare_s04_rollback
from test_b01_s04_control import call, reply, setup
from test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status


def _scope(tenant="tenant-a", owner="alice", service="agcore-test"):
    return ExecutionScope(tenant, owner, service, "user", True, "trusted_proxy", principal_kind="user")


# --- WP-C / WP-D: Persistent Queue, Capacity, Idempotency, Restart Safety ---

def test_queue_capacity_idempotency_and_restart_safety(tmp_path):
    db = tmp_path / "workspace.db"
    q = SessionMessageQueue(db)
    sc = _scope()

    # Enqueue 5 items (max capacity)
    ids = []
    for i in range(MAX_PENDING_PER_SESSION):
        item, created = q.enqueue(scope=sc, session_id="s1", client_request_id=f"req-{i}", message=f"msg-{i}")
        assert created is True and item["state"] == "QUEUED"
        ids.append(item["queue_item_id"])

    # Idempotent retry on existing client_request_id -> 0 duplicate
    dup, created = q.enqueue(scope=sc, session_id="s1", client_request_id="req-0", message="msg-0")
    assert created is False and dup["queue_item_id"] == ids[0]

    # 6th distinct item -> 409 queue_capacity_exceeded (older items untouched)
    with pytest.raises(QueueError) as exc:
        q.enqueue(scope=sc, session_id="s1", client_request_id="req-over", message="overflow")
    assert exc.value.code == "queue_capacity_exceeded" and exc.value.status == 409

    # Remove item 4 -> state REMOVED
    removed = q.remove_item(scope=sc, session_id="s1", queue_item_id=ids[4])
    assert removed["state"] == "REMOVED"

    # Claim item 0 -> SENDING (simulate crash before run_id written)
    claimed = q.claim_next(scope=sc, session_id="s1")
    assert claimed["queue_item_id"] == ids[0] and claimed["state"] == "SENDING"

    # Simulate backend restart: SENDING without run_id -> ADMISSION_UNKNOWN, QUEUED -> PAUSED
    q_restarted = SessionMessageQueue(db)
    items = {it["queue_item_id"]: it for it in q_restarted.list_session(scope=sc, session_id="s1")}
    assert items[ids[0]]["state"] == "ADMISSION_UNKNOWN"
    assert items[ids[1]]["state"] == "PAUSED"
    assert items[ids[2]]["state"] == "PAUSED"
    assert items[ids[3]]["state"] == "PAUSED"
    # Claiming while paused/unknown returns None (0 unattended execution!)
    assert q_restarted.claim_next(scope=sc, session_id="s1") is None

    # Cancel session queue (e.g. workspace rebind or session delete)
    cancelled = q_restarted.cancel_session_queue(scope=sc, session_id="s1", reason="workspace_rebound")
    assert cancelled == 4
    assert q_restarted.list_session(scope=sc, session_id="s1") == []


# --- WP-E: Canonical Run Termination ---

def test_canonical_outcome_distinguishes_cancel_vs_interrupted_vs_failed():
    assert runner.canonical_outcome(AgentState(run_id="r1", status="completed")) == "COMPLETED"
    assert runner.canonical_outcome(AgentState(run_id="r2", status="partial")) == "PARTIAL"
    assert runner.canonical_outcome(AgentState(run_id="r3", status="cancelled")) == "CANCELLED"
    assert runner.canonical_outcome(AgentState(run_id="r4", status="failed", error={"code": "rate_limited"})) == "INTERRUPTED"
    assert runner.canonical_outcome(AgentState(run_id="r5", status="failed", error={"code": "run_timeout"})) == "INTERRUPTED"
    assert runner.canonical_outcome(AgentState(run_id="r6", status="failed", error={"code": "internal_error"})) == "FAILED"


# --- WP-F: Strict Projection Allowlist ---

def test_projection_allowlist_strips_internal_config_preserves_user_content():
    payload = {
        "answer": "Verification and Memory are explained clearly here.",
        "verification_config": {"secret_threshold": 0.99},
        "memory_config": {"internal_store": "/var/secret"},
        "nested": {"proxy_secret": "shh", "loopback_token": "tok", "safe_metric": 42},
    }
    cleaned = strip_internal_metadata(payload)
    assert cleaned["answer"] == payload["answer"]
    assert "verification_config" not in cleaned
    assert "memory_config" not in cleaned
    assert cleaned["nested"] == {"safe_metric": 42}
    assert sanitize_public_sse_payload("debug.internal", {"x": 1}) is None
    assert sanitize_public_sse_payload("run.completed", payload)["nested"] == {"safe_metric": 42}


# --- WP-G: Output Format Verification & Correction Cap ---

def test_output_format_verifier_json_table_csv():
    j_ok = verify_output_format('```json\n{"a": 1, "b": 2}\n```', OutputFormatContract(kind="json", required_keys=["a", "b"]))
    assert j_ok.ok
    j_bad = verify_output_format("not json", OutputFormatContract(kind="json", required_keys=["a"]))
    assert not j_bad.ok

    md_ok = verify_output_format("| Name | Score |\n| --- | --- |\n| A | 10 |", OutputFormatContract(kind="markdown_table", required_columns=["Name", "Score"]))
    assert md_ok.ok

    csv_ok = verify_output_format("id,val\n1,10\n2,20\n", OutputFormatContract(kind="csv", required_columns=["id", "val"]))
    assert csv_ok.ok


@pytest.mark.asyncio
async def test_output_format_correction_capped_at_one_no_tool_turn(monkeypatch):
    # First answer invalid JSON -> 1 no-tool correction turn returns valid JSON -> COMPLETED
    setup(monkeypatch, [
        reply(content="Here is plain text, not JSON"),
        reply(content='{"summary": "verified", "count": 2}'),
    ])
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        res = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "Return JSON with summary and count",
            "output_format": {"kind": "json", "required_keys": ["summary", "count"]},
        })
        assert res.status_code == 202, res.text
        final = await _wait_for_status(client, res.json()["run_id"], headers, {"completed", "partial", "failed"})
        assert final["status"] == "completed"
        assert final["format_verification"]["ok"] is True

    # Persistent invalid JSON after 1 correction -> PARTIAL (never False Completion!)
    setup(monkeypatch, [
        reply(content="still plain text 1"),
        reply(content="still plain text 2"),
    ])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        res = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "Return strict JSON",
            "output_format": {"kind": "json", "required_keys": ["summary"]},
        })
        final = await _wait_for_status(client, res.json()["run_id"], headers, {"completed", "partial", "failed"})
        assert final["status"] == "partial"
        assert final["canonical_outcome"] == "PARTIAL"
        assert final["format_verification"]["ok"] is False
        assert "output_format_mismatch" in final["partial_reasons"]


# --- WP-H: Explicit Clarification Contract ---

@pytest.mark.asyncio
async def test_explicit_clarification_binding_expiry_and_scope(monkeypatch):
    setup(monkeypatch, [reply(content="Confirmed and completed.")])
    headers = _auth_headers()
    scope = _scope()
    state = AgentState(
        run_id="run-clr-1", session_id="sess-clr-1", tenant_id=scope.tenant_id,
        owner_id=scope.owner_id, service_id=scope.service_id, execution_scope=scope,
        status="running",
    )
    sess = AgentRunSession(state)
    sess.deadline = HardDeadline(60.0)
    runner.sessions["run-clr-1"] = sess
    try:
        clr = await runner.pause_for_clarification(sess, question="Overwrite target file A or B?", options=["A", "B"])
        assert state.status == "awaiting_clarification"
        cid = clr["clarification_id"]

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            # Wrong clarification_id -> 409
            bad_id = await client.post("/api/v1/agent/runs/run-clr-1/clarify", headers=headers, json={
                "reply_to_clarification_id": "clr_wrong", "answer": "A",
            })
            assert bad_id.status_code == 409

            # Cross-tenant -> 403
            other = await client.post("/api/v1/agent/runs/run-clr-1/clarify", headers=_auth_headers(user="bob", tenant="tenant-b"), json={
                "reply_to_clarification_id": cid, "answer": "A",
            })
            assert other.status_code == 403

            # Expired clarification -> 409 clarification_expired
            sess.state.pending_clarification["expires_at"] = time.time() - 5
            exp = await client.post("/api/v1/agent/runs/run-clr-1/clarify", headers=headers, json={
                "reply_to_clarification_id": cid, "answer": "A",
            })
            assert exp.status_code == 409
            assert state.status == "failed" and runner.canonical_outcome(state) == "INTERRUPTED"
    finally:
        runner.sessions.pop("run-clr-1", None)


# --- Rollback Guard Residual Fail-Closed (§4.2 / §16.3) ---

def test_rollback_guard_fails_closed_on_missing_corrupt_or_schemaless_ledger(tmp_path):
    target = tmp_path / "target.db"

    # 1. Missing S05 ledger -> fail-closed by default
    with pytest.raises(RollbackBlockedError) as e_miss:
        prepare_s04_rollback(tmp_path / "does_not_exist.db", target)
    assert e_miss.value.code == "ledger_missing"

    # 2. Corrupted SQLite file -> fail-closed
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a valid sqlite database bytes!!!")
    with pytest.raises(RollbackBlockedError) as e_corr:
        prepare_s04_rollback(corrupt, target)
    assert e_corr.value.code == "ledger_unreadable_or_corrupted"

    # 3. Empty SQLite DB missing workflow_step_ledger table -> fail-closed
    empty_db = tmp_path / "empty.db"
    with sqlite3.connect(str(empty_db)) as conn:
        conn.execute("CREATE TABLE other (id INTEGER)")
    with pytest.raises(RollbackBlockedError) as e_tbl:
        prepare_s04_rollback(empty_db, target)
    assert e_tbl.value.code == "ledger_table_missing"

    # 4. Guarded single-entrypoint rollback refuses if S05 ledger missing
    s05_dir = tmp_path / "s05_state"
    s04_snap = tmp_path / "s04_snap"
    s05_dir.mkdir()
    s04_snap.mkdir()
    with pytest.raises(RollbackBlockedError) as e_entry:
        execute_guarded_s04_rollback(s05_dir, s04_snap, tmp_path / "restored")
    assert e_entry.value.code == "ledger_missing"
