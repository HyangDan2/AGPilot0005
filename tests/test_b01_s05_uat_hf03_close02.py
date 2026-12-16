"""WO-B01-S05-UAT-HF03-CLOSE-02: U01-U05 (Workspace) and A1-A3 (agentic) reproductions.

Every test here fails on hf03-qa2 (bc59460) and passes on the CLOSE-02 candidate. No external provider:
embeddings come from an in-process MockTransport, the model from the scripted Gateway client.
"""
from __future__ import annotations

import asyncio
import json
import unicodedata
import uuid

import httpx
import pytest

from app.workspace import index_identity as ii
from app.workspace.contracts import SearchMode
from app.workspace.indexer import WorkspaceIndexer
from app.workspace.retrieval import WorkspaceRetriever
from tests.test_b01_s03_u32_index_identity import _env, _gateway, _profile
from tests.test_r2_workspace_retrieval import ParagraphIngestor

UNKNOWN = dict(model_revision="REVISION_UNKNOWN")


def _restart(tmp_path, profile, monkeypatch, calls, **kw):
    monkeypatch.setattr(ii, "_PROCESS_EPOCH", uuid.uuid4().hex)
    emb, settings = _gateway(tmp_path, profile, calls=calls, **kw)
    return emb, settings


def _errors(env):
    with env.store.read() as conn:
        return {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT name, index_status, index_error FROM workspace_file WHERE workspace_id=?", (env.ws,))}


# --------------------------------------------------------------------------- U01 embeddings after a restart


def test_u01_a_new_file_after_a_restart_gets_vectors_while_old_vectors_wait(tmp_path, monkeypatch):
    calls = []
    emb, settings = _gateway(tmp_path, _profile(**UNKNOWN), calls=calls)
    env = _env(tmp_path, emb, settings)
    calls.clear()
    emb2, _ = _restart(tmp_path, _profile(**UNKNOWN), monkeypatch, calls)
    idx2 = WorkspaceIndexer(env.manager, settings, ParagraphIngestor(), embedder=emb2)
    assert idx2.index_identity_status(env.ws)["state"] == "reindex_required"
    env.manager.upload_file(env.ws, env.scope, "new.txt", ["항공권은 이코노미석이 원칙이다.".encode()])
    idx2.run_pending(limit=10)
    assert calls, "a file first indexed in this process is embedded (qa2: never)"
    st = idx2.index_identity_status(env.ws)
    assert st["state"] == "reindex_required"            # the old vectors are still not reused
    assert st["active_vectors"] == 1 and st["missing_vectors"] == 2   # only the old file's two chunks wait
    assert _errors(env)["new.txt"] == ("READY", None)
    n = len(calls)
    for _ in range(3):                                   # still no automatic re-embedding of old chunks
        assert idx2.backfill_vectors() == 0
        idx2.run_pending(limit=10)
    assert len(calls) == n


def test_u01_a_file_without_vectors_is_not_plain_ready_and_the_cause_is_classified(tmp_path):
    def handler(request):
        if request.url.path.endswith("/embedding-profile"):
            return httpx.Response(200, json=_profile())
        raise httpx.ReadTimeout("slow", request=request)

    from app.workspace.embedding import GatewayEmbeddingProvider
    from app.workspace.config import WorkspaceSettings

    settings = WorkspaceSettings.for_testing(tmp_path, embedding_gateway_url="http://dta.test",
                                             embedding_gateway_route="provider-adapter", embedding_gateway_token="t")
    emb = GatewayEmbeddingProvider(settings, client=httpx.Client(transport=httpx.MockTransport(handler)), capability={})
    env = _env(tmp_path, emb, settings)
    status, error = _errors(env)["policy.txt"]
    assert error == "embedding_timeout"                  # qa2: "embedding_failed" (cause erased)
    summary = env.indexer.status(env.ws, env.scope)
    assert summary.embedder.missing_vectors == 2 and summary.keyword_only == 1   # visible, not a silent READY


# --------------------------------------------------------------------------- U02 document.* in Workspace runs


def _tool(name):
    from app.schemas.gateway import ToolDefinition, ToolFunctionDefinition

    return ToolDefinition(function=ToolFunctionDefinition(
        name=name, description="", parameters={"type": "object", "properties": {"doc_id": {"type": "string"}, "query": {"type": "string"}},
                                               "required": ["doc_id"]}))


def test_u02_document_tools_are_offered_only_with_a_document_the_run_may_read():
    from app.runtime import graph
    from app.runtime.state import AgentState

    tools = [_tool("document.search"), _tool("document.get_outline"), _tool("workspace.read_file")]
    none = AgentState(run_id="r", workspace_id="ws1", context_refs=[], available_attachment_ids=[])
    names, hidden = graph.document_scoped_tools(tools, none)
    assert [t.function.name for t in names] == ["workspace.read_file"] and hidden == "no_document_reference"
    one = AgentState(run_id="r", context_refs=["att-1"], available_attachment_ids=["att-1"])   # no Workspace
    scoped, hidden = graph.document_scoped_tools(tools, one)
    assert hidden is None
    assert scoped[0].function.parameters["properties"]["doc_id"]["enum"] == ["att-1"]


def test_u02_a_workspace_file_id_on_a_document_tool_is_a_type_mismatch_with_a_workspace_read_suggestion():
    from app.runtime.recovery import recovery_suggestion
    from app.schemas.gateway import FunctionCall, ToolCall
    from app.tools.dispatcher import ToolDispatcher

    class _Shared:
        calls = []

        def handles(self, name):
            return True

        async def execute(self, name, args, timeout=None):
            self.calls.append(name)
            return {"ok": True}

    shared = _Shared()
    call = ToolCall(id="c1", function=FunctionCall(name="document.get_outline", arguments=json.dumps({"doc_id": "wf_abc123"})))
    res = asyncio.run(ToolDispatcher().execute_tool_call(call, allowed_document_ids=["att-1"], shared=shared))
    payload = json.loads(res.content)
    assert shared.calls == [] and payload["code"] == "invalid_request"            # qa2: file_not_found
    assert payload["context"]["reason"] == "reference_type_mismatch"
    assert payload["context"]["reference_type"] == "workspace_file"
    hint = recovery_suggestion(res.trace, payload["context"], ["workspace.read_file", "workspace.retrieve"])
    assert hint and hint["tools"][0] == "workspace.read_file" and "file_id" in hint["change"]


# --------------------------------------------------------------------------- U03 index queue order


def test_u03_the_workspace_in_use_is_indexed_first_and_others_wait(tmp_path):
    emb, settings = _gateway(tmp_path, _profile())
    env = _env(tmp_path, emb, settings)
    other = env.manager.create_workspace(env.scope, "other").workspace_id
    for i in range(3):
        env.manager.upload_file(other, env.scope, f"o{i}.txt", [f"다른 문서 {i}".encode()])
    for i in range(2):
        env.manager.upload_file(env.ws, env.scope, f"a{i}.txt", [f"활성 문서 {i}".encode()])
    env.indexer.focus(env.ws)
    first = env.store.claim_next_job(env.indexer.clock(), prefer=env.indexer.focused_workspaces())
    assert first["workspace_id"] == env.ws                # qa2: FIFO -> the other workspace's older job
    env.indexer._process(first)
    # while the focused workspace still has work, the others wait (and say why) instead of competing
    assert env.indexer.status(other, env.scope).waiting_reason == "another_workspace_in_use"
    second = env.indexer._claim()
    assert second["workspace_id"] == env.ws
    env.indexer._process(second)
    # work-conserving: once the workspace in use is idle, the others continue (no starvation)
    third = env.indexer._claim()
    assert third is not None and third["workspace_id"] == other
    assert env.indexer.status(other, env.scope).waiting_reason is None


# --------------------------------------------------------------------------- U04 questions during indexing


def test_u04_a_transport_error_is_an_embedding_failure_and_search_degrades(tmp_path):
    from app.workspace.embedding import EmbeddingUnavailable

    state = {"fail": False}
    calls = []

    def handler(request):
        if request.url.path.endswith("/embedding-profile"):
            return httpx.Response(200, json=_profile())
        if state["fail"]:
            raise httpx.ConnectError("refused", request=request)
        body = json.loads(request.content)
        calls.append(len(body["input"]))
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [0.1 * (i + 1)] * 8} for i in range(len(body["input"]))]})

    from app.workspace.embedding import GatewayEmbeddingProvider
    from app.workspace.config import WorkspaceSettings

    settings = WorkspaceSettings.for_testing(tmp_path, embedding_gateway_url="http://dta.test",
                                             embedding_gateway_route="provider-adapter", embedding_gateway_token="t")
    emb = GatewayEmbeddingProvider(settings, client=httpx.Client(transport=httpx.MockTransport(handler)), capability={})
    env = _env(tmp_path, emb, settings)
    state["fail"] = True
    with pytest.raises(EmbeddingUnavailable) as caught:   # qa2: raw httpx.ConnectError
        emb.embed_query("숙박비")
    assert str(caught.value) == "embedding_connect_error"
    r = env.retriever.search(env.ws, "숙박비 상한", mode=SearchMode.HYBRID, top_k=5)
    assert r.mode_effective is SearchMode.KEYWORD and r.degraded and r.results


def test_u04_embedding_never_writes_an_unfingerprinted_index_key(tmp_path):
    emb, settings = _gateway(tmp_path, _profile(dimensions=4), dim=8)   # the model answers with 8, not 4
    ii.ensure_identity(emb, settings, None)                             # as the indexer and retriever do
    key_before = emb.index_key
    assert ":fp-" in key_before
    emb.embed_documents(["가"])                                         # another thread may read the key now
    assert emb.dimension == 8
    assert emb.index_key == key_before                                  # qa2: "qwen3-embedding:0.6b:8"
    assert ":fp-" in ii.ensure_identity(emb, settings, None)            # the new identity is fingerprinted


# --------------------------------------------------------------------------- U05 a named file scopes the turn


def _ref(file_id, name, path=None):
    from app.knowledge.references import workspace_reference

    return workspace_reference(file_id=file_id, name=name, path=path or f"/{name}")


def test_u05_a_korean_name_typed_with_spaces_names_exactly_one_file():
    from app.knowledge.references import named_workspace_files

    refs = [_ref("wf_a", "A_보고서.pdf"), _ref("wf_b", "B_보고서.pdf"), _ref("wf_c", "A 보고서 회의록.docx"),
            _ref("wf_d", "A_보고서_부록.pdf")]
    unique, candidates = named_workspace_files("A 보고서 요약해줘", refs)
    assert unique is not None and unique.document_id == "wf_a" and [c.document_id for c in candidates] == ["wf_a"]
    nfd = [_ref("wf_n", unicodedata.normalize("NFD", "분기_실적.md"))]
    unique, _ = named_workspace_files("분기 실적 정리해줘", nfd)
    assert unique is not None and unique.document_id == "wf_n"
    unique, _ = named_workspace_files("A 보고서 부록 요약", refs)
    assert unique is not None and unique.document_id == "wf_d"            # the longer, more specific name wins


def test_u05_two_candidates_are_asked_about_never_widened():
    from app.knowledge.references import named_workspace_files

    refs = [_ref("wf_a", "A_보고서.pdf"), _ref("wf_m", "a보고서.md")]
    unique, candidates = named_workspace_files("A 보고서 요약해줘", refs)
    assert unique is None and {c.document_id for c in candidates} == {"wf_a", "wf_m"}
    unique, candidates = named_workspace_files("분기 실적이 어때?", refs)
    assert unique is None and candidates == []
    same = [_ref("wf_24", "A_보고서.pdf", "/2024/A_보고서.pdf"), _ref("wf_25", "A_보고서.pdf", "/2025/A_보고서.pdf")]
    unique, candidates = named_workspace_files("A 보고서 요약", same)
    assert unique is None and len(candidates) == 2
    unique, _ = named_workspace_files("2025/A_보고서.pdf 요약", same)
    assert unique is not None and unique.document_id == "wf_25"


def test_u05_retrieval_without_file_ids_stays_on_the_named_file(tmp_path):
    from types import SimpleNamespace

    from app.runtime.task_state import active_task_run
    from app.workspace.citations import CitationService
    from app.workspace.context import ContextAssembler
    from app.workspace.tools import ToolInvocationContext, WorkspaceToolAdapter

    emb, settings = _gateway(tmp_path, _profile())
    env = _env(tmp_path, emb, settings)
    env.manager.upload_file(env.ws, env.scope, "other.txt", ["숙박비 상한은 다른 규정에서 10만원이다.".encode()])
    env.indexer.run_pending(limit=10)
    files = {f.name: f.file_id for f in env.manager.list_files(env.ws, env.scope, recursive=True)}
    adapter = WorkspaceToolAdapter(env.manager, env.retriever, ContextAssembler(env.store, settings, env.retriever, CitationService(env.store)), settings)
    token = active_task_run.set(SimpleNamespace(named_file_scope=[files["policy.txt"]]))
    try:
        out = adapter._workspace_retrieve({"workspace_id": env.ws, "query": "숙박비 상한"},
                                          ToolInvocationContext(scope=env.scope))
    finally:
        active_task_run.reset(token)
    cited = {s["file_id"] for s in out["citations"]}
    assert cited == {files["policy.txt"]} and out["scope"]["source"] == "named_in_message"


# --------------------------------------------------------------------------- A1 authoring tools in a general chat


def test_a1_the_model_is_told_which_authoring_tools_need_a_workspace():
    from app.runtime.runner import workspace_required_note

    note = workspace_required_note({"project.skill_draft_save": "workspace_context_required",
                                    "project.workflow_draft_save": "workspace_context_required",
                                    "web.fetch": "rule_denied"})
    assert "project.skill_draft_save" in note and "project.workflow_draft_save" in note and "web.fetch" not in note
    assert "Workspace" in note and "저장했다" in note          # never claims a save it could not make
    assert workspace_required_note({}) is None


# --------------------------------------------------------------------------- A2 measured length


def test_a2_text_measure_counts_nfc_characters_with_and_without_spaces():
    from app.tools.builtin.text_measure import measure_text

    text = "한글 문장입니다.\nAB c"
    m = measure_text(text)
    assert m["chars_with_spaces"] == 14 and m["chars_without_spaces"] == 11 and m["lines"] == 2
    assert m["utf8_bytes"] == len(text.encode()) and m["unit"] == "nfc_grapheme"
    assert measure_text(unicodedata.normalize("NFD", "한글"))["chars_with_spaces"] == 2   # NFD jamo are not 6 chars
    assert measure_text("👍🏽가")["chars_with_spaces"] == 2                                  # one emoji = one char


def test_a2_text_measure_is_a_registered_read_only_builtin():
    from app.workflow.registry import UnifiedToolRegistry, register_native_builtins

    reg = UnifiedToolRegistry()
    register_native_builtins(reg)
    spec = reg.get("text.measure")
    assert spec is not None and spec.side_effect == "read" and not spec.requires_workspace_context


def test_a2_policy_v5_adds_text_measure_to_the_managed_profile_only_and_custom_is_reported(tmp_path, monkeypatch):
    from app.tools.policy import POLICY_MIGRATION_VERSION
    from tests.test_b01_s05_uat_hf03 import _store

    assert POLICY_MIGRATION_VERSION == 5
    base = {"schema": 1, "providers": {}, "migration_version": 4, "profiles": {
        "admin-full": {"tools": ["math.calculate"]},
        "mine": {"custom": True, "tools": ["web.search"]},
    }, "service_bindings": {"hd2ai-beta": "mine"}}
    store = _store(tmp_path, base)
    profiles = store.load()["profiles"]
    assert "text.measure" in profiles["admin-full"]["tools"]
    assert profiles["mine"]["tools"] == ["web.search"]                   # a custom profile is never extended
    from app.api import commands
    from app.core.auth import ExecutionScope

    monkeypatch.setattr("app.tools.policy.tool_policy", store)
    notices = commands._policy_notices(ExecutionScope("t", "u", "hd2ai-beta", "user", True, "trusted_proxy"))
    assert notices and notices[0]["code"] == "managed_tools_missing" and "project.skill_draft_save" in notices[0]["tools"]


# --------------------------------------------------------------------------- A3 approval waits are not failures


async def test_a3_an_approval_wait_is_not_a_failed_tool_and_expiry_needs_input_not_failure(monkeypatch):
    from app.main import app
    from tests.test_b01_s05_uat_hf03_close01 import _paused
    from tests.test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status

    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        run_id, paused = await _paused(client, monkeypatch, "a3", "a3.md", headers)
        waiting = [t for t in paused["traces"] if t["tool_call_id"] == "call_wf_1"]
        assert waiting and all(t["status"] == "awaiting_approval" for t in waiting)   # qa2: "failed"
        from app.runtime.recovery import failure_counts
        from app.runtime.runner import runner

        session = runner.get_session(run_id)
        assert failure_counts(session.state.traces) == {}
        first_id = paused["pending_approval"]["approval_id"]
        await runner._expire_approval(session, first_id)
        snap = (await client.get(f"/api/v1/agent/runs/{run_id}", headers=headers)).json()
        assert snap["status"] == "needs_input" and snap["error"] is None           # qa2: failed / approval_expired
        assert snap["termination_reason"] == "approval_expired"
        assert not [e for _, e in session.event_bus._buffer if e.event == "run.failed"]
        renewed = await client.post(f"/api/v1/agent/runs/{run_id}/approval/renew", headers=headers)
        assert renewed.status_code == 200, renewed.text
        again = await _wait_for_status(client, run_id, headers, {"awaiting_approval"})
        pa = again["pending_approval"]
        assert pa["approval_id"] != first_id and pa["tool_name"] == "workspace.create_file"
        ok = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
            "decision": "approve", "tool_name": pa["tool_name"], "expected_approval_id": pa["approval_id"],
            "expected_args_hash": pa["args_hash"]})
        assert ok.status_code == 200, ok.text
        done = await _wait_for_status(client, run_id, headers, {"completed", "partial", "failed"})
        assert done["status"] in ("completed", "partial")
        assert [d["approval_id"] for d in done["approval_decisions"]] == [pa["approval_id"]]


def test_a3_a_tool_that_answers_approval_required_releases_its_ledger_claim():
    from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
    from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec

    state = {"approved": False, "runs": 0}

    def handler(**kw):
        if not state["approved"]:
            return {"status": "approval_required", "error": {"code": "approval_required", "message": "needs approval"}}
        state["runs"] += 1
        return {"ok": True, "written": kw["name"]}

    reg = UnifiedToolRegistry()
    reg.register(UnifiedToolSpec(name="send", namespace="mcpish", version="1.0.0", description="t",
                                 input_schema={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
                                 output_schema={"type": "object"}, capability="mcpish.send", permission="write",
                                 side_effect="write", approval_required=False, source="builtin"),
                 handler=handler, supersede=True)
    rt = OmniToolRuntime(registry=reg, exclusive_definitions=True, pause_on_missing_approval=True,
                         side_effects_require_approval=False, execution_id="run-a3c")
    with pytest.raises(OmniToolError) as paused:
        asyncio.run(rt.execute("mcpish.send", {"name": "x"}))
    assert paused.value.code == "approval_required" and rt.pending_approval is not None
    assert not [r for r in rt.execution_ledger.records(run_id="run-a3c") if r.status == "failed"]   # qa2: failed
    state["approved"] = True
    rt.pending_approval = None
    out = asyncio.run(rt.execute("mcpish.send", {"name": "x"}))
    assert out["ok"] is True and state["runs"] == 1        # executed exactly once after approval


def test_a3_a_synced_empty_assistant_message_is_pending_not_failed(tmp_path):
    from app.runtime.conversation_archive import archive_status_for

    assert archive_status_for({"role": "assistant", "content": ""}) == "pending"           # qa2: failed
    assert archive_status_for({"role": "assistant", "content": "", "status": "awaiting_approval"}) == "pending"
    assert archive_status_for({"role": "assistant", "content": "x", "status": "failed"}) == "failed"
    assert archive_status_for({"role": "user", "content": "hi"}) == "complete"


def test_a2_an_unmeasured_length_claim_is_marked_as_an_estimate_and_a_measured_one_is_not():
    from app.runtime.truthfulness import check_length_claim
    from app.schemas.gateway import FunctionCall, GatewayMessage, ToolCall

    assert check_length_claim("작성한 글은 1,000자입니다.", [])["values"] == [1000]
    measured = [GatewayMessage(role="assistant", content="", tool_calls=[ToolCall(id="m1", function=FunctionCall(name="text.measure", arguments="{}"))]),
                GatewayMessage(role="tool", name="text.measure", tool_call_id="m1",
                               content=json.dumps({"chars_with_spaces": 1012, "chars_without_spaces": 780}))]
    assert check_length_claim("공백 포함 1,012자, 공백 제외 780자입니다.", measured) is None
    assert check_length_claim("3자 회의 결과입니다.", []) is None


def test_u03_the_open_workspace_is_focused_only_when_the_client_asks(tmp_path):
    from tests.test_r2_workspace_api import _create, api  # noqa: F401 - fixture body reused below

    gen = api.__wrapped__(tmp_path)
    client, runtime = next(gen)
    try:
        ws = _create(client)["workspace_id"]
        assert client.get(f"/api/v1/workspaces/{ws}/index/status").status_code == 200
        assert runtime.indexer.focused_workspaces() == []          # a plain poll never changes priority
        assert client.get(f"/api/v1/workspaces/{ws}/index/status", params={"focus": "true"}).status_code == 200
        assert runtime.indexer.focused_workspaces() == [ws]        # qa2: no focus (FIFO only)
    finally:
        next(gen, None)


def test_u03_c_workspace_parsing_asks_agtools_not_to_semantic_index(tmp_path):
    from app.workspace.config import WorkspaceSettings
    from app.workspace.ingest import AGToolsIngestor

    seen = []

    def handler(request):
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(201, json={"document_id": "doc_x", "status": "completed"})
        return httpx.Response(404, json={})

    settings = WorkspaceSettings.for_testing(tmp_path)
    ingestor = AGToolsIngestor(settings, client=httpx.Client(transport=httpx.MockTransport(handler),
                                                                        base_url="http://agtools/api/v1"))
    try:
        ingestor.extract("a.pdf", "application/pdf", b"%PDF-1.4")
    except Exception:  # noqa: BLE001 - only the upload request matters here
        pass
    upload = next(r for r in seen if r.method == "POST")
    assert upload.url.params.get("semantic_index") == "false"            # qa2: no parameter
