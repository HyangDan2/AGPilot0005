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
    def __init__(self, read):
        self.is_read_only = read


class _Registry:
    def __init__(self, reads):
        self.reads = reads

    def get(self, name):
        return _Spec(name in self.reads)


def _t(name, code=None, **args):
    return ToolExecutionTrace(step=1, tool_name=name, tool_call_id="c", arguments=args,
                              status="failed" if code else "completed", error_code=code)


def test_delivery_gate_read_recovery_is_narrow():
    from types import SimpleNamespace

    from app.runtime.delivery_gate import _read_recovered

    rt = SimpleNamespace(registry=_Registry({"office.xlsx.analyze", "workspace.read_file"}))
    failed = _t("office.xlsx.analyze", "invalid_request", file_ref="wf_1", sheet="2025")
    assert _read_recovered(failed, [_t("workspace.read_file", workspace_id="w", file_id="wf_1")], rt)
    assert _read_recovered(failed, [_t("office.xlsx.analyze", file_ref="wf_1")], rt)
    assert not _read_recovered(failed, [_t("workspace.read_file", workspace_id="w", file_id="wf_2")], rt)   # other file
    assert not _read_recovered(failed, [_t("workspace.read_file", "invalid_request", file_id="wf_1")], rt)  # not completed
    denied = _t("office.xlsx.analyze", "forbidden", file_ref="wf_1")
    assert not _read_recovered(denied, [_t("workspace.read_file", file_id="wf_1")], rt)                    # not correctable
    write = _t("workspace.patch_file", "invalid_request", file_id="wf_1")
    assert not _read_recovered(write, [_t("workspace.read_file", file_id="wf_1")], rt)                     # a write
    assert not _read_recovered(failed, [_t("workspace.patch_file", file_id="wf_1")], rt)                   # not a read
