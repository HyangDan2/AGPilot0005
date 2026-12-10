"""WO-B01-S02 U2.6 PRE-GATE CORRECTION: FIX-02 (autonomous recovery, loop prevention),
FIX-03 (remaining locator / encoding / scanned-PDF gaps), FIX-05 (pre-dispatch budget)."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.gateway import dispatch_budget
from app.runtime.recovery import (HINT_LIMIT, NONRECOVERABLE_CODES, STOP_CODE, failure_counts, fingerprint,
                                  recovery_block, recovery_suggestion, screen)
from app.runtime.state import ToolExecutionTrace
from app.schemas.gateway import FunctionCall, ModelReply, ModelUsage, ToolCall


def call(name, call_id="c1", raw=None, **args):
    return ToolCall(id=call_id, function=FunctionCall(name=name, arguments=raw if raw is not None else json.dumps(args)))


def trace(name, code=None, **args):
    return ToolExecutionTrace(step=1, tool_name=name, tool_call_id="t", arguments=args,
                              status="failed" if code else "completed", error_code=code)


READ = dict(workspace_id="w", file_id="f", mode="indexed_chunks")


# ------------------------------------------------------------------ FIX-02 normal LLM-led recovery

def test_llm_choosing_another_tool_after_a_failure_is_dispatched():
    traces = [trace("workspace_read_file", "index_not_ready", **READ)]
    execute, refused = screen(traces, [call("document_search", query="q", doc_id="att-1")])
    assert len(execute) == 1 and refused == []


def test_llm_adjusting_the_read_range_is_dispatched():
    traces = [trace("workspace_read_file", "cursor_invalid", workspace_id="w", file_id="f", cursor="old")]
    execute, refused = screen(traces, [call("workspace_read_file", workspace_id="w", file_id="f", offset_chars=0)])
    assert len(execute) == 1 and refused == []


# ------------------------------------------------------------------ FIX-02 loop prevention

def test_identical_failures_get_two_hints_then_stop():
    first = trace("workspace_read_file", "index_not_ready", **READ)
    # failure 1: the tool's own error is annotated with hint attempt 1 (graph uses recovery_block)
    hint1 = recovery_block("index_not_ready", 1)
    assert (hint1["attempt"], hint1["final"], hint1["hint_limit"]) == (1, False, HINT_LIMIT)
    # failure 2: identical call is refused with the last hint
    execute, refused = screen([first], [call("workspace_read_file", **READ)])
    assert execute == [] and refused[0]["code"] == "repeated_failure"
    assert (refused[0]["payload"]["recovery"]["attempt"], refused[0]["payload"]["recovery"]["final"]) == (2, True)
    second = trace("workspace_read_file", "repeated_failure", **READ)
    # failure 3: no dispatch, no hint, the run stops
    execute, refused = screen([first, second], [call("workspace_read_file", **READ)])
    assert execute == [] and refused[0]["code"] == STOP_CODE and refused[0]["terminal"] is True
    assert "recovery" not in refused[0]["payload"] and refused[0]["payload"]["previous_code"] == "index_not_ready"


def test_json_key_order_whitespace_and_nulls_are_the_same_request():
    a = fingerprint("workspace_read_file", {"workspace_id": "w", "file_id": "f", "mode": "auto"})
    b = fingerprint("workspace_read_file", '{"mode": "auto", "file_id": " f", "workspace_id": "w", "cursor": null}')
    assert a == b
    traces = [trace("workspace_read_file", "index_not_ready", **READ),
              trace("workspace_read_file", "repeated_failure", **READ)]
    raw = '{"mode":"indexed_chunks","file_id":"f","workspace_id":"w"}'
    execute, refused = screen(traces, [call("workspace_read_file", raw=raw)])
    assert execute == [] and refused[0]["code"] == STOP_CODE


@pytest.mark.parametrize("spelling", ["workspace.read_file", "builtin.workspace_read_file", "workspace_read_file"])
def test_namespace_spelling_does_not_make_a_new_request(spelling):
    traces = [trace("workspace_read_file", "index_not_ready", **READ),
              trace("workspace.read_file", "repeated_failure", **READ)]
    execute, refused = screen(traces, [call(spelling, **READ)])
    assert execute == [] and refused[0]["code"] == STOP_CODE


def test_a_success_resets_the_consecutive_failure_count():
    traces = [trace("workspace_read_file", "index_not_ready", **READ), trace("workspace_read_file", None, **READ)]
    assert failure_counts(traces) == {}
    execute, _ = screen(traces, [call("workspace_read_file", **READ)])
    assert len(execute) == 1


def test_transport_retry_counts_as_an_attempt():
    traces = [trace("document_read_chunk", "rate_limited", doc_id="d", chunk_id="c")]
    execute, refused = screen(traces, [call("document_read_chunk", doc_id="d", chunk_id="c")])
    assert len(execute) == 1 and refused == []        # one transport retry of the same request
    traces.append(trace("document_read_chunk", "rate_limited", doc_id="d", chunk_id="c"))
    execute, refused = screen(traces, [call("document_read_chunk", doc_id="d", chunk_id="c")])
    assert execute == [] and refused[0]["code"] == STOP_CODE


@pytest.mark.parametrize("code", ["attachment_deleted", "file_not_found", "revision_conflict", "scope_mismatch",
                                  "forbidden", "path_outside_allowed_root", "content_conflict"])
def test_nonrecoverable_failure_is_final_at_once(code):
    assert code in NONRECOVERABLE_CODES
    block = recovery_block(code, 1, {"tool": "x", "change": "y"})
    assert block["final"] is True and "suggestion" not in block and "not recoverable" in block["hint"]
    traces = [trace("document_read_chunk", code, doc_id="att-1", chunk_id="c")]
    execute, refused = screen(traces, [call("document_read_chunk", doc_id="att-1", chunk_id="c")])
    # a denial keeps the existing target-wide fail-closed refusal; every other non-recoverable code stops the run
    assert execute == [] and refused[0]["code"] == ("access_denied_stop" if code == "forbidden" else STOP_CODE)


def test_denied_target_is_not_reachable_through_another_tool():
    traces = [trace("workspace_read_file", "forbidden", workspace_id="w", file_id="f")]
    execute, refused = screen(traces, [call("workspace_retrieve", workspace_id="w", file_id="f", query="q")])
    assert execute == [] and refused[0]["code"] == "access_denied_stop"


# ------------------------------------------------------------------ FIX-02 no system-generated call

@pytest.mark.parametrize("code, args", [
    ("index_not_ready", {"workspace_id": "w", "file_id": "f"}),
    ("stale_reference", {"workspace_id": "w", "file_id": "f", "cursor": "c"}),
    ("cursor_invalid", {"workspace_id": "w", "file_id": "f", "cursor": "c"}),
    ("tool_timeout", {"workspace_id": "w", "file_id": "f"}),
])
def test_system_builds_no_recovery_call(code, args, monkeypatch):
    from app.runtime import langgraph_r1, recovery

    monkeypatch.setenv("AGCORE_RESULT_AWARE_RECOVERY_ENABLED", "true")
    assert not hasattr(recovery, "recovery_read")
    state = SimpleNamespace(recovery_planned=False, tool_call_count=0, step_count=1,
                            traces=[trace("workspace_read_file", code, **args)])
    assert langgraph_r1._planned_reads(state, SimpleNamespace(max_tool_calls=10)) == ([], [])
    # the suggestion is data for the model, never a ToolCall
    suggestion = recovery_suggestion(state.traces[-1])
    assert suggestion is None or set(suggestion) == {"tool", "change"}


def test_no_runtime_module_constructs_a_tool_call_outside_the_model_codec():
    root = Path(__file__).resolve().parents[1] / "app" / "runtime"
    offenders = [p.name for p in root.rglob("*.py") if "ToolCall(id=" in p.read_text(encoding="utf-8")]
    assert offenders == []


# ------------------------------------------------------------------ FIX-03

def _agtools_text_engine():
    path = Path(__file__).resolve().parents[2] / "AGPilot0006" / "app" / "knowledge" / "engines" / "text_engine.py"
    if not path.exists():
        pytest.skip("AGTools checkout not present")
    source = path.read_text(encoding="utf-8")
    start = source.index("_BINARY_SIGNATURES")
    end = source.index("def _decode(")
    namespace: dict = {}
    exec(compile(source[start:end], str(path), "exec"), namespace)  # the decode order only, no AGTools imports
    return namespace


@pytest.mark.parametrize("data", [
    "한글 텍스트\n".encode("utf-8"), "한글 텍스트\n".encode("cp949"), b"\xef\xbb\xbfbom text",
    "utf16 한글".encode("utf-16-le").join([b"\xff\xfe", b""]), b"%PDF-1.4 binary", b"a\x00b", b"\x01\x02\x03abc",
    b"\xff\xfe\x00\xd8", b"",
])
def test_workspace_decoding_matches_the_attachment_contract(data):
    from app.workspace.textutil import decode_text

    ns = _agtools_text_engine()
    try:
        expected = ns["decode_attachment_text"](data)
    except ns["TextRejected"] as exc:
        expected = (None, exc.reason)
    assert decode_text(data) == expected


def test_xlsx_locator_gives_the_cell_range_of_the_returned_cells():
    from app.tools.dynamic_discovery import _with_evidence_fields

    body = {"content": "[Q1] rows 2-3\nname\tqty\tprice\na\t1\t2\nb\t3", "parent_section_id": "sec_0001",
            "source": {"type": "xlsx", "sheet": "Q1", "row_start": 2, "row_end": 3}}
    assert _with_evidence_fields(body, "att-x")["locator"] == {
        "unit": "sheet_rows", "sheet": "Q1", "row_start": 2, "row_end": 3, "cell_range": "A2:C3"}


def test_csv_attachment_locator_gives_logical_rows_and_columns():
    from app.tools.dynamic_discovery import _with_evidence_fields

    body = {"chunks": [{"content": 'id,note,x\n1,"a\nb",2', "source": {"type": "csv", "row_start": 2, "row_end": 2}}]}
    assert _with_evidence_fields(body, "att-c")["locator"] == {
        "unit": "rows", "row_start": 2, "row_end": 2, "col_start": 1, "col_end": 3}


def test_docx_locator_names_the_sections_read_and_records_the_paragraph_gap():
    from app.tools.dynamic_discovery import _with_evidence_fields

    body = {"chunks": [{"content": "a", "parent_section_id": "sec_002", "source": {"type": "docx"}},
                       {"content": "b", "parent_section_id": "sec_003", "source": {"type": "docx"}}]}
    assert _with_evidence_fields(body, "att-d")["locator"] == {
        "unit": "sections", "section_ids": ["sec_002", "sec_003"], "gaps": ["paragraph"]}


class _Client:
    def __init__(self, sections):
        self.sections, self.calls = sections, []

    async def get(self, url, headers=None):
        self.calls.append(url)
        section_id = url.rsplit("/", 1)[-1]
        return SimpleNamespace(status_code=200, json=lambda: self.sections[section_id])


def test_scanned_pdf_chunk_is_text_not_available_not_an_ok_read():
    from app.tools.dynamic_discovery import _mark_pdf_without_text
    from app.workflow.omni_tools import OmniToolError

    client = _Client({"sec_001": {"title": "Page 1", "content": ""}})
    body = {"chunk_id": "chk_0001", "parent_section_id": "sec_001", "content": "Page 1", "source": {"type": "pdf", "page": 1}}
    with pytest.raises(OmniToolError) as caught:
        asyncio.run(_mark_pdf_without_text(client, "http://t/api/v1/documents/doc_1/chunks/chk_0001", {}, body, "att-s"))
    assert (caught.value.code, caught.value.retryable) == ("text_not_available", False)
    assert caught.value.context == {"document_id": "att-s", "reason": "no_text_layer", "pages": [1]}
    assert client.calls == ["http://t/api/v1/documents/doc_1/sections/sec_001"]


def test_pdf_chunk_whose_section_has_text_is_not_flagged():
    from app.tools.dynamic_discovery import _mark_pdf_without_text

    client = _Client({"sec_001": {"title": "Intro", "content": "Intro"}, "sec_002": {"title": "Page 2", "content": ""}})
    body = {"chunks": [{"parent_section_id": "sec_001", "content": "Intro", "source": {"type": "pdf", "page": 1}},
                       {"parent_section_id": "sec_002", "content": "Page 2", "source": {"type": "pdf", "page": 2}}]}
    out = asyncio.run(_mark_pdf_without_text(client, "http://t/api/v1/documents/doc_1/chunks", {}, body, "att-s"))
    assert out["pages_without_text"] == [2] and [c["parent_section_id"] for c in out["chunks"]] == ["sec_001"]


# ------------------------------------------------------------------ FIX-05

def _ledger(tmp_path, **over):
    data = {"rate": {"input_per_mtok": 1.0, "output_per_mtok": 4.0, "currency": "USD"},
            "global": {"max_calls": 3, "max_input_tokens": 10_000, "max_output_tokens": 3_000, "cost_ceiling": 1.0},
            "reserved_output_tokens": 1000, "active_scenario": "SC-02",
            "scenarios": {"SC-02": {"max_calls": 2, "max_input_tokens": 5_000, "max_output_tokens": 2_000}}}
    data.update(over)
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps(data))
    return path


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = _ledger(tmp_path)
    monkeypatch.setenv(dispatch_budget.ENV, str(path))
    return path


def test_estimate_is_ceil_chars_over_2_5():
    assert dispatch_budget.estimate_tokens("가나다라마") == 2 and dispatch_budget.estimate_tokens("abcdef") == 3
    assert dispatch_budget.estimate_tokens("") == 0


def test_reserve_charges_estimate_and_output_cap_and_sets_max_tokens(ledger):
    body = {"messages": [{"role": "user", "content": "안녕 hello"}], "tools": [{"type": "function"}], "max_tokens": 4096}
    r = dispatch_budget.reserve(body)
    assert body["max_tokens"] == 1000 and r["output"] == 1000
    assert r["input"] == -(-len(json.dumps({**body}, ensure_ascii=False, separators=(",", ":"))) // 2.5)
    spent = json.loads(ledger.read_text())["spent"]
    assert spent["scenarios"]["SC-02"] == spent["global"] == {"calls": 1, "input_tokens": r["input"], "output_tokens": 1000}


def test_settle_prefers_provider_usage_then_engine_then_estimate(ledger):
    r = dispatch_budget.reserve({"messages": []})
    dispatch_budget.settle(r, ModelReply(content="ok", usage=ModelUsage(prompt_tokens=7, completion_tokens=3)))
    r2 = dispatch_budget.reserve({"messages": []})
    dispatch_budget.settle(r2, ModelReply(content="abcde", prompt_estimate=11))
    data = json.loads(ledger.read_text())
    one, two = data["dispatches"]
    assert (one["input_source"], one["charged_input_tokens"], one["output_source"], one["charged_output_tokens"]) == \
        ("provider_reported", 7, "provider_reported", 3)
    assert (two["input_source"], two["charged_input_tokens"], two["output_source"], two["charged_output_tokens"]) == \
        ("engine_counted", 11, "estimated_chars_2_5", 2)
    assert data["spent"]["global"] == {"calls": 2, "input_tokens": 18, "output_tokens": 5}


def test_unobservable_reasoning_charges_the_reserved_output(ledger):
    r = dispatch_budget.reserve({"messages": []})
    dispatch_budget.settle(r, ModelReply(content="x", reasoning_length=500))
    rec = json.loads(ledger.read_text())["dispatches"][0]
    assert (rec["output_source"], rec["charged_output_tokens"]) == ("reserved_output_cap", 1000)


def test_failed_dispatch_stays_fully_charged(ledger):
    r = dispatch_budget.reserve({"messages": []})
    dispatch_budget.settle(r, None, failed=True)
    data = json.loads(ledger.read_text())
    assert data["dispatches"][0]["status"] == "failed" and data["spent"]["global"]["output_tokens"] == 1000


def test_scenario_call_cap_refuses_before_dispatch(ledger):
    dispatch_budget.reserve({"messages": []})
    dispatch_budget.reserve({"messages": []})
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:
        dispatch_budget.reserve({"messages": []})
    assert caught.value.reason == "SC-02_calls_cap"
    assert json.loads(ledger.read_text())["spent"]["global"]["calls"] == 2   # the refused call is not charged


def test_global_cap_and_token_cap_and_cost_ceiling(tmp_path, monkeypatch):
    monkeypatch.setenv(dispatch_budget.ENV, str(_ledger(tmp_path, scenarios={"SC-02": {
        "max_calls": 9, "max_input_tokens": 50, "max_output_tokens": 9000}})))
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:
        dispatch_budget.reserve({"messages": [{"role": "user", "content": "x" * 200}]})
    assert caught.value.reason == "SC-02_input_tokens_cap"
    monkeypatch.setenv(dispatch_budget.ENV, str(_ledger(tmp_path, global_={}, **{"global": {
        "max_calls": 9, "max_input_tokens": 99_999, "max_output_tokens": 99_999, "cost_ceiling": 0.001}})))
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:
        dispatch_budget.reserve({"messages": []})
    assert caught.value.reason == "cost_ceiling"


@pytest.mark.parametrize("content", [None, "not json", json.dumps({"active_scenario": "SC-09"})])
def test_missing_or_incomplete_ledger_fails_closed(tmp_path, monkeypatch, content):
    path = tmp_path / "l.json"
    if content is not None:
        path.write_text(content)
    monkeypatch.setenv(dispatch_budget.ENV, str(path))
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded):
        dispatch_budget.reserve({"messages": []})


def test_gateway_client_refuses_over_budget_before_any_request(ledger, monkeypatch):
    import httpx

    from app.gateway.client import AIGatewayClient
    from app.schemas.gateway import GatewayMessage

    sent = []

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}})

    client = AIGatewayClient(base_url="http://gw", socket_path="/nonexistent", route="provider-adapter", token="t",
                             mock_mode=False, require_real=True)
    monkeypatch.setattr(client, "_get_transport", lambda: Transport())
    for _ in range(2):
        reply = asyncio.run(client.complete(messages=[GatewayMessage(role="user", content="hi")]))
        assert reply.content == "hi"
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded):
        asyncio.run(client.complete(messages=[GatewayMessage(role="user", content="hi")]))
    assert len(sent) == 2 and all(body["max_tokens"] == 1000 for body in sent)
    data = json.loads(ledger.read_text())
    assert [d["input_source"] for d in data["dispatches"]] == ["provider_reported", "provider_reported"]


def test_budget_is_off_without_the_ledger_setting(monkeypatch):
    monkeypatch.delenv(dispatch_budget.ENV, raising=False)
    assert dispatch_budget.active() is False
    dispatch_budget.refuse_uncovered("direct")   # no-op when off
    monkeypatch.setenv(dispatch_budget.ENV, "/x")
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded):
        dispatch_budget.refuse_uncovered("direct")


def test_duplicate_of_a_transport_retry_in_one_batch_is_refused_not_a_stop():
    traces = [trace("document_read_chunk", "rate_limited", doc_id="d", chunk_id="c")]
    execute, refused = screen(traces, [call("document_read_chunk", "a", doc_id="d", chunk_id="c"),
                                       call("document_read_chunk", "b", doc_id="d", chunk_id="c")])
    assert [c.id for c in execute] == ["a"] and [r["code"] for r in refused] == ["repeated_failure"]
    assert not any(r.get("terminal") for r in refused)
