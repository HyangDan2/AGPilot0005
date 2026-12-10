"""WO-B01-S02 U2.4 — unified error & evidence contract, F01, HF02-B2 (Contract Lock §7–§9, §16.4, §16.7).

No model or provider is called: run-level checks use a scripted Gateway client.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.runtime.runner import DocumentReferenceError, canonical_reference_error
from tests.test_b01_s02_u22_revision_pins import Scope, _invoke, _ScriptedGateway, env  # noqa: F401 - fixture


# ------------------------------------------------------------------ §7.3 /agent/runs rows

@pytest.mark.parametrize("legacy, code, status, reason", [
    ("Invalid document references", "invalid_request", 400, "invalid_reference"),
    ("Too many public document references", "invalid_request", 400, "too_many_references"),
    ("workspace_reference_requires_binding", "invalid_request", 400, "workspace_binding_required"),
    ("workspace_file_not_found", "file_not_found", 404, None),
    ("workspace_disabled", "capability_denied", 403, "workspace_disabled"),
    ("workspace_disabled_for_service", "capability_denied", 403, "workspace_disabled_for_service"),
    ("invalid_workspace_id", "invalid_request", 400, "invalid_workspace_id"),
    ("workspace_not_found", "workspace_not_found", 404, None),            # a WorkspaceFailure code passes through
    ("workspace_closed", "workspace_closed", 409, None),
    ("revision_conflict", "revision_conflict", 409, None),
    ("attachment_detached", "stale_reference", 409, "attachment_detached"),
    ("attachment_upload_uploading", "index_not_ready", 409, "attachment_upload_uploading"),
])
def test_run_reference_errors_map_to_the_canonical_contract(legacy, code, status, reason):
    error = canonical_reference_error(DocumentReferenceError(legacy))
    assert (error.code.value, error.http_status) == (code, status)
    assert error.context.get("reason") == reason
    assert "/" not in json.dumps(error.model_dump(mode="json"))  # no paths, tenants or traces


@pytest.mark.asyncio
@pytest.mark.parametrize("upstream, expected", [
    ((404, None), ("file_not_found", False, None)),
    ((200, "queued"), ("index_not_ready", True, None)),
    ((200, "processing"), ("index_not_ready", True, None)),
    ((200, "failed"), ("parser_failed", False, "upstream_failed")),   # U2.5: reason from error_message
    ((200, "deleted"), ("file_not_found", False, None)),
    ((429, None), ("parser_failed", True, "upstream_busy")),
    ((503, None), ("parser_failed", True, "parser_unavailable")),
])
async def test_unavailable_document_is_decided_by_its_actual_status(monkeypatch, upstream, expected):
    from app.adapters import document
    from app.config import settings

    code, parse_status = upstream
    transport = httpx.MockTransport(lambda request: httpx.Response(code, json={"status": parse_status} if parse_status else {}))
    real = httpx.AsyncClient
    monkeypatch.setattr(document, "httpx", SimpleNamespace(
        AsyncClient=lambda **kw: real(transport=transport, **kw), Response=httpx.Response,
        TimeoutException=httpx.TimeoutException, HTTPError=httpx.HTTPError))
    monkeypatch.setattr(settings, "AGTOOLS_ENABLED", True)
    monkeypatch.setattr(settings, "AGTOOLS_TOKEN", "sandbox-parser-token-u24")
    status = await document.AGToolsHttpAdapter(token="sandbox-parser-token-u24").document_status("doc_legacy")
    error = canonical_reference_error(DocumentReferenceError("Document 'doc_legacy' is unavailable or not yet parsed",
                                                             document_id="doc_legacy", **status))
    assert (error.code.value, error.retryable, error.context.get("reason")) == expected
    assert error.http_status == {"file_not_found": 404, "index_not_ready": 409, "parser_failed": 502}[expected[0]]


@pytest.mark.asyncio
async def test_agent_runs_http_returns_the_workspace_error_shape(monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from app.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1,::1,testclient")
    gw = _ScriptedGateway([])
    monkeypatch.setattr("app.gateway.client.gateway_client", gw)
    monkeypatch.setattr("app.runtime.graph.gateway_for_service", lambda service_id, default=None: gw)
    headers = {"X-HD2Lab-User": "u", "X-HD2Lab-Tenant": "t", "X-HD2Lab-Service": "agcore-test", "X-HD2Lab-Role": "user"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers,
                                     json={"message": "x", "stream": False, "context_refs": ["wf_a"]})
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_request" and detail["context"]["reason"] == "workspace_binding_required"
    assert set(detail) == {"code", "message", "retryable", "context"} and gw.calls == 0


# ------------------------------------------------------------------ attachment REST rows and middleware

@pytest.mark.parametrize("status, code, http", [
    (415, "unsupported_media_type", 415), (400, "invalid_request", 400), (422, "invalid_request", 400),
    (413, "file_too_large", 413), (404, "file_not_found", 404), (503, "parser_failed", 502),
])
def test_attachment_upstream_statuses_follow_the_mapping(status, code, http):
    from app.api.conversations import _upstream_error

    exc = _upstream_error(httpx.Response(status, json={}))
    assert (exc.status_code, exc.detail["code"]) == (http, code)


def test_attachment_429_keeps_retryable_and_retry_after():
    from app.api.conversations import _upstream_error

    exc = _upstream_error(httpx.Response(429, headers={"Retry-After": "9"}, json={}))
    assert exc.status_code == 502 and exc.detail["retryable"] is True
    assert exc.detail["context"] == {"reason": "upstream_busy", "retry_after": 9}


@pytest.mark.asyncio
async def test_oversized_request_body_is_canonical_file_too_large(monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from app.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "MAX_REQUEST_BODY_BYTES", 64)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", content=b"x" * 200, headers={"Content-Type": "application/json"})
    assert response.status_code == 413
    assert response.json()["detail"] == {"code": "file_too_large", "message": "Request payload too large.",
                                         "retryable": False, "context": {"max_bytes": 64}}


# ------------------------------------------------------------------ §7.2 tool failure shape

@pytest.mark.asyncio
async def test_tool_failure_carries_code_retryable_and_context():
    from app.tools.dispatcher import dispatcher
    from app.schemas.gateway import FunctionCall, ToolCall
    from app.workflow.omni_tools import OmniToolError

    class Shared:
        def handles(self, name):
            return True

        async def execute(self, name, args, timeout=None):
            raise OmniToolError("index_not_ready", "document is not readable",
                                context={"document_id": "att-x", "parse_status": "queued", "raw_result": {"x": 1}},
                                retryable=True)

    call = ToolCall(id="c1", function=FunctionCall(name="document.get_outline", arguments='{"doc_id": "att-x"}'))
    result = await dispatcher.execute_tool_call(call, allowed_document_ids=["att-x"], shared=Shared())
    payload = json.loads(result.content)
    assert result.is_error and payload["code"] == "index_not_ready" and payload["retryable"] is True
    assert payload["context"] == {"document_id": "att-x", "parse_status": "queued"}


def test_document_outside_the_run_is_file_not_found_with_the_legacy_reason():
    from app.tools.dispatcher import dispatcher
    from app.schemas.gateway import FunctionCall, ToolCall

    call = ToolCall(id="c1", function=FunctionCall(name="document.get_outline", arguments='{"doc_id": "att-other"}'))
    result = asyncio.run(dispatcher.execute_tool_call(call, allowed_document_ids=["att-mine"]))
    payload = json.loads(result.content)
    assert (payload["code"], payload["context"]["reason"]) == ("file_not_found", "document_not_referenced")


@pytest.mark.asyncio
@pytest.mark.parametrize("status, headers, expected", [
    (429, {"Retry-After": "4"}, ("parser_failed", True, {"reason": "upstream_busy", "retry_after": 4})),
    (502, {}, ("parser_failed", True, {"reason": "parser_unavailable", "upstream_status": 502})),
    (413, {}, ("file_too_large", False, {})),
    (415, {}, ("unsupported_media_type", False, {})),
])
async def test_document_tool_http_failures_map_per_16_7(status, headers, expected):
    from app.tools.dynamic_discovery import _document_tool_error

    request = httpx.Request("GET", "http://agtools/api/v1/documents/doc_1/outline")
    exc = httpx.HTTPStatusError("x", request=request, response=httpx.Response(status, headers=headers, request=request))
    error = await _document_tool_error("doc_1", exc)
    code, retryable, context = expected
    assert (error.code, error.retryable) == (code, retryable)
    assert error.context == {"document_id": "doc_1", **context}


@pytest.mark.asyncio
async def test_document_tool_timeout_is_retryable_parser_timeout():
    from app.tools.dynamic_discovery import _document_tool_error

    error = await _document_tool_error("doc_1", httpx.ReadTimeout("slow"))
    assert (error.code, error.retryable, error.context["reason"]) == ("parser_failed", True, "parser_timeout")


def test_document_tool_success_gets_common_fields_and_only_a_returned_page():
    from app.tools.dynamic_discovery import _with_evidence_fields

    out = _with_evidence_fields({"document_id": "doc_1", "chunks": [{"source": {"page": 3}}, {"source": {"page": 5}}],
                                 "has_more": True}, "att-doc_1")
    assert out["document_id"] == "att-doc_1" and out["revision"] == 1
    assert (out["reader_status"], out["truncated"], out["error_code"]) == ("partial", True, None)
    assert out["locator"] == {"unit": "pages", "page_start": 3, "page_end": 5}
    assert "locator" not in _with_evidence_fields({"sections": []}, "att-doc_1")


# ------------------------------------------------------------------ §8 evidence fields and locators

def _write(env, path, text):
    from app.workspace.contracts import WorkspaceWriteRequest

    return env["manager"].write_file(env["ws"], Scope(), WorkspaceWriteRequest(path=path, content=text))


def test_text_read_has_common_fields_and_a_line_locator(env):
    saved = _write(env, "notes.md", "line one\nline two\nline three\n")
    result = _invoke(env, "workspace_read_file", {"file_id": saved.file.file_id})["result"]
    assert (result["document_id"], result["revision"], result["reader_status"], result["error_code"]) == (
        saved.file.file_id, 1, "ok", None)
    assert result["truncated"] is False
    assert result["locator"] == {"unit": "lines", "line_start": 1, "line_end": 3}


def test_csv_rows_respect_quoted_newlines_and_give_the_column_range(env):
    saved = _write(env, "data.csv", 'id,note\n1,"first\nstill first"\n2,second\n')
    result = _invoke(env, "workspace_read_file", {"file_id": saved.file.file_id})["result"]
    locator = result["locator"]
    # header + one record spanning two physical lines + one record = 3 rows over 4 lines
    assert locator["unit"] == "rows" and (locator["row_start"], locator["row_end"]) == (1, 3)
    assert (locator["line_start"], locator["line_end"]) == (1, 4)        # physical lines are not rows
    # U2.6 PRE-GATE FIX-03: the column range of the returned records (was a GAP)
    assert (locator["col_start"], locator["col_end"]) == (1, 2) and "gaps" not in locator


def test_json_read_gives_a_line_range_and_records_the_json_path_gap(env):
    saved = _write(env, "cfg.json", '{\n  "a": 1\n}')
    locator = _invoke(env, "workspace_read_file", {"file_id": saved.file.file_id})["result"]["locator"]
    assert (locator["unit"], locator["line_start"], locator["line_end"], locator["gaps"]) == ("lines", 1, 3, ["json_path"])


def test_partial_read_reports_partial_and_the_window_lines(env):
    saved = _write(env, "long.txt", "\n".join(f"row {i}" for i in range(400)))
    result = _invoke(env, "workspace_read_file", {"file_id": saved.file.file_id, "max_tokens": 40})["result"]
    assert result["reader_status"] == "partial" and result["truncated"] is True
    assert result["locator"]["line_start"] == 1 and 1 < result["locator"]["line_end"] < 400


def test_failed_read_has_failure_fields_and_no_locator(env):
    from app.workspace.pins import Pin, current_run_reference_pins

    token = current_run_reference_pins.set({env["file"]: Pin(1, "sha256:" + "0" * 64)})
    try:
        out = _invoke(env, "workspace_read_file", {"file_id": env["file"]})
    finally:
        current_run_reference_pins.reset(token)
    error = out["error"]
    assert error["code"] == "content_conflict" and error["retryable"] is False
    context = error["context"]
    assert (context["document_id"], context["reader_status"], context["error_code"]) == (env["file"], "failed", "content_conflict")
    assert "revision" in context and "locator" not in context


def test_metadata_calls_are_not_content_reads():
    from app.knowledge.references import EvidenceTracker, workspace_reference

    tracker = EvidenceTracker([workspace_reference(file_id="wf_1", name="a.md")], enrichment_limit=0)
    for tool in ("workspace_list_files", "workspace_get_file_info", "workspace_find_files"):
        tracker.record_tool_result(tool, {"file_id": "wf_1"}, json.dumps({"file_id": "wf_1", "name": "a.md"}))
    coverage = tracker.coverage()
    assert coverage.incomplete and coverage.entries[0].reads == 0


# ------------------------------------------------------------------ §9 F01

def test_a_file_name_in_the_message_is_a_hint_not_a_request():
    from app.knowledge.references import resolve_references, workspace_reference
    from app.runtime.runner import _mention_hint_message

    available = [workspace_reference(file_id=f, name=n).model_copy(update={"matched_by": []})   # as the runner's inventory
                 for f, n in (("wf_1", "budget.xlsx"), ("wf_2", "other.md"))]
    resolution = resolve_references(message="budget.xlsx 요약해줘", available=available)
    assert not resolution.has_requested and resolution.route == "chat"
    hinted = {ref.document_id: ref.matched_by for ref in resolution.available_refs}
    assert hinted["wf_1"] and not hinted["wf_2"]
    assert "budget.xlsx" in _mention_hint_message(resolution) and "자동으로 읽지 않습니다" in _mention_hint_message(resolution)


async def _workspace_run(monkeypatch, tmp_path, replies, *, select=True):
    from app.config import settings
    from app.core.auth import ExecutionScope
    from app.main import app
    from app.runtime.runner import runner
    from app.workspace.runtime import get_runtime

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGCORE_R3_LEDGER_BACKEND", "memory")
    monkeypatch.setenv("AGCORE_LIBRARY_ENABLED", "false")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1,::1,testclient")
    monkeypatch.setattr(settings, "AGTOOLS_ENABLED", False)
    monkeypatch.setattr(settings, "WORKSPACE_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_ALLOWED_SERVICES", "agcore-test")
    monkeypatch.setattr(settings, "EVIDENCE_ENRICHMENT_LIMIT", 2)
    scope = ExecutionScope(authenticated=True, auth_source="trusted_proxy", tenant_id="tenant-u24",
                           owner_id="alice", service_id="agcore-test", role="user")
    manager = get_runtime().manager
    ws = manager.create_workspace(scope, "u24-run")
    created = manager.create_file(ws.workspace_id, scope, "plan.md", b"U24 plan body.")
    seen = []

    class Gw(_ScriptedGateway):
        async def execute(self, **kwargs):
            seen.append([(m.role, m.content) for m in kwargs.get("messages") or []])
            return await super().execute(**kwargs)

    gw = Gw(list(replies))
    monkeypatch.setattr("app.gateway.client.gateway_client", gw)
    monkeypatch.setattr("app.runtime.graph.gateway_client", gw)
    monkeypatch.setattr("app.runtime.graph.gateway_for_service", lambda service_id, default=None: gw)
    headers = {"X-HD2Lab-User": "alice", "X-HD2Lab-Tenant": "tenant-u24", "X-HD2Lab-Service": "agcore-test",
               "X-HD2Lab-Role": "user"}
    body = {"message": "plan.md 요약", "workspace_id": ws.workspace_id, "stream": False,
            "context_refs": [created.file_id] if select else []}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers, json=body)
        assert response.status_code in (200, 202), response.text
        run_id = response.json()["run_id"]
        for _ in range(300):
            session = runner.get_session(run_id)
            if session and session.state.status in ("completed", "partial", "failed"):
                break
            await asyncio.sleep(0.02)
    return runner.get_session(run_id).state, gw, seen, created.file_id


@pytest.mark.asyncio
async def test_unread_explicit_reference_gets_bounded_notes_and_no_system_tool_call(monkeypatch, tmp_path):
    from app.schemas.gateway import ModelReply

    replies = [ModelReply(content="draft without reading", tool_calls=[], finish_reason="stop", model_label="m")] * 3
    state, gw, seen, file_id = await _workspace_run(monkeypatch, tmp_path, replies)
    assert state.traces == [] and state.tool_call_count == 0          # nothing was read by the system
    assert gw.calls == 3                                               # first answer + 2 notes (limit)
    notes = [content for request in seen[1:] for role, content in request if role == "system" and "아직 읽지 않은" in (content or "")]
    assert len(notes) >= 1 and file_id in notes[-1]
    assert not any("enrich-" in json.dumps(request, ensure_ascii=False) for request in seen)
    assert state.evidence is not None and state.evidence.incomplete


@pytest.mark.asyncio
async def test_a_named_but_unselected_file_is_not_read_by_the_system(monkeypatch, tmp_path):
    from app.schemas.gateway import ModelReply

    state, gw, seen, file_id = await _workspace_run(
        monkeypatch, tmp_path, [ModelReply(content="ok", tool_calls=[], finish_reason="stop", model_label="m")], select=False)
    assert gw.calls == 1 and state.traces == [] and not state.references.has_requested
    assert any("힌트일 뿐" in (content or "") and file_id in (content or "") for role, content in seen[0] if role == "system")


# ------------------------------------------------------------------ HF02-B2

@pytest.mark.parametrize("name", ["workspace.read_file", "workspace_read_file"])
def test_b2_recovery_is_a_suggestion_for_canonical_and_wire_names(name):
    """U2.6 PRE-GATE FIX-02 replaces HF02-B2's system-built recovery read: the suggestion goes to the model,
    in the caller's naming style, and is never a call."""
    from app.runtime.recovery import recovery_suggestion

    stale = SimpleNamespace(status="failed", error_code="stale_reference", tool_name=name,
                            arguments={"workspace_id": "ws", "file_id": "wf_1", "cursor": "c1"})
    assert recovery_suggestion(stale) == {"tool": name, "change": "drop the cursor and read from the start"}
    retrieve = "workspace.retrieve" if "." in name else "workspace_retrieve"
    pending = SimpleNamespace(status="failed", error_code="index_not_ready", tool_name=retrieve,
                              arguments={"workspace_id": "ws", "file_id": "wf_1", "query": "q"})
    assert recovery_suggestion(pending)["tool"] == name


def test_more_than_ten_references_is_too_many_not_invalid():
    error = canonical_reference_error(DocumentReferenceError(
        "Too many document references", code="invalid_request", reason="too_many_references", limit=10))
    assert (error.code.value, error.http_status, error.context) == ("invalid_request", 400,
                                                                    {"reason": "too_many_references", "limit": 10})
