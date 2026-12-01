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


def test_catalogue_names_the_adapter_parameters():
    catalogue = {entry["capability"]: entry for entry in LLMPlannerAdapter(Gateway()).capability_catalogue(CAPS)}
    search = catalogue["workspace.rag.search"]
    assert search["required_parameters"] == ["workspace_id", "query"]
    assert "limit" in search["optional_parameters"] and "document_filter" not in search["optional_parameters"]
    assert {"path", "content"} <= set(catalogue["workspace.file.write"]["required_parameters"])
