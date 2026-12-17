"""Offline termination and evidence contract. The gateway only returns injected replies."""
import json
import os
from pathlib import Path

import httpx
import pytest

from app.main import app
from app.runtime.document_coverage import DocumentCoverage
from app.schemas.gateway import ModelReply
from test_b01_s04_control import setup
from test_r35_fix002_a2_http_gate import _auth_headers, _parse_sse_events, _wait_for_status


def read(coverage, start, end, *, revision=1, scope="all"):
    coverage.record("workspace.read_file", json.dumps({
        "file_id": "fixture-doc", "revision": revision, "content_hash": f"source-{revision}",
        "range": {"unit": "chars", "start": start, "end": end}, "total": {"chars": 100},
        "text": "a" * (end - start), "coverage_scope": scope,
        "next_cursor": f"cursor-{end}" if end < 100 else None, "next_offset_chars": end,
    }))


@pytest.mark.parametrize(("scope", "expected"), [("all", ["fixture-doc"]), ("range", [])],
                         ids=["T01-unread", "T02-targeted"])
def test_coverage_completion_scope(scope, expected):
    coverage = DocumentCoverage()
    read(coverage, 0, 25, scope=scope)
    assert list(coverage.unverified_full_reads()) == expected
    assert coverage.report()[0]["ratio"] == 0.25


def test_t03_t09_t10_revision_and_cursor_survive_repeated_checkpoints():
    coverage = DocumentCoverage()
    read(coverage, 0, 25)
    for _ in range(4):
        coverage = DocumentCoverage.model_validate_json(coverage.model_dump_json())
        assert coverage.report()[0]["next_cursor"] == "cursor-25"
        assert coverage.report()[0]["ranges"] == [(0, 25)]
    read(coverage, 25, 40, revision=2)
    read(coverage, 0, 100, revision=1)
    current = coverage.report()[0]
    assert (current["revision"], current["ranges"], current["next_cursor"]) == ("2", [(25, 40)], "cursor-40")


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "expected", "partial"), [
    ("length", "partial", "output_truncated"),
    ("stream_interrupted", "partial", "provider_interrupted"),
    ("stop", "completed", None),
], ids=["T04-output-limit", "T07-interrupted", "T11-general"])
async def test_rest_sse_trajectory_terminal_projection(monkeypatch, reason, expected, partial):
    setup(monkeypatch, [ModelReply(content="A fixture answer.", finish_reason=reason)])
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        start = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Provide the fixture answer"})
        assert start.status_code == 202, start.text
        run_id = start.json()["run_id"]
        snapshot = await _wait_for_status(client, run_id, headers, {"completed", "partial", "failed"})
        route = f"/api/v1/agent/runs/{run_id}"
        stream = (await client.get(f"{route}/events", headers=headers)).text
        if evidence_dir := os.environ.get("WPB_OFFLINE_EVIDENCE_DIR"):
            out = Path(evidence_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / f"{reason}.sse").write_text(stream)
        events = _parse_sse_events(stream)
        terminal, = [event["data"] for event in events if event["event"] in {"run.completed", "run.failed"}]
        trajectory = (await client.get(f"{route}/trajectory", headers=headers)).json()
        assert snapshot["status"] == terminal["terminal_status"] == trajectory["terminal_status"] == expected
        assert terminal["canonical_outcome"] == snapshot["canonical_outcome"]
        assert terminal["partial_reasons"] == snapshot["partial_reasons"]
        if partial:
            assert partial in snapshot["partial_reasons"]


@pytest.mark.asyncio
async def test_t05_budget_refusal_is_the_same_in_rest_sse_and_trajectory(monkeypatch):
    _, calls = setup(monkeypatch, [ModelReply(content="Must not dispatch")])
    monkeypatch.setenv("AGCORE_ADAPTIVE_MAX_TOKENS", "1")
    headers = _auth_headers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers, json={"message": "Fixture"})
        run_id = response.json()["run_id"]
        final = await _wait_for_status(client, run_id, headers, {"failed", "partial", "completed"})
        root = f"/api/v1/agent/runs/{run_id}"
        stream = (await client.get(f"{root}/events", headers=headers)).text
        if evidence_dir := os.environ.get("WPB_OFFLINE_EVIDENCE_DIR"):
            out = Path(evidence_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / "budget.sse").write_text(stream)
        replay = _parse_sse_events(stream)
        terminal, = [event["data"] for event in replay if event["event"] == "run.failed"]
        trajectory = (await client.get(f"{root}/trajectory", headers=headers)).json()
        assert final["status"] == terminal["terminal_status"] == trajectory["terminal_status"] == "failed"
        assert final["error"]["code"] == terminal["code"] == "token_budget_exhausted"
        assert not calls


@pytest.mark.asyncio
async def test_t06_dispatcher_timeout_preserves_verified_progress():
    import asyncio
    from app.runtime.fence import current_tool_window
    from app.schemas.agent import ToolExecutionTrace
    from app.tools.dispatcher import dispatcher

    class Read:
        async def execute(self, *args, **kwargs):
            current_tool_window.get().summary_progress = {
                "file_id": "doc", "revision": 1, "summaries": [{"summary": "Read text", "range": [0, 4]}],
                "returned_char_ranges": [[0, 4]], "next_offset_chars": 4, "provider_dispatch_uncertain": True,
            }
            await asyncio.sleep(1)

    trace = ToolExecutionTrace(step=1, tool_name="workspace.read_file", tool_call_id="fixture", arguments={}, status="running")
    result = await dispatcher._execute_shared(Read(), "fixture", "workspace.read_file", {}, trace, 0.02)
    assert result.trace.error_code == "tool_timeout"
    decoded = json.loads(result.content)["result"]
    assert decoded["partial_reason"] == "tool_timeout"
    assert decoded["returned_char_ranges"] == [[0, 4]]
