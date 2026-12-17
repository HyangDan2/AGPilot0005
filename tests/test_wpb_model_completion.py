"""WP-B output and reservation regressions with a scripted model port."""

import pytest

from app.core.runtime_config import compute_recommended_budget
from app.runtime import graph
from app.runtime.delegation import Budget
from app.runtime.state import AgentState
from app.schemas.gateway import GatewayMessage, ModelReply, ModelUsage


class ModelPort:
    def __init__(self, reason):
        self.reply = ModelReply(content="Partial text", finish_reason=reason,
                                usage=ModelUsage(prompt_tokens=16, completion_tokens=4))
        self.output_limit = None

    async def execute(self, *, _structured=False, max_tokens=None, **kwargs):
        assert _structured
        self.output_limit = max_tokens
        return self.reply


@pytest.fixture
def model_run(monkeypatch):
    from app.core import runtime_config

    active = compute_recommended_budget(32768, 8192)
    contract = runtime_config.GatewayContractSnapshot(context_tokens=32768, max_output_tokens=8192)

    async def route_budget(*args):
        return active, True

    monkeypatch.setattr(runtime_config, "get_effective_route_budget", route_budget)
    monkeypatch.setattr(runtime_config, "gateway_contract_for", lambda *args: contract)

    async def run(reason="stop", budget_tokens=32768):
        port = ModelPort(reason)
        budget = Budget(model_calls=2, tool_calls=2, tokens=budget_tokens)
        state = AgentState(run_id="wpb", custom_client=port, delegation_budget=budget,
                           messages=[GatewayMessage(role="user", content="Write a report")])
        updates = await graph.model_node(state, disable_tools=True)
        return state, updates, port

    return run


@pytest.mark.asyncio
async def test_route_contract_sets_the_output_ceiling(model_run):
    _, _, port = await model_run()
    assert port.output_limit == 8192


@pytest.mark.asyncio
async def test_reservation_uses_dispatch_input_and_settles_provider_usage(model_run):
    state, _, port = await model_run(budget_tokens=12000)
    assert port.output_limit == 8192
    assert state.delegation_budget.tokens == 11980
    dispatch, = state.context_report["model_usage"]
    assert 8192 < dispatch["reserved_tokens"] < 12000
    assert dispatch["provider_prompt_tokens"] == 16
    assert dispatch["provider_completion_tokens"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["length", "max_tokens", "output_limit"])
async def test_token_limited_final_answer_is_partial(model_run, reason):
    state, updates, _ = await model_run(reason)
    assert updates["status"] == "partial"
    assert "output_truncated" in state.verification_partial_reasons
    assert updates["final_answer"] == "Partial text"
