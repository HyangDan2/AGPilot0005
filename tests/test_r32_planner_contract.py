"""WO-R3.2 item 3/4: the LLM planner contract reaches the model and names real parameters.

Found on the real model (Pi QA route): the route's system_prompt_mode=override dropped the planner's
system message (the model answered with one tool call), and the catalogue listed bare capability
names, so the model invented parameters (document_filter) the adapter rejected.
"""
from __future__ import annotations

import asyncio
import json

from app.workflow.planner import LLMPlannerAdapter, PlannerRequest

CAPS = ["workspace.rag.search", "office.xlsx.analyze", "office.pptx.generate", "workspace.file.write"]
PLAN = {"goal": "g", "steps": [
    {"step_id": "s1", "capability": "workspace.rag.search", "input_bindings": {"workspace_id": "$scope.workspace_id", "query": "q"}},
    {"step_id": "s2", "capability": "workspace.file.write", "depends_on": ["s1"],
     "input_bindings": {"workspace_id": "$scope.workspace_id", "path": "a.md", "content": "x"}}]}


class Reply:
    def __init__(self, content):
        self.content = content


class Gateway:
    def __init__(self, refuse_instructions=False):
        self.calls, self.refuse = [], refuse_instructions

    async def complete(self, **kwargs):
        self.calls.append(kwargs)
        if self.refuse and "task_instructions" in kwargs:
            raise RuntimeError('422 {"code": "invalid_task_instructions"}')
        return Reply(json.dumps(PLAN))


def _plan(gateway):
    adapter = LLMPlannerAdapter(gateway)
    return asyncio.run(adapter.aplan(PlannerRequest(query="q", available_capabilities=tuple(CAPS)),
                                     available_capabilities=CAPS, max_steps=10, max_retries=1, token_limit=100000))


def test_contract_travels_as_task_instructions_without_persona():
    gateway = Gateway()
    plan = _plan(gateway)
    call = gateway.calls[0]
    assert "R3 workflow planner" in call["task_instructions"] and call["include_persona"] is False
    assert [step.step_id for step in plan.steps] == ["s1", "s2"]


def test_route_without_task_instructions_falls_back_to_the_system_message():
    gateway = Gateway(refuse_instructions=True)
    _plan(gateway)
    assert len(gateway.calls) == 2 and "task_instructions" not in gateway.calls[1]
    assert gateway.calls[1]["reasoning_effort"] == "off"


def test_plan_is_requested_without_reasoning():
    # Production HD2AI Beta runs with reasoning on: thinking used up the plan's output budget and
    # the Gateway answered 422 output_limit, so the planner fell back to the deterministic plan.
    gateway = Gateway()
    _plan(gateway)
    assert gateway.calls[0]["reasoning_effort"] == "off"


def test_catalogue_names_the_adapter_parameters():
    catalogue = {entry["capability"]: entry for entry in LLMPlannerAdapter(Gateway()).capability_catalogue(CAPS)}
    search = catalogue["workspace.rag.search"]
    assert search["required_parameters"] == ["workspace_id", "query"]
    assert "limit" in search["optional_parameters"] and "document_filter" not in search["optional_parameters"]
    assert {"path", "content"} <= set(catalogue["workspace.file.write"]["required_parameters"])


def test_semantic_planner_returns_goals_in_the_existing_plan_and_honors_effort(monkeypatch):
    from app.workflow.planner import Planner

    monkeypatch.setenv('AGCORE_R34_SEMANTIC_PLANNER', 'true')
    semantic = {'intent': 'workflow', 'objective': 'Find the source',
                'criteria': [{'requirement': 'Find the source', 'step_ids': ['s1']}]}
    gateway = ScriptedGateway({**PLAN, 'semantic': semantic})
    decision = asyncio.run(Planner(llm=LLMPlannerAdapter(gateway)).aplan(
        PlannerRequest(query='Find the source', available_capabilities=tuple(CAPS), budget={'reasoning_effort': 'low'})))
    assert decision.plan.semantic.criteria[0].step_ids == ('s1',)
    assert len(gateway.calls) == 1 and gateway.calls[0]['reasoning_effort'] == 'low'


def test_semantic_planner_rejects_missing_step_reference_without_fallback(monkeypatch):
    import pytest
    from app.workflow.planner import LLMPlannerError, Planner

    monkeypatch.setenv('AGCORE_R34_SEMANTIC_PLANNER', 'true')
    semantic = {'intent': 'workflow', 'objective': 'Find the source',
                'criteria': [{'requirement': 'Find the source', 'step_ids': ['unknown']}]}
    gateway = ScriptedGateway({**PLAN, 'semantic': semantic})
    with pytest.raises(LLMPlannerError, match='semantic_decision_invalid'):
        asyncio.run(Planner(llm=LLMPlannerAdapter(gateway)).aplan(
            PlannerRequest(query='Find the source', available_capabilities=tuple(CAPS))))
    assert len(gateway.calls) == 1


def test_explicit_direct_mode_uses_no_semantic_planning_call(monkeypatch):
    from app.workflow.planner import Planner

    monkeypatch.setenv('AGCORE_R34_SEMANTIC_PLANNER', 'true')
    gateway = ScriptedGateway(PLAN)
    decision = asyncio.run(Planner(llm=LLMPlannerAdapter(gateway)).aplan(PlannerRequest(query='Explain', execution_mode='direct')))
    assert decision.route == 'direct_chat' and not gateway.calls


def test_verified_call_budget_reserves_only_the_requested_output(monkeypatch):
    from math import ceil
    from app.core import runtime_config as config

    class GatewayLimits:
        route = 'synthetic-r34'

        async def get_route_limits(self, _route):
            return {'context_tokens': context, 'max_output_tokens': 16_384, 'model_label': 'synthetic'}

    for context in (32_768, 65_536, 131_072, 262_144, 524_288):
        monkeypatch.setattr(config, '_ACTIVE_CONFIG', config.AgentRuntimeConfig())
        limit, output = asyncio.run(config.get_call_token_limits(GatewayLimits(), output_tokens=4096))
        assert output == 4096 and limit == context - 4096 - ceil(context * 0.05)

    class UnconfirmedGateway:
        route = 'unknown-r34'

    monkeypatch.setattr(config, '_ACTIVE_CONFIG', config.AgentRuntimeConfig())
    monkeypatch.setenv('AGCORE_CONTEXT_BUDGET_TOKENS', '12000')
    limit, output = asyncio.run(config.get_call_token_limits(UnconfirmedGateway(), output_tokens=16_384))
    assert limit == 12_000 and output < 16_384


def test_semantic_replan_dispatches_validated_read_only_replacement(monkeypatch):
    from app.workflow import ExecutionContext, Planner, UnifiedToolRegistry, UnifiedToolSpec, WorkflowRunRequest, WorkflowRuntime
    from app.workflow.office_adapter import OfficeAdapterError

    monkeypatch.setenv('AGCORE_R34_SEMANTIC_PLANNER', 'true')
    monkeypatch.setenv('AGCORE_R34_SEMANTIC_REPLAN', 'true')
    monkeypatch.delenv('AGCORE_R34_SEMANTIC_GOAL', raising=False)
    observed = []

    async def primary():
        observed.append('primary')
        raise OfficeAdapterError('file_not_found')

    async def mirror():
        observed.append('mirror')
        return {'permit': 'KJ-78'}

    registry = UnifiedToolRegistry()
    for name, callback in [('primary', primary), ('mirror', mirror)]:
        registry.register(UnifiedToolSpec(namespace='qa', name=name, capability=f'qa.{name}', side_effect='read'),
                          handler=callback)

    class ReplacementGateway(Gateway):
        async def complete(self, **kwargs):
            self.calls.append(kwargs)
            step_id, capability = ('new-step', 'qa.mirror') if len(self.calls) > 1 else ('initial', 'qa.primary')
            return Reply(json.dumps({'semantic': {'intent': 'workflow', 'objective': 'Read the permit',
                'criteria': [{'requirement': 'Read the permit', 'step_ids': [step_id]}]},
                'steps': [{'step_id': step_id, 'capability': capability}]}))

    gateway = ReplacementGateway()
    runtime = WorkflowRuntime(registry=registry, planner=Planner(llm=LLMPlannerAdapter(gateway, registry=registry)))
    result = asyncio.run(runtime.start(
        WorkflowRunRequest(query='Read the permit', capabilities=['qa.primary', 'qa.mirror']),
        ExecutionContext(tenant_id='qa', owner_id='qa', service_id='qa'),
    ))
    assert result.status == 'completed' and observed == ['primary', 'mirror']
    assert len(gateway.calls) == len(result.trajectory['replans']) + 1 == 2


class ScriptedGateway(Gateway):
    def __init__(self, plan):
        super().__init__()
        self.plan = plan

    async def complete(self, **kwargs):
        self.calls.append(kwargs)
        return Reply(json.dumps(self.plan))


def test_step_field_written_inside_bindings_is_lifted_and_unknown_names_dropped():
    # Production Beta route: the model wrote output_key inside the bindings of
    # workspace.file.write; the adapter refused the call and the memo was never written.
    plan = _plan(ScriptedGateway({"goal": "g", "steps": [
        {"step_id": "s1", "capability": "workspace.rag.search",
         "input_bindings": {"workspace_id": "$scope.workspace_id", "query": "q", "doc_id": "d1"}},
        {"step_id": "s2", "capability": "workspace.file.write", "depends_on": ["s1"],
         "input_bindings": {"workspace_id": "$scope.workspace_id", "path": "reports/m.md", "content": "x",
                            "output_key": "memo", "document_filter": "spec"}}]}))
    search, write = plan.steps
    assert search.input_bindings["doc_id"] == "d1"
    assert set(write.input_bindings) == {"workspace_id", "path", "content"}
    assert write.output_key == "memo"
    assert any("moved output_key" in note for note in plan.notes)
    assert any("dropped unknown parameter document_filter" in note for note in plan.notes)


def test_model_step_missing_a_required_parameter_rejects_the_model_plan():
    import pytest

    from app.workflow.planner import LLMPlannerError

    with pytest.raises(LLMPlannerError) as info:
        _plan(ScriptedGateway({"goal": "g", "steps": [
            {"step_id": "s1", "capability": "workspace.file.write",
             "input_bindings": {"workspace_id": "$scope.workspace_id", "content": "x"}}]}))
    assert info.value.code == "llm_plan_step_invalid" and "missing path" in str(info.value.detail)
