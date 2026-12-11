"""WO-B01-S02-INT01-R1 WP-01A: REG-01 (DC-02 vs targetless read-only tools).

DC-02 stays a file-content rule. A read-only tool whose schema has no file target (a scoped search) is
recovered from a correctable argument error only when the SAME tool completes with corrected arguments
and returns a tool result. Everything else keeps failing.  REG-T01 is the original failing test
``tests/test_r35_autonomous_agent.py::test_r35_lazy_skill_load_and_schema_validation_via_dispatcher``;
REG-T06 is the existing DC-02 suite (``tests/test_b01_s02_u26_gate1_locator_recovery.py``).
"""
from __future__ import annotations

from typing import Any

import pytest

from app.runtime.autonomous_harness import run_autonomous_agent
from app.schemas.gateway import GatewayMessage
from app.tools.policy import tool_policy
from app.workflow.registry import UnifiedToolSpec
from tests.test_r35_autonomous_agent import _ctx, _MockOffice, _ScriptedClient, _tc


@pytest.fixture(autouse=True)
def _register_portable_service(monkeypatch):
    monkeypatch.setattr(tool_policy, "is_registered_service", lambda sid: sid == "portable")
    monkeypatch.setattr(tool_policy, "is_tool_allowed", lambda _tool, sid: (sid == "portable", None))


def _err(code: str) -> RuntimeError:
    exc = RuntimeError(code)
    exc.code = code  # type: ignore[attr-defined]
    return exc


def _registry(office: _MockOffice, *, empty_search: bool = False, no_text_layer: bool = False):
    reg = office.to_registry()

    async def _empty(**params: Any):
        office.calls.append({"capability": "probe.scan", "params": dict(params)})
        return None

    async def _doc_info(**params: Any):
        office.calls.append({"capability": "probe.doc_info", "params": dict(params)})
        # metadata of the file only: no text, chunk, page or citation
        return {"path": params["path"], "size_bytes": 31, "mime": "text/markdown"}

    async def _outline(**params: Any):
        office.calls.append({"capability": "probe.outline", "params": dict(params)})
        raise _err("text_not_available")

    if empty_search:
        reg.register(UnifiedToolSpec(
            name="scan", namespace="probe", capability="probe.scan", source="builtin",
            description="Scoped search without a file target.",
            input_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        ), handler=_empty)
    reg.register(UnifiedToolSpec(
        name="doc_info", namespace="probe", capability="probe.doc_info", source="builtin",
        description="Read file information.",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    ), handler=_doc_info)
    if no_text_layer:
        reg.register(UnifiedToolSpec(
            name="outline", namespace="probe", capability="probe.outline", source="builtin",
            description="Outline of a document.",
            input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        ), handler=_outline)
    return reg


async def _run(office: _MockOffice, turns, caps, **reg_kw):
    return await run_autonomous_agent(
        query="Find the Q4 target", context=_ctx(), authenticated=True, allowed_capabilities=caps,
        client=_ScriptedClient(turns), unified_registry=_registry(office, **reg_kw), backing_store=office,
    )


def _calls(*pairs):
    return [GatewayMessage(role="assistant", content=None, tool_calls=[_tc(f"c{i}", n, a)])
            for i, (n, a) in enumerate(pairs, 1)]


@pytest.mark.asyncio
async def test_reg_t02_targetless_search_corrected_retry_recovers():
    office = _MockOffice()
    res = await _run(office, _calls(("workspace.rag.search", {}), ("workspace.rag.search", {"query": "420M"}))
                     + [GatewayMessage(role="assistant", content="The Q4 target is 420M KRW.")],
                     ["workspace.rag.search"])
    assert [(t.tool_name, t.status, t.error_code) for t in res.traces] == [
        ("workspace.rag.search", "failed", "invalid_arguments"), ("workspace.rag.search", "completed", None)]
    assert res.status == "completed"
    assert len(office.calls) == 1  # the invalid call never reached the backend; no system-built call


@pytest.mark.asyncio
async def test_reg_t03a_retry_that_fails_again_stays_failed():
    office = _MockOffice()
    res = await _run(office, _calls(("workspace.rag.search", {}), ("workspace.rag.search", {}))
                     + [GatewayMessage(role="assistant", content="The Q4 target is 420M KRW.")],
                     ["workspace.rag.search"])
    assert res.status == "failed"
    assert (res.error or {}).get("code") == "tool_failed_unrecovered"


@pytest.mark.asyncio
async def test_reg_t03b_retry_without_a_tool_result_stays_failed():
    office = _MockOffice()
    res = await _run(office, _calls(("probe.scan", {}), ("probe.scan", {"query": "420M"}))
                     + [GatewayMessage(role="assistant", content="The Q4 target is 420M KRW.")],
                     ["probe.scan"], empty_search=True)
    assert [t.status for t in res.traces] == ["failed", "completed"]
    assert res.status == "failed"
    assert (res.error or {}).get("code") == "tool_failed_unrecovered"


@pytest.mark.asyncio
async def test_reg_t04_file_target_tool_missing_target_keeps_dc02():
    """The schema takes ``path``: a call that omitted it is a file read with a missing target, not a
    targetless tool. The corrected retry returns only metadata, so DC-02 keeps the run failed."""
    office = _MockOffice()
    res = await _run(office, _calls(("probe.doc_info", {}), ("probe.doc_info", {"path": "docs/spec.md"}))
                     + [GatewayMessage(role="assistant", content="The Q4 target is 420M KRW.")],
                     ["probe.doc_info"])
    assert [t.status for t in res.traces] == ["failed", "completed"]
    assert res.status == "failed"
    assert (res.error or {}).get("code") == "tool_failed_unrecovered"


@pytest.mark.asyncio
async def test_reg_t05_unrelated_tool_success_is_not_recovery():
    office = _MockOffice()
    res = await _run(office, _calls(("workspace.rag.search", {}),
                                    ("office.docx.compare", {"base_ref": "a.docx", "target_ref": "b.docx"}))
                     + [GatewayMessage(role="assistant", content="The Q4 target is 420M KRW.")],
                     ["workspace.rag.search", "office.docx.compare"])
    assert [t.status for t in res.traces] == ["failed", "completed"]
    assert res.status == "failed"
    assert (res.error or {}).get("code") == "tool_failed_unrecovered"


@pytest.mark.asyncio
async def test_reg_t07_r09_no_text_layer_contract_unchanged():
    """R-09 AS-IS: a non-correctable read failure (text_not_available) followed by an honest answer and an
    unrelated successful search still ends failed."""
    office = _MockOffice()
    res = await _run(office, _calls(("probe.outline", {}), ("workspace.rag.search", {"query": "420M"}))
                     + [GatewayMessage(role="assistant", content="The scan has no text layer.")],
                     ["probe.outline", "workspace.rag.search"], no_text_layer=True)
    assert res.traces[0].error_code == "text_not_available"
    assert res.status == "failed"
    assert (res.error or {}).get("code") == "tool_failed_unrecovered"
