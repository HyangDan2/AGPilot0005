"""Regressions for the opt-in R3.4 Wave 1 runtime paths."""

from types import SimpleNamespace

import pytest

from app.runtime import conversation_archive as archive
from app.runtime.context import ContextManager
from app.runtime.graph import model_node
from app.runtime.state import AgentState
from app.schemas.gateway import GatewayMessage
from app.workspace.retrieval import WorkspaceRetriever


@pytest.mark.parametrize(("scores", "retained"), [
    ([0.744, 0.679, 0.675, 0.672, 0.668], True),
    ([0.744, 0.740, 0.740, 0.739, 0.738], False),
])
def test_relative_gate_keeps_a_semantic_leader_but_rejects_flat_candidates(scores, retained):
    results = [SimpleNamespace(file_id=str(i), vector_score=score, matched_by=["vector"])
               for i, score in enumerate(scores)]
    evidence = {"found": False, "min_similarity": 0.55}
    WorkspaceRetriever._retain_plausible_evidence(results, evidence)
    assert evidence["found"] is retained
    assert evidence.get("tentative", False) is retained
    for item in results:
        item.file_id = "same-document"
    evidence = {"found": False, "min_similarity": 0.55}
    WorkspaceRetriever._retain_plausible_evidence(results, evidence)
    assert evidence == {"found": False, "min_similarity": 0.55}


def test_extractive_state_tracks_current_history_and_assistant_provenance():
    first = [{"message_id": "u1", "role": "user", "content": "The cooling setpoint is 16 degrees."}]
    previous = archive.update_intelligence_state([], first)
    delta = [{"message_id": "a1", "role": "assistant", "content": "The cooling setpoint is 25 degrees."},
             {"message_id": "u2", "role": "user", "content": "Correction: The cooling setpoint is 18 degrees."}]
    records = archive.update_intelligence_state(previous, delta)
    assert previous[0]["status"] == "active"
    assert [(item["source_ref"], item["status"]) for item in records] == [("u1", "superseded"), ("u2", "active")]
    assert records[1]["supersedes_id"] == records[0]["fact_id"]
    assert archive.update_intelligence_state(records, delta) == records
    assert "16 degrees" not in archive.render_intelligence_state(records, 200, len)
    assert "[superseded u1]" in archive.render_intelligence_state(records, 500, len, history=True)


def test_context_projection_keeps_tool_pair_and_request_and_hides_state_metadata(monkeypatch):
    monkeypatch.setenv("AGCORE_SEMANTIC_COMPACTION_ENABLED", "true")
    older = [GatewayMessage(role="user", content="Decision: access is restricted to the morning shift."),
             GatewayMessage(role="assistant", content="Ordinary verified reply. " * 700)]
    mandatory = GatewayMessage(role="system", content="Mandatory policy")
    request = GatewayMessage(role="user", content="Complete the current review.")
    tool = GatewayMessage(role="tool", tool_call_id="read", content="Accessible")
    call = GatewayMessage(role="assistant", tool_calls=[{"id": "read", "function": {"name": "read", "arguments": "{}"}}])
    result, stats = ContextManager().compact_with_report([mandatory, *older, request, call, tool], budget_tokens=1600)
    assert result[-3:] == [request, call, tool]
    assert result[0] == mandatory
    assert "morning shift" in result[1].content
    assert "_conversation_state_records" not in result[1].model_dump()
    assert stats.after_tokens <= 1600


def test_archive_extractive_summary_survives_restart_and_respects_lineage(monkeypatch, tmp_path):
    monkeypatch.setenv("AGCORE_SEMANTIC_COMPACTION_ENABLED", "true")
    key = ("t", "owner", "service", "test")
    store = archive.ConversationArchive(tmp_path / "archive.sqlite3")
    turns = ["The reserve level is 34 liters.", "Correction: The reserve level is 57 liters.",
             *(["Describe the audit window. " * 80] * 4), "What is the current reserve level?"]
    parent = None
    for index, content in enumerate(turns):
        message_id = f"u{index}"
        store.sync_turn(key, {"client_message_id": message_id, "last_synced_message_id": parent}, content)
        parent = store.record_assistant(key, branch_id="main", parent_id=message_id, content="Acknowledged.",
                                        status="complete")["message_id"]
    args = {"branch_id": "main", "turn_message_id": "u6", "budget_tokens": 1500}
    out = store.assemble(key, **args, query=turns[-1])
    assert "57 liters" in out["summary_block"]
    assert "34 liters" not in out["summary_block"]
    reopened = archive.ConversationArchive(tmp_path / "archive.sqlite3")
    assert "57 liters" in reopened.assemble(key, **args)["summary_block"]
    assert "[superseded u0]" in reopened.assemble(key, **args, query="What was the previous value?")["summary_block"]
    assert reopened.history(key)[0]["content"] == turns[0]
    assert reopened.assemble(("t", "someone-else", "service", "test"), **args)["summary_block"] == ""


@pytest.mark.asyncio
async def test_adaptive_budget_at_normal_model_entry_preserves_active_tool_batch(monkeypatch):
    manager = ContextManager()
    policy = GatewayMessage(role="system", content="Require a citation for commitments.")
    old_request = GatewayMessage(role="user", content="Search the earlier notes.")
    old_call = GatewayMessage(role="assistant", tool_calls=[{"id": "old", "function": {"name": "read", "arguments": "{}"}}])
    old_reply = GatewayMessage(role="tool", tool_call_id="old", content="Older reference material. " * 265)
    request = GatewayMessage(role="user", content="Compare the current signed approval and cite both items.")
    calls = GatewayMessage(role="assistant", tool_calls=[{"id": name, "function": {"name": "read", "arguments": "{}"}}
                                                        for name in ("active-1", "active-2")])
    reply = GatewayMessage(role="tool", tool_call_id="active-1", content="Reference A. " * 35 + "Ends with the approval condition.")
    second = GatewayMessage(role="tool", tool_call_id="active-2", content="Reference B.")
    wire_messages = [policy, old_request, old_call, old_reply, request, calls, reply, second]
    raw = []

    class Capture:
        async def execute(self, messages, **kwargs):
            raw.append(messages)
            return "done", [], "stop"

    for enabled in ("false", "true"):
        monkeypatch.setenv("AGCORE_ADAPTIVE_CONTEXT_BUDGET_ENABLED", enabled)
        state = AgentState(run_id="budget-" + enabled, service_id="agcore-test", messages=wire_messages,
                           tool_call_count=2, custom_client=Capture(), context_report={})
        await model_node(state, context_budget_override=1800, disable_tools=True)
        if enabled == "true":
            assert state.context_report["adaptive_context_budget"][0]["focus"] == "tool"

    baseline, candidate = raw
    assert candidate[-4:] == [request, calls, reply, second]
    assert candidate[0] == policy
    assert manager.estimate_messages_tokens(candidate) < manager.estimate_messages_tokens(baseline) <= 1800
    weights = manager.allocate_budget(wire_messages, budget_tokens=1800, focus="grounded")
    fixed = manager.allocate_budget(wire_messages, budget_tokens=1800)
    assert weights.evidence_budget > fixed.evidence_budget
    assert weights.input_budget == fixed.input_budget
