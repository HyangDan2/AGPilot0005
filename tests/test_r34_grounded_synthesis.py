import json

import pytest

from app.runtime.graph import model_node
from app.runtime.grounded_synthesis import EvidencePacket, packet_for, verify_draft
from app.runtime.state import AgentState
from app.schemas.gateway import GatewayMessage


CID = "cit_aa12"
SOURCE = "The approved gate is North Gate and the current delay is 13 minutes."


def draft(answer, *, citation=CID, quote=SOURCE):
    return json.dumps({"parts": [{"answer": answer, "support": [{"citation_id": citation, "quote": quote}]}], "abstain": False})


@pytest.mark.parametrize(("answer", "citation", "quote", "verdict"), [
    ("North Gate, 13 minutes", CID, SOURCE, "supported"),
    ("North Gate, 19 minutes", CID, SOURCE, "unsupported_value"),
    ("North Gate, 13 minutes", "cit_aa13", SOURCE, "citation"),
    ("North Gate, 13 minutes", CID, "The closure lasts for 13 minutes on Tuesday.", "citation"),
    ("The delay is not specified.", CID, SOURCE, "abstained"),
])
def test_draft_verifies_exact_quotes_known_citations_and_literals(answer, citation, quote, verdict):
    packet = EvidencePacket("What is the delay?", {CID: SOURCE}, "", "a")
    assert verify_draft(draft(answer, citation=citation, quote=quote), packet)[2] == verdict


def history(query="Which gate is approved?", *, empty=False):
    args = {"workspace_id": "test-workspace", "query": query}
    return [GatewayMessage(role="user", content=query), GatewayMessage(role="assistant", tool_calls=[{
        "id": "search", "function": {"name": "workspace_retrieve", "arguments": json.dumps(args)}}]),
        GatewayMessage(role="tool", tool_call_id="search", name="workspace_retrieve", content=json.dumps({
            "status": "ok", "tool": "workspace_retrieve", "result": {
                "context_text": "" if empty else f"citation_id={CID}\n{SOURCE}",
                "excerpts": [] if empty else [{"citation_id": CID, "text": SOURCE}],
                "retrieved": [{"excerpt": "DISTRACTOR MUST NOT BE SENT"}],
            }}))]


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("strategy", [None, "grounded_synthesis", "selective_verification", "evidence_abstention"])
async def test_grounded_dispatch_and_abstain_replacement_stay_off(monkeypatch, empty, strategy):
    """WO-B01-S03 C-4 (PO decision) replaces the R34 behaviour this test used to pin: even with the
    flag on, a matching evidence packet and any evidence strategy, the model's own single call runs,
    its answer is delivered unchanged, and no synthesis/repair dispatch or abstention text appears."""
    monkeypatch.setenv("AGCORE_GROUNDED_SYNTHESIS_ENABLED", "true")
    requests, visible = [], []

    class Client:
        async def execute(self, **kwargs):
            requests.append(kwargs)
            return "North Gate, 19 minutes", [], "stop"

    async def delta(value):
        visible.append(value)

    state = AgentState(run_id="grounding-test", service_id="agcore-test", custom_client=Client(),
                       messages=history(empty=empty), context_report={})
    assert packet_for(state.messages, "", inspect_only=True) is not None  # the packet would match
    result = await model_node(state, on_delta=delta, disable_tools=True, evidence_strategy_override=strategy)
    assert len(requests) == 1 and requests[0].get("response_format") is None        # 0 grounded dispatch
    assert result["messages"][-1].content == "North Gate, 19 minutes"               # 0 answer replacement
    assert "근거를 확인할 수 없습니다" not in str(visible) and "do not establish" not in str(visible)
    assert "grounded_synthesis" not in state.context_report


def test_grounding_does_not_intercept_write_intents_and_mismatched_tool_pairs(monkeypatch):
    monkeypatch.setenv("AGCORE_GROUNDED_SYNTHESIS_ENABLED", "true")
    assert packet_for(history("Can you write the report?"), "") is None
    messages = history()
    messages[-1].tool_call_id = "unrelated"
    assert packet_for(messages, "") is None


def test_single_supported_answer_part_can_cover_both_time_and_place():
    source = "The gate staff brief begins at 08:15 in Room Quartz."
    packet = EvidencePacket("When and where is the gate staff brief?", {CID: source}, "", "a")
    assert verify_draft(draft("08:15 in Room Quartz.", quote=source), packet)[2] == "supported"
    assert verify_draft(draft("Room Quartz.", quote=source), packet)[2] == "completeness"
