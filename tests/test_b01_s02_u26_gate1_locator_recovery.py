"""WO-B01-S02-U2.6 Gate 1 — FC-03 (AGCore mapping of the AGTools DOCX paragraph range) and FC-04
(recoverable trigger contract: a missing section of a readable document)."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.runtime.recovery import STOP_CODE, recovery_block, recovery_suggestion, result_class, screen
from app.runtime.state import ToolExecutionTrace
from app.schemas.gateway import FunctionCall, ToolCall
from app.tools.dynamic_discovery import _document_tool_error, _status_error, _with_evidence_fields


def _docx(section, **source):
    return {"content": "x", "parent_section_id": section, "source": {"type": "docx", **source}}


# ------------------------------------------------------------------ FC-03 DOCX paragraph locator mapping

def test_docx_paragraph_range_is_mapped_without_gap():
    body = {"chunks": [_docx("sec_001", paragraph_start=2, paragraph_end=3, paragraph_partial=False),
                       _docx("sec_002", paragraph_start=5, paragraph_end=7, paragraph_partial=False)]}
    assert _with_evidence_fields(body, "att-d")["locator"] == {
        "unit": "sections", "section_ids": ["sec_001", "sec_002"], "paragraph_start": 2, "paragraph_end": 7}


def test_docx_table_or_textbox_inside_the_range_is_flagged():
    body = {"chunks": [_docx("sec_001", paragraph_start=1, paragraph_end=4, paragraph_partial=True)]}
    assert _with_evidence_fields(body, "att-d")["locator"] == {
        "unit": "sections", "section_ids": ["sec_001"], "paragraph_start": 1, "paragraph_end": 4,
        "gaps": ["non_paragraph_content"]}


def test_docx_text_without_a_range_keeps_the_paragraph_gap():
    body = {"chunks": [_docx("sec_001", paragraph_start=1, paragraph_end=1, paragraph_partial=False),
                       _docx("sec_002")]}   # e.g. a table-only chunk: AGTools gives no range
    loc = _with_evidence_fields(body, "att-d")["locator"]
    assert (loc["paragraph_start"], loc["paragraph_end"], loc["gaps"]) == (1, 1, ["paragraph"])


def test_single_docx_section_read_uses_the_section_source():
    body = {"section_id": "sec_003", "content": "body", "parent_section_id": "sec_003",
            "source": {"type": "docx", "paragraph_start": 9, "paragraph_end": 12, "paragraph_partial": False}}
    loc = _with_evidence_fields(body, "att-d")["locator"]
    assert (loc["paragraph_start"], loc["paragraph_end"]) == (9, 12) and "gaps" not in loc


# ------------------------------------------------------------------ FC-04 sheet-level read locator

def test_xlsx_sheet_index_is_never_reported_as_a_page():
    body = {"section_id": "sec_0001", "title": "2026", "content": "20 non-empty rows",
            "source": {"type": "xlsx", "page": 1, "sheet": "2026"}}
    assert _with_evidence_fields(body, "att-x")["locator"] == {"unit": "sheet", "sheet": "2026", "gaps": ["cell_range"]}


def test_xlsx_chunk_read_still_gives_rows_and_cells():
    body = {"chunks": [{"content": "[2026] rows 2-3\nitem\tq1\tq2\tq3\na\t1\t2\t3\nb\t4\t5\t6",
                        "source": {"type": "xlsx", "page": 1, "sheet": "2026", "row_start": 2, "row_end": 3}}]}
    assert _with_evidence_fields(body, "att-x")["locator"] == {
        "unit": "sheet_rows", "sheet": "2026", "row_start": 2, "row_end": 3, "cell_range": "A2:D3"}


# ------------------------------------------------------------------ FC-04 recoverable trigger contract

class _Status:
    def __init__(self, found):
        self.found = found

    async def document_status(self, doc_id):
        return dict(self.found)


@pytest.fixture
def parsed(monkeypatch):
    from app.adapters import document
    monkeypatch.setattr(document, "AGToolsHttpAdapter", lambda: _Status({"code": "text_not_available", "parse_status": "completed"}))


def _http_404(url="http://t/api/v1/documents/doc/sections/2025"):
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError("404", request=request, response=httpx.Response(404, request=request))


def test_missing_section_of_a_readable_document_is_section_not_found(parsed):
    err = asyncio.run(_document_tool_error("att-x", _http_404(), section_id="2025"))
    assert err.code == "section_not_found" and err.retryable is False
    assert err.context == {"document_id": "att-x", "section_id": "2025", "reason": "part_not_found"}


def test_other_missing_parts_keep_their_contract(parsed):
    err = asyncio.run(_document_tool_error("att-x", _http_404("http://t/api/v1/documents/doc/chunks/chk_9")))
    assert (err.code, err.context.get("reason")) == ("file_not_found", "part_not_found")


def test_missing_document_is_still_not_found(monkeypatch):
    from app.adapters import document
    monkeypatch.setattr(document, "AGToolsHttpAdapter", lambda: _Status({"code": "file_not_found"}))
    err = asyncio.run(_status_error("att-x", missing_part=True, section_id="2025"))
    assert err.code == "file_not_found"     # the document itself is gone: never reported as a wrong section


def test_section_not_found_hint_points_the_model_to_the_outline():
    trace = ToolExecutionTrace(step=1, tool_name="document.read_section", tool_call_id="call_1",
                               arguments={"doc_id": "att-x", "section_id": "2025"}, status="failed",
                               error_code="section_not_found")
    suggestion = recovery_suggestion(trace)
    block = recovery_block("section_not_found", 1, suggestion)
    assert suggestion == {"tool": "document.get_outline", "change": "list the sections, then read an existing section_id"}
    assert block["final"] is False and "document.get_outline" in block["hint"] and block["suggestion"] == suggestion
    assert result_class("section_not_found") == "invalid_argument"


def _call(raw):
    return ToolCall(id="call_x", function=FunctionCall(name="document_read_section", arguments=raw))


def test_section_not_found_repeated_identically_stops_on_the_third_try():
    args = {"doc_id": "att-x", "section_id": "2025"}
    first = ToolExecutionTrace(step=1, tool_name="document.read_section", tool_call_id="c1", arguments=args,
                               status="failed", error_code="section_not_found")
    execute, refused = screen([first], [_call('{"section_id":"2025","doc_id":"att-x"}')])
    assert execute == [] and refused[0]["code"] == "repeated_failure"
    assert (refused[0]["payload"]["recovery"]["attempt"], refused[0]["payload"]["recovery"]["final"]) == (2, True)
    second = ToolExecutionTrace(step=2, tool_name="document.read_section", tool_call_id="c2", arguments=args,
                                status="failed", error_code="repeated_failure")
    execute, refused = screen([first, second], [_call('{"doc_id":"att-x","section_id":" 2025"}')])
    assert execute == [] and refused[0]["code"] == STOP_CODE and refused[0]["terminal"] is True


def test_model_choosing_the_outline_or_another_section_is_dispatched():
    first = ToolExecutionTrace(step=1, tool_name="document.read_section", tool_call_id="c1",
                               arguments={"doc_id": "att-x", "section_id": "2025"}, status="failed",
                               error_code="section_not_found")
    outline = ToolCall(id="c2", function=FunctionCall(name="document_get_outline", arguments=json.dumps({"doc_id": "att-x"})))
    other = _call(json.dumps({"doc_id": "att-x", "section_id": "sec_0001"}))
    execute, refused = screen([first], [outline, other])
    assert len(execute) == 2 and refused == []


# ------------------------------------------------------------------ FC-04 workspace XLSX read locator / gate

def test_workspace_xlsx_locator_comes_from_the_returned_range():
    from app.workspace.reader import _sheet_locator

    assert _sheet_locator([("2026", "A1:D20")]) == {"unit": "sheet_rows", "sheet": "2026", "row_start": 1, "row_end": 20,
                                                    "cell_range": "A1:D20"}
    assert _sheet_locator([("a", "A1:B2"), ("b", "A1:C9")]) == {"unit": "sheet_ranges", "ranges": [
        {"sheet": "a", "cell_range": "A1:B2"}, {"sheet": "b", "cell_range": "A1:C9"}]}
    assert _sheet_locator([]) is None


def test_agtools_4xx_with_a_canonical_code_reaches_the_model_as_that_code():
    from app.tools.dynamic_discovery import _upstream_refusal

    def err(status, body):
        request = httpx.Request("POST", "http://t/api/v1/xlsx/analyze")
        return httpx.HTTPStatusError("x", request=request, response=httpx.Response(status, json=body, request=request))

    refused = _upstream_refusal(err(422, {"detail": {"code": "invalid_request", "message": "sheet '2025'"}}))
    assert (refused.code, refused.retryable, refused.context["upstream_status"]) == ("invalid_request", False, 422)
    assert "2025" in str(refused)
    assert _upstream_refusal(err(422, {"detail": {"code": "made_up", "message": "x"}})) is None    # not canonical
    assert _upstream_refusal(err(403, {"detail": {"code": "forbidden", "message": "x"}})) is None  # auth: existing path
    assert _upstream_refusal(err(500, {"detail": {"code": "invalid_request", "message": "x"}})) is None


class _Spec:
    def __init__(self, name):
        reads = {"office.xlsx.analyze", "workspace.read_file", "workspace.get_file_info", "workspace.list_files"}
        self.is_read_only = name in reads
        self.side_effect = "read" if self.is_read_only else "write"
        if name.startswith("workspace."):
            self.source, self.capability, self.evidence = "builtin", "workspace_" + name.split(".", 1)[1], None
        else:   # the AGTools-declared evidence contract of office.xlsx.analyze (r3_capabilities)
            self.source, self.capability = "agtools", name
            self.evidence = {"kind": "workspace_file", "id_field": "file_ref", "argument_fields": ["file_ref"],
                             "text_fields": ["sheet", "columns", "stats", "summary", "sheets", "tables", "result"]}


class _Registry:
    def get(self, name):
        return _Spec(name)


def _t(name, code=None, call="c0", **args):
    return ToolExecutionTrace(step=1, tool_name=name, tool_call_id=call, arguments=args,
                              status="failed" if code else "completed", error_code=code)


CELLS = json.dumps({"file_id": "wf_1", "text": "sheet 2026 A1:D20\n[[\"product\",\"q1_price\"],[\"P-0001\",\"101\"]]",
                    "locator": {"unit": "sheet_rows", "sheet": "2026", "row_start": 1, "row_end": 20}})
STATS = json.dumps({"ok": True, "data": {"sheet": "2026", "columns": ["product", "q1_price"],
                                         "stats": {"q1_price": {"count": 19, "avg": 110.0}}}})
INFO = json.dumps({"file": {"file_id": "wf_1", "name": "recovery_prices.xlsx", "revision": 1, "size_bytes": 5308}})
EMPTY = json.dumps({"file_id": "wf_1", "text": ""})


def _rt():
    from types import SimpleNamespace
    return SimpleNamespace(registry=_Registry())


FAILED = _t("office.xlsx.analyze", "invalid_request", call="c1", file_ref="wf_1", sheet="2025")


def test_dc02_real_content_read_of_the_same_file_recovers():
    from app.runtime.delivery_gate import _read_recovered

    read = _t("workspace.read_file", call="c2", workspace_id="w", file_id="wf_1")
    assert _read_recovered(FAILED, [read], _rt(), {"c2": CELLS})
    again = _t("office.xlsx.analyze", call="c2", file_ref="wf_1")          # same tool, declared evidence fields
    assert _read_recovered(FAILED, [again], _rt(), {"c2": STATS})


def test_dc02_metadata_only_on_the_same_file_does_not_recover():
    from app.runtime.delivery_gate import _read_recovered

    info = _t("workspace.get_file_info", call="c2", workspace_id="w", file_id="wf_1")
    assert not _read_recovered(FAILED, [info], _rt(), {"c2": INFO})
    empty = _t("workspace.read_file", call="c2", workspace_id="w", file_id="wf_1")
    assert not _read_recovered(FAILED, [empty], _rt(), {"c2": EMPTY})       # no content returned
    assert not _read_recovered(FAILED, [empty], _rt(), {})                  # no tool result at all


def test_dc02_content_of_another_file_does_not_recover():
    from app.runtime.delivery_gate import _read_recovered

    other = _t("workspace.read_file", call="c2", workspace_id="w", file_id="wf_2")
    assert not _read_recovered(FAILED, [other], _rt(), {"c2": CELLS.replace("wf_1", "wf_2")})


def test_dc02_failed_write_is_never_recovered_by_a_read():
    from app.runtime.delivery_gate import _read_recovered

    write = _t("workspace.patch_file", "invalid_request", call="c1", file_id="wf_1")
    read = _t("workspace.read_file", call="c2", workspace_id="w", file_id="wf_1")
    assert not _read_recovered(write, [read], _rt(), {"c2": CELLS})
    assert not _read_recovered(FAILED, [_t("workspace.patch_file", call="c2", file_id="wf_1")], _rt(), {"c2": CELLS})
    denied = _t("office.xlsx.analyze", "forbidden", call="c1", file_ref="wf_1")
    assert not _read_recovered(denied, [read], _rt(), {"c2": CELLS})       # not a correctable code
    failed_again = _t("workspace.read_file", "invalid_request", call="c2", file_id="wf_1")
    assert not _read_recovered(FAILED, [failed_again], _rt(), {"c2": CELLS})


def _gate(traces, results):
    from types import SimpleNamespace

    from app.runtime.delivery_gate import verify_actual_delivery
    from app.schemas.gateway import GatewayMessage

    msgs = [GatewayMessage(role="tool", name=tr.tool_name, tool_call_id=tr.tool_call_id,
                           content=results.get(tr.tool_call_id, json.dumps({"error": True, "code": tr.error_code})))
            for tr in traces]
    state = SimpleNamespace(traces=traces, messages=msgs, status="completed", final_answer="2026 시트 요약", run_id="r",
                            required_artifacts=[], inferred_required_artifacts=[], shared_context={},
                            workspace_id="w", execution_scope=None, backing_store=None)
    return verify_actual_delivery(state, shared_runtime=SimpleNamespace(registry=_Registry(), pending_approval=None,
                                                                         written_artifacts=[], office=None))


def test_dc02_delivery_gate_verdicts():
    read = _t("workspace.read_file", call="c2", workspace_id="w", file_id="wf_1")
    assert _gate([FAILED, read], {"c2": CELLS}).outcome == "delivered"
    info = _t("workspace.get_file_info", call="c2", workspace_id="w", file_id="wf_1")
    assert _gate([FAILED, info], {"c2": INFO}).outcome == "tool_failed_unrecovered"
    empty_same_tool = _t("office.xlsx.analyze", call="c2", file_ref="wf_1")
    assert _gate([FAILED, empty_same_tool], {"c2": json.dumps({"ok": True, "data": {}})}).outcome == "tool_failed_unrecovered"
