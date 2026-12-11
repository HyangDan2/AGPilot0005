"""WO-B01-S02 U2.6-HF01 — real-LLM contract corrections (FIX-01..05) and the recovery evidence they enable.

FIX-01 a session attachment id given to a Workspace tool is a reference-type mismatch (active run scope only)
FIX-02 a wrong chunk id on a readable document is a correctable ``chunk_not_found``, not ``file_not_found``
FIX-03 no system argument binding: ``doc_id`` stays in the schema; missing / unknown arguments are refused
FIX-04 a scanned PDF seen through its outline or an empty search reports ``no_text_layer``
FIX-05 AGTools' structured not-found is canonical; raw transport text never reaches the model
AGTools is faked in process; no model or provider is called.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.runtime.state import ToolExecutionTrace
from app.schemas.gateway import FunctionCall, ToolCall
from tests.test_b01_s02_u21_attachment_registry import (  # noqa: F401 - pytest fixture
    _bind, _client, _headers, _upload, agtools,
)

CONV = "conv-u21"


def _tool(name, **props):
    from app.schemas.gateway import ToolDefinition, ToolFunctionDefinition

    return ToolDefinition(function=ToolFunctionDefinition(
        name=name, description=name, parameters={"type": "object", "properties": props,
                                                  "required": [k for k in props if k != "limit"]}))


# ------------------------------------------------------------------ FIX-03 arguments integrity

@pytest.mark.parametrize("refs", [["att-a"], ["att-a", "att-b"]])
def test_doc_id_stays_required_with_in_scope_ids_for_one_or_many_attachments(refs):
    from app.runtime.graph import _attachment_tool_definitions

    defs = _attachment_tool_definitions(
        [_tool("document.search", doc_id={"type": "string"}, query={"type": "string"}),
         _tool("workspace.read_file", file_id={"type": "string"})], refs)
    search = defs[0].function.parameters
    assert search["properties"]["doc_id"]["enum"] == refs                     # the model picks one
    assert search["required"][0] == "doc_id" and "query" in search["required"]
    assert search["additionalProperties"] is False
    assert defs[1].function.parameters == _tool("workspace.read_file", file_id={"type": "string"}).function.parameters


def test_runtime_has_no_argument_binding_left():
    import inspect

    from app.runtime import graph

    assert not hasattr(graph, "_bind_attachment_arguments")
    source = inspect.getsource(graph.model_node)
    assert 'arguments["doc_id"]' not in source and "attachment_arguments" not in source


class _Shared:
    """A shared runtime that records whether the dispatcher handed the call over."""

    def __init__(self, raises=None):
        self.calls, self.raises = [], raises

    def handles(self, name):
        return True

    async def execute(self, name, args, timeout=None):
        self.calls.append((name, dict(args)))
        if self.raises:
            raise self.raises
        return {"ok": True}


def _call(name, **args):
    return ToolCall(id="call-model-1", function=FunctionCall(name=name, arguments=json.dumps(args)))


def test_missing_doc_id_is_validated_not_refused_as_out_of_scope_and_never_filled():
    from app.tools.dispatcher import ToolDispatcher
    from app.workflow.omni_tools import OmniToolError

    shared = _Shared(OmniToolError("invalid_arguments", "Missing required argument: 'doc_id'"))
    res = asyncio.run(ToolDispatcher().execute_tool_call(_call("document.search", query="q"), allowed_document_ids=["att-a"],
                                                          shared=shared))
    assert shared.calls == [("document.search", {"query": "q"})]              # no doc_id added
    assert res.trace.arguments == {"query": "q"} and res.trace.tool_call_id == "call-model-1"
    assert json.loads(res.content)["code"] == "invalid_arguments"


def test_doc_id_outside_the_run_is_refused_before_dispatch():
    from app.tools.dispatcher import ToolDispatcher

    shared = _Shared()
    res = asyncio.run(ToolDispatcher().execute_tool_call(_call("document.search", doc_id="att-zzz", query="q"),
                                                          allowed_document_ids=["att-a"], shared=shared))
    assert shared.calls == [] and json.loads(res.content)["context"]["reason"] == "document_not_referenced"


def _omni(spec_props, required, handler, *, closed=None, name="search", namespace="document"):
    from app.workflow.omni_tools import OmniToolRuntime
    from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec

    schema = {"type": "object", "properties": spec_props, "required": required}
    if closed is not None:
        schema["additionalProperties"] = not closed
    reg = UnifiedToolRegistry()
    reg.register(UnifiedToolSpec(name=name, namespace=namespace, version="1.0.0", description="t", input_schema=schema,
                                 output_schema={"type": "object"}, capability=f"{namespace}.{name}", permission="read",
                                 side_effect="read", approval_required=False, source="builtin"),
                 handler=handler, supersede=True)
    return OmniToolRuntime(registry=reg, exclusive_definitions=True, pause_on_missing_approval=False,
                           side_effects_require_approval=False)


def test_missing_required_and_unknown_arguments_are_canonical_errors_and_never_dispatched():
    from app.workflow.omni_tools import OmniToolError

    seen = []
    rt = _omni({"doc_id": {"type": "string"}, "query": {"type": "string"}}, ["doc_id", "query"],
               lambda **kw: seen.append(kw) or {"ok": True})
    with pytest.raises(OmniToolError) as missing:
        asyncio.run(rt.execute("document.search", {"query": "q"}))
    assert missing.value.code == "invalid_arguments" and "doc_id" in str(missing.value)
    with pytest.raises(OmniToolError) as unknown:
        asyncio.run(rt.execute("document.search", {"doc_id": "att-a", "query": "q", "chunk": "x"}))
    assert (unknown.value.code, unknown.value.retryable) == ("invalid_request", False)
    assert unknown.value.context["reason"] == "unknown_argument" and unknown.value.context["arguments"] == ["chunk"]
    assert seen == []


def test_unknown_argument_on_any_closed_schema_and_open_schemas_unchanged():
    from app.workflow.omni_tools import OmniToolError

    rt = _omni({"path": {"type": "string"}}, ["path"], lambda **kw: {"ok": True}, closed=True,
               name="read_x", namespace="workspace")
    with pytest.raises(OmniToolError) as unknown:
        asyncio.run(rt.execute("workspace.read_x", {"path": "a", "extra": 1}))
    assert unknown.value.code == "invalid_request"
    open_rt = _omni({"path": {"type": "string"}}, ["path"], lambda **kw: {"ok": True, "kw": sorted(kw)},
                    name="loose", namespace="mcp")
    assert asyncio.run(open_rt.execute("mcp.loose", {"path": "a", "extra": 1}))   # not declared closed: untouched


def test_unparseable_arguments_are_a_canonical_error_not_a_crash():
    from app.tools.dispatcher import ToolDispatcher

    call = ToolCall(id="c", function=FunctionCall(name="document.search", arguments="{not json"))
    res = asyncio.run(ToolDispatcher().execute_tool_call(call, allowed_document_ids=["att-a"], shared=_Shared()))
    assert res.is_error and json.loads(res.content)["code"] == "invalid_arguments"


# ------------------------------------------------------------------ FIX-01 reference type contract (active scope)

async def _workspace(client):
    created = await client.post("/api/v1/workspaces", json={"name": "hf01"}, headers=_headers())
    assert created.status_code in (200, 201), created.text
    return created.json()["workspace_id"]


def _resolve(workspace_id, file_id, conversation=CONV, owner="u21-owner"):
    from app.core.auth import ExecutionScope, current_execution_scope, current_run_conversation_id
    from app.workspace.runtime import get_runtime
    from app.workspace.tools import resolve_file

    scope = ExecutionScope(authenticated=True, auth_source="trusted_proxy", tenant_id="u21-tenant",
                           owner_id=owner, service_id="hd2ai-beta", role="user")
    s = current_execution_scope.set(scope)
    c = current_run_conversation_id.set(conversation)
    try:
        return resolve_file(get_runtime().manager, workspace_id, scope, file_id=file_id)
    finally:
        current_run_conversation_id.reset(c)
        current_execution_scope.reset(s)


def _code(fn):
    from app.workspace.manager import WorkspaceFailure

    with pytest.raises(WorkspaceFailure) as caught:
        fn()
    return caught.value.error.code.value, dict(caught.value.error.context)


@pytest.mark.asyncio
async def test_active_attachment_on_a_workspace_tool_is_a_type_mismatch_and_lifecycle_closes_it(agtools):
    async with await _client() as client:
        await _bind(client)
        wid = await _workspace(client)
        att = (await _upload(client)).json()["document_id"]
        code, ctx = _code(lambda: _resolve(wid, att))
        assert code == "invalid_request"
        assert ctx == {"reason": "reference_type_mismatch", "file_id": att, "reference_type": "session_attachment",
                       "expected_reference_type": "workspace_file"}
        await client.patch(f"/api/v1/conversations/{CONV}/attachments/{att}", headers=_headers(), json={"lifecycle": "detached"})
        assert _code(lambda: _resolve(wid, att))[0] == "file_not_found"               # checked at call time
        await client.patch(f"/api/v1/conversations/{CONV}/attachments/{att}", headers=_headers(), json={"lifecycle": "active"})
        assert _code(lambda: _resolve(wid, att))[0] == "invalid_request"
        await client.delete(f"/api/v1/conversations/{CONV}/attachments/{att}", headers=_headers())
        code, ctx = _code(lambda: _resolve(wid, att))
        assert code == "file_not_found" and "reference_type" not in ctx


@pytest.mark.asyncio
async def test_foreign_unknown_or_unscoped_ids_disclose_nothing(agtools):
    async with await _client() as client:
        await _bind(client)
        await _bind(client, conversation="conv-other")
        wid = await _workspace(client)
        other = (await _upload(client, conversation="conv-other")).json()["document_id"]
        for file_id, kwargs in ((other, {}), ("att-doc_unknown", {}), (other, {"owner": "someone-else"}),
                                ("wf_missing", {})):
            code, ctx = _code(lambda: _resolve(wid, file_id, **kwargs))
            assert code in ("file_not_found", "workspace_not_found") and "reference_type" not in ctx, (file_id, code)
        mine = (await _upload(client)).json()["document_id"]
        code, ctx = _code(lambda: _resolve(wid, mine, conversation="conv-other"))   # other conversation's scope
        assert code == "file_not_found" and "reference_type" not in ctx


# ------------------------------------------------------------------ FIX-02 part errors

class _Status:
    def __init__(self, found):
        self.found = found

    async def document_status(self, doc_id):
        return dict(self.found)


def _http_404(url):
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError("404", request=request, response=httpx.Response(404, json={"detail": "Chunk not found"},
                                                                                 request=request))


@pytest.mark.parametrize("found,expected", [
    ({"code": "text_not_available", "parse_status": "completed"}, ("invalid_request", "chunk_not_found")),
    ({"code": "file_not_found"}, ("file_not_found", None)),                                 # document gone
    ({"code": "index_not_ready", "retryable": True, "parse_status": "processing"}, ("index_not_ready", None)),
    ({"code": "parser_failed", "parse_status": "failed", "reason": "corrupt_file"}, ("parser_failed", "corrupt_file")),
])
def test_wrong_chunk_id_is_separated_from_document_states(monkeypatch, found, expected):
    from app.adapters import document
    from app.tools.dynamic_discovery import _document_tool_error

    monkeypatch.setattr(document, "AGToolsHttpAdapter", lambda: _Status(found))
    err = asyncio.run(_document_tool_error("att-x", _http_404("http://t/api/v1/documents/d/chunks/sec_001"),
                                           chunk_id="sec_001"))
    assert (err.code, err.context.get("reason")) == expected
    if err.code == "invalid_request":
        assert err.retryable is False and err.context == {"document_id": "att-x", "chunk_id": "sec_001",
                                                          "reason": "chunk_not_found"}


def test_section_and_chunk_ids_keep_separate_meanings(monkeypatch):
    from app.adapters import document
    from app.tools.dynamic_discovery import _document_tool_error

    monkeypatch.setattr(document, "AGToolsHttpAdapter", lambda: _Status({"code": "text_not_available"}))
    section = asyncio.run(_document_tool_error("att-x", _http_404("http://t/x"), section_id="2025"))
    chunk = asyncio.run(_document_tool_error("att-x", _http_404("http://t/x"), chunk_id="sec_001"))
    assert section.code == "section_not_found" and chunk.context["reason"] == "chunk_not_found"


def test_invoker_names_the_chunk_of_a_read_chunk_path():
    import inspect

    from app.tools import dynamic_discovery

    source = inspect.getsource(dynamic_discovery)
    assert '"{chunk_id}" in ep_path' in source and "chunk_id=chunk_ref" in source


# ------------------------------------------------------------------ FIX-04 no text layer through outline / search

class _Sections:
    def __init__(self, sections, outline=None, fail=False):
        self.sections, self.outline, self.fail, self.calls = sections, outline, fail, []

    async def get(self, url, headers=None):
        self.calls.append(url)
        if self.fail:
            raise httpx.ConnectError("down")
        if url.endswith("/outline"):
            return SimpleNamespace(status_code=200, json=lambda: {"sections": self.outline})
        return SimpleNamespace(status_code=200, json=lambda: self.sections[url.rsplit("/", 1)[-1]])


def _sec(i):
    return {"section_id": f"sec_{i:03d}", "title": f"Page {i}", "source": {"type": "pdf", "page": i}}


def test_scanned_pdf_outline_is_no_text_layer_not_content():
    from app.tools.dynamic_discovery import _mark_pdf_structure_without_text
    from app.workflow.omni_tools import OmniToolError

    client = _Sections({"sec_001": {"content": ""}})
    with pytest.raises(OmniToolError) as caught:
        asyncio.run(_mark_pdf_structure_without_text(client, "http://t/api/v1/documents/d/outline", {},
                                                     {"status": "completed", "sections": [_sec(1)]}, "att-s"))
    assert (caught.value.code, caught.value.context["reason"], caught.value.context["pages"]) == (
        "text_not_available", "no_text_layer", [1])


def test_mixed_pdf_outline_names_pages_without_text_and_text_pdf_is_untouched():
    from app.tools.dynamic_discovery import _mark_pdf_structure_without_text

    body = {"sections": [_sec(1), _sec(2)]}
    out = asyncio.run(_mark_pdf_structure_without_text(
        _Sections({"sec_001": {"content": "Intro text"}, "sec_002": {"content": " "}}),
        "http://t/api/v1/documents/d/outline", {}, body, "att-s"))
    assert out["pages_without_text"] == [2] and out["sections"] == body["sections"]
    text = asyncio.run(_mark_pdf_structure_without_text(
        _Sections({"sec_001": {"content": "a"}, "sec_002": {"content": "b"}}),
        "http://t/api/v1/documents/d/outline", {}, body, "att-s"))
    assert text == body


def test_empty_search_of_a_scanned_pdf_reports_no_text_layer_and_hits_are_untouched():
    from app.tools.dynamic_discovery import _mark_pdf_structure_without_text
    from app.workflow.omni_tools import OmniToolError

    client = _Sections({"sec_001": {"content": ""}}, outline=[_sec(1)])
    with pytest.raises(OmniToolError) as caught:
        asyncio.run(_mark_pdf_structure_without_text(client, "http://t/api/v1/documents/d/search", {},
                                                     {"query": "renewal", "total_matches": 0, "results": []}, "att-s"))
    assert caught.value.context["reason"] == "no_text_layer"
    hit = {"query": "q", "results": [{"chunk_id": "chk_0001", "snippet": "x"}]}
    assert asyncio.run(_mark_pdf_structure_without_text(client, "http://t/api/v1/documents/d/search", {}, hit, "a")) == hit


def test_undecidable_text_layer_is_not_guessed():
    from app.tools.dynamic_discovery import _mark_pdf_structure_without_text

    body = {"sections": [_sec(1)]}
    assert asyncio.run(_mark_pdf_structure_without_text(_Sections({}, fail=True), "http://t/api/v1/documents/d/outline",
                                                        {}, body, "a")) == body                      # check failed
    docx = {"sections": [{"section_id": "s1", "title": "H", "source": {"type": "docx"}}]}
    assert asyncio.run(_mark_pdf_structure_without_text(_Sections({}), "http://t/api/v1/documents/d/outline",
                                                        {}, docx, "a")) == docx                      # not a PDF
    many = {"sections": [_sec(i) for i in range(1, 60)]}
    client = _Sections({})
    assert asyncio.run(_mark_pdf_structure_without_text(client, "http://t/api/v1/documents/d/outline",
                                                        {}, many, "a")) == many and client.calls == []


# ------------------------------------------------------------------ FIX-05 canonical upstream errors

def _status_err(status, body, url="http://127.0.0.1:18781/api/v1/xlsx/analyze"):
    request = httpx.Request("POST", url)
    return httpx.HTTPStatusError("x", request=request, response=httpx.Response(status, json=body, request=request))


def test_agtools_structured_not_found_is_canonical_and_plain_404_is_not_guessed():
    from app.tools.dynamic_discovery import _upstream_refusal

    mapped = _upstream_refusal(_status_err(404, {"detail": {"code": "document_not_found", "message": "budget_2027.xlsx"}}))
    assert (mapped.code, mapped.retryable, mapped.context) == (
        "file_not_found", False, {"upstream_status": 404, "reason": "document_not_found"})
    assert "18781" not in str(mapped) and "http" not in str(mapped)
    assert _upstream_refusal(_status_err(404, {"detail": "Not Found"})) is None            # no structured code
    assert _upstream_refusal(_status_err(404, {"detail": {"code": "made_up"}})) is None
    assert _upstream_refusal(_status_err(403, {"detail": {"code": "forbidden"}})) is None   # permission: unchanged


def test_unmapped_upstream_http_failure_carries_status_not_transport_text():
    from app.workflow.omni_tools import OmniToolError

    def boom(**kw):
        raise _status_err(404, {"detail": "Not Found"})

    rt = _omni({"file_ref": {"type": "string"}}, ["file_ref"], boom, name="xlsx.analyze", namespace="office")
    with pytest.raises(OmniToolError) as caught:
        asyncio.run(rt.execute("office.xlsx.analyze", {"file_ref": "x"}))
    assert caught.value.code == "tool_execution_failed" and caught.value.context["upstream_status"] == 404
    assert "127.0.0.1" not in str(caught.value) and "developer.mozilla" not in str(caught.value)


# ------------------------------------------------------------------ recovery hints and evidence

def _failed(name, code, **args):
    return ToolExecutionTrace(step=1, tool_name=name, tool_call_id="c1", arguments=args, status="failed", error_code=code)


MISMATCH = {"reason": "reference_type_mismatch", "reference_type": "session_attachment"}
VISIBLE = ["document_search", "document_get_outline", "document_read_chunk", "workspace_read_file"]


def test_mismatch_hint_names_only_offered_document_tools_and_is_not_final():
    from app.runtime.recovery import recovery_block, recovery_suggestion

    tr = _failed("workspace.read_file", "invalid_request", workspace_id="w", file_id="att-a")
    s = recovery_suggestion(tr, MISMATCH, VISIBLE)
    assert s["tools"] == ["document.search", "document.get_outline", "document.read_chunk"]
    assert recovery_suggestion(tr, MISMATCH, ["document_search"])["tools"] == ["document.search"]
    assert recovery_suggestion(tr, MISMATCH, ["workspace_read_file"]) is None              # nothing offered
    assert recovery_suggestion(_failed("workspace_read_file", "invalid_request"), MISMATCH, VISIBLE)["tools"][0] == \
        "document_search"                                                                   # model's naming style
    block = recovery_block("invalid_request", 1, s)
    assert block["final"] is False and block["suggestion"] == s
    assert recovery_block("invalid_request", 2, s)["final"] is True                          # 2 hints, then stop


def test_chunk_hint_points_to_search_results_and_no_text_hint_forbids_guessing():
    from app.runtime.recovery import recovery_suggestion

    s = recovery_suggestion(_failed("document.read_chunk", "invalid_request", doc_id="att-a", chunk_id="sec_001"),
                            {"reason": "chunk_not_found"}, VISIBLE)
    assert s["tools"] == ["document.search"] and "section_id is not a chunk_id" in s["change"]
    s = recovery_suggestion(_failed("document.get_outline", "text_not_available", doc_id="att-s"),
                            {"reason": "no_text_layer"}, VISIBLE)
    assert "tools" not in s and "do not describe" in s["change"]


def test_identical_mismatch_repeated_stops_under_the_existing_limit():
    from app.runtime.recovery import STOP_CODE, screen

    tr = _failed("workspace.read_file", "invalid_request", workspace_id="w", file_id="att-a")
    again = _call("workspace.read_file", workspace_id="w", file_id="att-a")
    _execute, refused = screen([tr, tr], [again])
    assert refused and refused[0]["code"] in ("repeated_failure", STOP_CODE)


class _DocSpec:
    source, capability, side_effect, is_read_only = "agtools", "document.read_chunk", "read", True
    evidence = None


def test_attachment_recovery_counts_only_with_a_real_content_read():
    from app.runtime.delivery_gate import _read_recovered

    rt = SimpleNamespace(registry=SimpleNamespace(get=lambda name: _DocSpec() if name.startswith("document.") else
                                                  SimpleNamespace(source="builtin", capability="workspace_read_file",
                                                                  side_effect="read", is_read_only=True, evidence=None)))
    failed = _failed("workspace.read_file", "invalid_request", workspace_id="w", file_id="att-a")
    read = ToolExecutionTrace(step=2, tool_name="document.read_chunk", tool_call_id="c2", arguments={
        "doc_id": "att-a", "chunk_id": "chk_0001"}, status="completed")
    body = json.dumps({"chunk_id": "chk_0001", "document_id": "att-a", "content": "Budget approved: 420 million KRW.",
                       "source": {"type": "pdf", "page": 1}})
    assert _read_recovered(failed, [read], rt, {"c2": body})
    outline = ToolExecutionTrace(step=2, tool_name="document.get_outline", tool_call_id="c3",
                                 arguments={"doc_id": "att-a"}, status="completed")
    assert not _read_recovered(failed, [outline], rt, {"c3": json.dumps({"sections": [{"title": "Page 1"}]})})
