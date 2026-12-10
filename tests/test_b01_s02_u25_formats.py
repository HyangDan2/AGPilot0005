"""WO-B01-S02 U2.5 — formats, text attachments (T1), vision, PDF failure mapping (§4, §10, §16.3, §16.7)."""

from __future__ import annotations

import httpx
import pytest

from app.workspace.config import WorkspaceSettings
from app.workspace.ingest import AGToolsIngestor, ExtractionError, parse_failure_reason, upload_refusal


# ------------------------------------------------------------------ §10 ingest mapping

@pytest.mark.parametrize("status, body, expected", [
    (413, {"detail": "too big"}, ("file_too_large", None, False)),
    (415, {"detail": "binary_content: NUL byte in a text file"}, ("unsupported_media_type", "binary_content", False)),
    (415, {"detail": "nope"}, ("unsupported_media_type", "upstream_rejected", False)),
    (422, {"detail": "decode_failed: not UTF-8"}, ("text_not_available", "decode_failed", False)),
    (400, {"detail": "Unsupported or invalid file signature."}, ("invalid_request", "upstream_rejected", False)),
    (429, {}, ("parser_failed", "upstream_busy", True)),
    (503, {}, ("parser_failed", "parser_unavailable", True)),
])
def test_upload_refusal_maps_by_status(status, body, expected):
    error = upload_refusal(httpx.Response(status, json=body))
    assert (error.code, error.reason, error.retryable) == expected


@pytest.mark.parametrize("message, reason", [
    ("ValueError: document closed or encrypted", "encrypted"),
    ("FileDataError: Failed to open file '/srv/x/original/a.pdf' as type pdf.", "damaged"),
    ("RuntimeError: page has no text layer", "no_text_layer"),
    ("KeyError: 'x'", "upstream_failed"),
])
def test_job_failure_reason_comes_from_the_message(message, reason):
    assert parse_failure_reason(message) == reason


def _ingestor(tmp_path, handler):
    settings = WorkspaceSettings.for_testing(tmp_path, agtools_enabled=True)
    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://agtools.local/api/v1")
    return AGToolsIngestor(settings, client=client)


def test_failed_parse_job_is_not_retryable_and_never_carries_the_server_path(tmp_path):
    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json={"document_id": "doc_1"})
        return httpx.Response(200, json={"status": "failed",
                                         "error_message": "FileDataError: Failed to open file '/srv/data/doc_1/original/x.pdf'"})

    with pytest.raises(ExtractionError) as failure:
        _ingestor(tmp_path, handler).extract("x.pdf", "application/pdf", b"%PDF-1.7 junk")
    error = failure.value
    assert (error.code, error.reason, error.retryable) == ("parser_failed", "damaged", False)
    assert "/srv" not in error.detail and error.detail == "FileDataError"


@pytest.mark.parametrize("exc, reason", [(httpx.ConnectError, "parser_unavailable"), (httpx.ReadTimeout, "parser_timeout")])
def test_transport_faults_are_retryable_parser_failed(tmp_path, exc, reason):
    def handler(request):
        raise exc("down", request=request)

    with pytest.raises(ExtractionError) as failure:
        _ingestor(tmp_path, handler).extract("x.pdf", "application/pdf", b"%PDF-1.7")
    assert (failure.value.code, failure.value.reason, failure.value.retryable) == ("parser_failed", reason, True)


def test_upload_refusal_reaches_the_index_job(tmp_path):
    def handler(request):
        return httpx.Response(415, json={"detail": "binary_content: binary content under a text extension"})

    with pytest.raises(ExtractionError) as failure:
        _ingestor(tmp_path, handler).extract("fake.txt", "text/plain", b"%PDF-1.4")
    assert (failure.value.code, failure.value.reason) == ("unsupported_media_type", "binary_content")


# ------------------------------------------------------------------ attachment REST (T1 rejections)

@pytest.mark.parametrize("status, detail, code, http, reason", [
    (415, "binary_content: NUL byte in a text file", "unsupported_media_type", 415, "binary_content"),
    (422, "decode_failed: not UTF-8, UTF-16 (with BOM) or CP949", "text_not_available", 422, "decode_failed"),
    (422, "something else", "invalid_request", 400, "upstream_rejected"),
])
def test_text_attachment_rejections_are_canonical(status, detail, code, http, reason):
    from app.api.conversations import _upstream_error

    exc = _upstream_error(httpx.Response(status, json={"detail": detail}))
    assert (exc.status_code, exc.detail["code"], exc.detail["context"]["reason"]) == (http, code, reason)
    assert exc.detail["retryable"] is False


@pytest.mark.asyncio
async def test_failed_attachment_status_names_the_input_fault(monkeypatch):
    from types import SimpleNamespace

    from app.adapters import document
    from app.config import settings

    body = {"status": "failed", "error_message": "ValueError: document closed or encrypted"}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    real = httpx.AsyncClient
    monkeypatch.setattr(document, "httpx", SimpleNamespace(
        AsyncClient=lambda **kw: real(transport=transport, **kw), Response=httpx.Response,
        TimeoutException=httpx.TimeoutException, HTTPError=httpx.HTTPError))
    monkeypatch.setattr(settings, "AGTOOLS_ENABLED", True)
    status = await document.AGToolsHttpAdapter(token="sandbox-parser-token-u25").document_status("doc_1")
    assert status == {"code": "parser_failed", "parse_status": "failed", "reason": "encrypted"}


# ------------------------------------------------------------------ §4.4 vision, §8.2 locators on document.* results

def test_image_without_vision_description_is_vision_unavailable():
    from app.tools.dynamic_discovery import _refuse_image_without_vision
    from app.workflow.omni_tools import OmniToolError

    section = {"section_id": "sec_0001", "content": "", "figure_ids": ["fig_0001"], "source": {"type": "image", "page": 1}}
    with pytest.raises(OmniToolError) as caught:
        _refuse_image_without_vision(section, "att-doc_img")
    assert (caught.value.code, caught.value.retryable) == ("vision_unavailable", False)
    assert caught.value.context == {"document_id": "att-doc_img", "reason": "no_vision_description"}
    # an image that was described, and a non-image empty section, pass through unchanged
    _refuse_image_without_vision({**section, "content": "a red square"}, "att-doc_img")
    _refuse_image_without_vision({"content": "", "source": {"type": "pdf", "page": 1}}, "att-doc_pdf")
    _refuse_image_without_vision({"sections": [{"source": {"type": "image"}}]}, "att-doc_img")   # outline = metadata


@pytest.mark.parametrize("body, locator", [
    ({"content": "x", "source": {"type": "text", "line_start": 4, "line_end": 9}},
     {"unit": "lines", "line_start": 4, "line_end": 9}),
    ({"chunks": [{"source": {"type": "csv", "row_start": 2, "row_end": 41}}, {"source": {"type": "csv", "row_start": 42, "row_end": 50}}]},
     {"unit": "rows", "row_start": 2, "row_end": 50, "gaps": ["column_range"]}),
    ({"content": "x", "source": {"type": "xlsx", "sheet": "Q1", "row_start": 2, "row_end": 40}},
     {"unit": "sheet_rows", "sheet": "Q1", "row_start": 2, "row_end": 40, "gaps": ["cell_range"]}),
    ({"content": "x", "source": {"type": "pptx", "slide": 3}}, {"unit": "slides", "slide_start": 3, "slide_end": 3}),
    ({"content": "x", "source": {"type": "pdf", "page": 2}}, {"unit": "pages", "page_start": 2, "page_end": 2}),
    ({"content": "x", "source": {"type": "docx"}}, None),                                     # DOCX: GAP, not guessed
])
def test_attachment_locator_is_taken_only_from_the_returned_source(body, locator):
    from app.tools.dynamic_discovery import _with_evidence_fields

    assert _with_evidence_fields(body, "att-doc_1").get("locator") == locator


# ------------------------------------------------------------------ defects found by the U2.5 E2E

def test_structured_workspace_error_keeps_canonical_code_and_reason_separate():
    from app.workflow.omni_tools import extract_tool_failure

    value = {"status": "error", "tool": "workspace_read_file",
             "error": {"code": "parser_failed", "message": "cannot be parsed", "retryable": False,
                       "context": {"reason": "encrypted", "reader_status": "failed"}}}
    assert extract_tool_failure(value) == ("parser_failed", "cannot be parsed")


@pytest.mark.asyncio
async def test_workspace_tool_error_reaches_the_model_with_retryable_and_context():
    import json

    from app.schemas.gateway import FunctionCall, ToolCall
    from app.tools.dispatcher import dispatcher
    from app.workflow.omni_tools import OmniToolError, extract_tool_failure

    value = {"status": "error", "tool": "workspace_read_file",
             "error": {"code": "index_not_ready", "message": "not ready", "retryable": True,
                       "context": {"reason": "pending", "document_id": "wf_1", "reader_status": "failed"}}}

    class Shared:
        def handles(self, name):
            return True

        async def execute(self, name, args, timeout=None):
            # what OmniToolRuntime raises for a structured failure (omni_tools.py)
            code, message = extract_tool_failure(value)
            raise OmniToolError(code, message, context={**value["error"]["context"], "raw_result": value},
                                retryable=bool(value["error"]["retryable"]))

    call = ToolCall(id="c", function=FunctionCall(name="workspace.read_file", arguments='{"file_id": "wf_1"}'))
    payload = json.loads((await dispatcher.execute_tool_call(call, shared=Shared())).content)
    assert (payload["code"], payload["retryable"]) == ("index_not_ready", True)
    assert payload["context"] == {"reason": "pending", "document_id": "wf_1", "reader_status": "failed"}


@pytest.mark.asyncio
async def test_a_200_failed_outline_is_the_documents_failure_not_an_ok_read(monkeypatch):
    from app.tools import dynamic_discovery
    from app.workflow.omni_tools import OmniToolError

    class Adapter:
        async def document_status(self, document_id):
            return {"code": "parser_failed", "parse_status": "failed", "reason": "encrypted"}

    monkeypatch.setattr("app.adapters.document.AGToolsHttpAdapter", lambda *a, **k: Adapter())
    error = await dynamic_discovery._status_error("doc_1")
    assert isinstance(error, OmniToolError)
    assert (error.code, error.retryable, error.context) == (
        "parser_failed", False, {"document_id": "doc_1", "parse_status": "failed", "reason": "encrypted"})
    assert "failed" in dynamic_discovery._UNREADABLE_STATES and "completed" not in dynamic_discovery._UNREADABLE_STATES


@pytest.mark.parametrize("parser_code, reason, retryable", [
    ("encrypted_document", "encrypted", False), ("corrupt_content", "damaged", False), ("ConnectError", "parser_unavailable", True),
])
def test_direct_parse_failure_names_the_reason(parser_code, reason, retryable):
    from types import SimpleNamespace

    from app.workspace.reader import DocumentReader, ReaderError

    class Boom(Exception):
        body = SimpleNamespace(code=SimpleNamespace(value=parser_code))

    def parse_inline(**kwargs):
        raise Boom("x")

    reader = DocumentReader(store=None, parse_inline=parse_inline)
    identity = SimpleNamespace(name="a.pdf", mime_type="application/pdf", file_id="wf_1")
    with pytest.raises(ReaderError) as caught:
        reader._direct(identity, SimpleNamespace(bytes=b"%PDF"), None, {}, 1000, lambda s: s)
    assert caught.value.code.value == "parser_failed" and caught.value.context["reason"] == reason
    assert bool(caught.value.context.get("retryable", False)) is retryable
