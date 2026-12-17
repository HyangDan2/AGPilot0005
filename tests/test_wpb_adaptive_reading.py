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
