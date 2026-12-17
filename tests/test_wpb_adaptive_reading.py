"""Outline and bounded section summaries through a scripted run model."""

import pytest

from app.core.runtime_config import compute_recommended_budget
from app.runtime import adaptive_reading
from app.runtime.delegation import Budget
from app.runtime.state import AgentState
from app.schemas.gateway import ModelReply, ModelUsage


def test_outline_returns_source_offsets_without_body():
    source = "# One\nfirst body\n## Nested\nsecond body\n# Three\nthird body"
    headings = adaptive_reading.outline(source)
    assert [(h["title"], h["level"]) for h in headings] == [("One", 1), ("Nested", 2), ("Three", 1)]
    assert [h["start"] for h in headings] == [0, source.index("##"), source.index("# Three")]
    assert headings[-1]["end"] == len(source)
    assert "second body" not in repr(headings)


@pytest.mark.asyncio
async def test_summary_uses_run_budget_and_retains_only_successful_returned_ranges(monkeypatch):
    from app.core import runtime_config

    class Port:
        async def execute(self, *, messages, _structured, **kwargs):
            assert _structured and kwargs["tools"] is None
            return ModelReply(content="summary only", finish_reason="length",
                              usage=ModelUsage(prompt_tokens=23, completion_tokens=3))

    async def budget(*args):
        return compute_recommended_budget(32768, 8192), False

    monkeypatch.setattr(runtime_config, "get_effective_route_budget", budget)
    state = AgentState(run_id="test", custom_client=Port(), delegation_budget=Budget(4, 2, 16000))
    raw = "A source fragment the parent model must not see."
    result = await adaptive_reading.summarize(state, raw, {"file_id": "f"}, "summarize", 0, len(raw))
    assert result["partial_reason"] == "output_truncated"
    assert result["returned_char_ranges"] == []
    assert raw not in repr(result)
    assert state.delegation_budget.model_calls == 3
    assert state.delegation_budget.tokens == 15974
    assert state.context_report["model_usage"][0]["purpose"] == "document_summary"


@pytest.mark.asyncio
async def test_tool_deadline_keeps_verified_summary_prefix_and_stops_dispatch(monkeypatch):
    import asyncio

    from app.core import runtime_config
    from app.runtime.fence import ToolExecutionWindow, current_tool_window

    class Port:
        def __init__(self):
            self.timeouts = []

        async def execute(self, *, messages, _structured, timeout_seconds, **kwargs):
            self.timeouts.append(timeout_seconds)
            if len(self.timeouts) == 2:
                await asyncio.sleep(1)
            return ModelReply(content="Verified segment", usage=ModelUsage(prompt_tokens=10, completion_tokens=2))

    async def budget(*args):
        active = compute_recommended_budget(32768, 8192)
        return active.model_copy(update={"batch_prompt_bytes": 4000}), False

    monkeypatch.setattr(runtime_config, "get_effective_route_budget", budget)
    port = Port()
    state = AgentState(run_id="test", custom_client=port, delegation_budget=Budget(5, 2, 32000))
    source = "a" * 12000
    token = current_tool_window.set(ToolExecutionWindow(asyncio.get_running_loop().time() + 0.04))
    try:
        result = await adaptive_reading.summarize(
            state, source, {"file_id": "doc", "revision": 1}, "summarize", 0, len(source),
        )
    finally:
        current_tool_window.reset(token)

    assert result["partial_reason"] == "tool_timeout"
    assert result["returned_char_ranges"] == [[0, 4000]]
    assert result["next_offset_chars"] == 4000
    assert 0 < port.timeouts[1] <= port.timeouts[0] <= 0.04


@pytest.mark.asyncio
async def test_identical_verified_summary_reuses_successful_segments(monkeypatch):
    from app.core import runtime_config

    class Port:
        calls = 0

        async def execute(self, *, messages, _structured, **kwargs):
            self.calls += 1
            return ModelReply(content="summary", usage=ModelUsage(prompt_tokens=10, completion_tokens=2))

    async def budget(*args):
        return compute_recommended_budget(32768, 8192), False

    monkeypatch.setattr(runtime_config, "get_effective_route_budget", budget)
    port = Port()
    state = AgentState(run_id="test", custom_client=port, delegation_budget=Budget(5, 3, 32000))
    source = "A pinned section"
    meta = {"file_id": "doc", "revision": 1, "content_hash": "sha256:verified"}
    first = await adaptive_reading.summarize(state, source, meta, "summarize", 0, len(source))
    second = await adaptive_reading.summarize(state, source, meta, "summarize", 0, len(source))
    revised = await adaptive_reading.summarize(state, source, {**meta, "revision": 2}, "summarize", 0, len(source))
    assert first["summaries"] == second["summaries"] == revised["summaries"]
    assert first["reused_segments"] == revised["reused_segments"] == 0
    assert second["reused_segments"] == 1
    assert port.calls == 2
