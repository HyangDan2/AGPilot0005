"""WO-R3.2 item 3/4: the LLM planner contract reaches the model and names real parameters.

Found on the real model (Pi QA route): the route's system_prompt_mode=override dropped the planner's
system message (the model answered with one tool call), and the catalogue listed bare capability
names, so the model invented parameters (document_filter) the adapter rejected.
"""
from __future__ import annotations

import asyncio
import json

from app.workflow.planner import LLMPlannerAdapter, PlannerRequest
from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec

CAPS = ["workspace.rag.search", "office.xlsx.analyze", "office.pptx.generate", "workspace.file.write"]


def _test_registry() -> UnifiedToolRegistry:
    reg = UnifiedToolRegistry()
    reg.register(UnifiedToolSpec(
        name="rag_search",
        namespace="workspace",
        capability="workspace.rag.search",
        source="agtools",
        description="Search workspace files.",
        input_schema={
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "query": {"type": "string"},
                "limit": {"type": "integer"},
                "doc_id": {"type": "string"},
            },
            "required": ["workspace_id", "query"],
        },
    ))
    reg.register(UnifiedToolSpec(
        name="file_write",
        namespace="workspace",
        capability="workspace.file.write",
        source="agtools",
        description="Write a workspace file.",
        side_effect="write",
        permission="write",
        input_schema={
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["workspace_id", "path", "content"],
        },
    ))
    reg.register(UnifiedToolSpec(
        name="xlsx_analyze",
        namespace="office",
        capability="office.xlsx.analyze",
        source="agtools",
        description="Analyze spreadsheet.",
        input_schema={
            "type": "object",
            "properties": {"workspace_id": {"type": "string"}, "file_ref": {"type": "string"}},
            "required": ["workspace_id", "file_ref"],
        },
    ))
    reg.register(UnifiedToolSpec(
        name="pptx_generate",
        namespace="office",
        capability="office.pptx.generate",
        source="agtools",
        description="Generate presentation.",
        side_effect="write",
        permission="write",
        input_schema={
            "type": "object",
            "properties": {"workspace_id": {"type": "string"}, "title": {"type": "string"}},
            "required": ["workspace_id", "title"],
        },
    ))
    return reg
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
    adapter = LLMPlannerAdapter(gateway, registry=_test_registry())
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
    catalogue = {entry["capability"]: entry for entry in LLMPlannerAdapter(Gateway(), registry=_test_registry()).capability_catalogue(CAPS)}
    search = catalogue["workspace.rag.search"]
    assert search["required_parameters"] == ["workspace_id", "query"]
    assert "limit" in search["optional_parameters"] and "document_filter" not in search["optional_parameters"]
    assert {"path", "content"} <= set(catalogue["workspace.file.write"]["required_parameters"])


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


def test_workflow_and_r1_share_the_compiled_graph():
    import importlib.util
    from app.runtime.langgraph_r1 import _get_compiled_graph

    assert _get_compiled_graph() is _get_compiled_graph()
    assert importlib.util.find_spec("app.workflow.runtime") is None


def test_binding_preflight_resolves_flat_capability_keys_and_checks_dependencies():
    import pytest
    from app.workflow.planner import BindingResolutionError, BindingResolver, ExecutionPlan, PlanStep, validate_plan_bindings

    resolver = BindingResolver(context={'params': {'workspace.rag.search': {'query': 'handover'}}})
    read = PlanStep(step_id='read', capability='workspace.rag.search', output_key='matches',
                    input_bindings={'query': '$context.params.workspace.rag.search.query'})
    write = PlanStep(step_id='write', capability='workspace.file.write', depends_on=('read',),
                     input_bindings={'content': {'$ref': '$outputs.matches.hits[0].snippet'}})
    assert resolver.resolve(read.input_bindings['query']) == 'handover'
    validate_plan_bindings(ExecutionPlan(plan_id='plan_valid', steps=(read, write)), resolver)
    with pytest.raises(BindingResolutionError, match='missing_dependency'):
        validate_plan_bindings(ExecutionPlan(plan_id='plan_invalid', steps=(read, write.model_copy(update={'depends_on': ()}))), resolver)
    with pytest.raises(BindingResolutionError, match='unknown_root|malformed_reference'):
        resolver.resolve('$approved.token')


def test_conflicting_capability_keys_fail_closed():
    import pytest
    from app.workflow.planner import BindingResolutionError, BindingResolver

    resolver = BindingResolver(context={'params': {'workspace.rag.search': {'query': 'one'},
        'workspace': {'rag': {'search': {'query': 'two'}}}}})
    with pytest.raises(BindingResolutionError, match='ambiguous_capability_parameter'):
        resolver.resolve('$context.params.workspace.rag.search.query')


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
