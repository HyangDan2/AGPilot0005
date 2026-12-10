"""WO-UAT-01 WP-05: bounded recovery - no identical retry, no detour around a denial."""

from __future__ import annotations

import json

from app.runtime.recovery import screen
from app.schemas.agent import ToolExecutionTrace
from app.schemas.gateway import FunctionCall, ToolCall


def call(name, call_id="c1", **args):
    return ToolCall(id=call_id, function=FunctionCall(name=name, arguments=json.dumps(args)))


def failed(name, code, **args):
    return ToolExecutionTrace(step=1, tool_name=name, tool_call_id="t", arguments=args, status="failed", error_code=code)


def test_identical_failed_call_is_not_repeated_and_names_the_recovery():
    traces = [failed("workspace_read_file", "index_not_ready", workspace_id="w", file_id="f", mode="indexed_chunks")]
    execute, refused = screen(traces, [call("workspace_read_file", workspace_id="w", file_id="f", mode="indexed_chunks")])
    assert execute == [] and refused[0]["code"] == "repeated_failure"
    assert refused[0]["payload"]["previous_code"] == "index_not_ready"
    # U2.6 PRE-GATE FIX-02: the recovery is a structured hint (attempt 2 of 2, final)
    assert "direct_parse" in refused[0]["payload"]["recovery"]["hint"]
    assert refused[0]["payload"]["recovery"]["final"] is True


def test_the_recovery_itself_is_allowed():
    traces = [failed("workspace_read_file", "index_not_ready", workspace_id="w", file_id="f", mode="indexed_chunks")]
    execute, refused = screen(traces, [call("workspace_read_file", workspace_id="w", file_id="f", mode="direct_parse")])
    assert len(execute) == 1 and refused == []


def test_a_denied_target_cannot_be_reached_through_another_tool():
    traces = [failed("workspace_read_file", "forbidden", workspace_id="w", file_id="secret")]
    calls = [call("workspace_retrieve", "a", workspace_id="w", query="x", file_id="secret"),
             call("document.read_chunk", "b", doc_id="other", chunk_id="1")]
    execute, refused = screen(traces, calls)
    assert [c.id for c in execute] == ["b"]
    assert refused[0]["code"] == "access_denied_stop" and refused[0]["payload"]["target"] == {"file_id": "secret"}


def test_workspace_level_denial_blocks_only_workspace_wide_calls():
    traces = [failed("workspace_list_files", "permission_denied", workspace_id="w")]
    execute, refused = screen(traces, [call("workspace_list_files", "a", workspace_id="w"),
                                        call("workspace_list_files", "b", workspace_id="other")])
    assert [c.id for c in execute] == ["b"] and refused[0]["code"] == "access_denied_stop"


def test_successful_history_never_blocks():
    ok = ToolExecutionTrace(step=1, tool_name="workspace_read_file", tool_call_id="t",
                            arguments={"workspace_id": "w", "file_id": "f"}, status="completed")
    execute, refused = screen([ok], [call("workspace_read_file", workspace_id="w", file_id="f")])
    assert len(execute) == 1 and refused == []
