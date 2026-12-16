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


def test_u01_ad4_while_reindex_is_required_search_mixes_current_key_vectors_with_keywords(tmp_path, monkeypatch):
    """ADDENDUM 01 AD-4: restart -> 5 new files -> a query returns K2 vector hits for the new files plus
    keyword hits on the old file, with 0 use of the old key (K1); the response says so (missing_vectors)."""
    calls = []
    emb, settings = _gateway(tmp_path, _profile(**UNKNOWN), calls=calls)
    env = _env(tmp_path, emb, settings)
    k1 = emb.index_key
    emb2, _ = _restart(tmp_path, _profile(**UNKNOWN), monkeypatch, calls)
    idx2 = WorkspaceIndexer(env.manager, settings, ParagraphIngestor(), embedder=emb2)
    ret2 = WorkspaceRetriever(env.store, settings, emb2)
    new_ids = set()
    for i in range(5):
        new_ids.add(env.manager.upload_file(env.ws, env.scope, f"new{i}.txt",
                                            [f"새 규정 {i}: 숙박비 증빙은 영수증으로 제출한다.".encode()]).file_id)
    idx2.run_pending(limit=20)
    k2 = emb2.index_key
    assert k2 != k1 and ":fp-" in k1 and ":fp-" in k2
    keys_read = []
    for name in ("vector_rows_by_ids", "load_vectors"):
        original = getattr(env.store, name)

        def spy(ws, key, *a, _o=original, **kw):
            keys_read.append(key)
            return _o(ws, key, *a, **kw)
        monkeypatch.setattr(env.store, name, spy)
    cache_get = ret2.vector_cache.get

    def cache_spy(store, ws, key, *a, **kw):
        keys_read.append(key)
        return cache_get(store, ws, key, *a, **kw)
    monkeypatch.setattr(ret2.vector_cache, "get", cache_spy)

    r = ret2.search(env.ws, "숙박비 상한", mode=SearchMode.HYBRID, top_k=10)
    assert r.mode_effective is SearchMode.HYBRID                     # qa2/close02-v1: keyword only
    vector_files = {x.file_id for x in r.results if "vector" in (x.matched_by or [])}
    assert vector_files == new_ids                                   # 5 K2 vector hits, all new files
    old = [x for x in r.results if x.file_name == "policy.txt"]
    assert old and all("vector" not in (x.matched_by or []) for x in old) and all("keyword" in x.matched_by for x in old)
    assert keys_read and set(keys_read) == {k2}                      # K1 is never read
    cov = r.semantic_coverage
    assert cov["state"] == "partial" and cov["missing_vectors"] == 2 and "재색인 필요" in cov["message"]
    assert r.provider_status.embedding == "partial_reindex_required"
    # after an explicit reindex: one K2 space, no notice
    idx2.reindex(env.ws, env.scope)
    idx2.run_pending(limit=20)
    idx2.backfill_vectors(env.ws)
    after = ret2.search(env.ws, "숙박비 상한", mode=SearchMode.HYBRID, top_k=10)
    assert after.semantic_coverage is None and after.provider_status.embedding == "ok"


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


def test_u03_ad5_a_then_b_then_a_switches_without_duplicate_jobs(tmp_path):
    """ADDENDUM 01 AD-5 U03: A indexing, then a request on B -> B first; when B's queue is empty, A
    resumes; switching focus never creates or repeats a job."""
    emb, settings = _gateway(tmp_path, _profile())
    env = _env(tmp_path, emb, settings)
    a = env.ws
    b = env.manager.create_workspace(env.scope, "b").workspace_id
    for i in range(3):
        env.manager.upload_file(a, env.scope, f"a{i}.txt", [f"A 문서 {i}".encode()])
    for i in range(2):
        env.manager.upload_file(b, env.scope, f"b{i}.txt", [f"B 문서 {i}".encode()])
    jobs_before = {ws: len(env.store.list_jobs(ws)) for ws in (a, b)}
    order = []

    def step():
        job = env.indexer._claim()
        if job is None:
            return None
        order.append(job["workspace_id"])
        env.indexer._process(job)
        return job

    env.indexer.focus(a)
    step()                                                  # A is indexing
    env.indexer.focus(b)                                    # the user asks something on B
    step(); step()                                          # B goes first until its queue is empty
    while step() is not None:
        pass                                                # then A resumes
    assert order == [a, b, b, a, a]
    for ws in (a, b):
        jobs = env.store.list_jobs(ws)
        assert len(jobs) == jobs_before[ws]                 # focus switches added no job
        keys = [(j["file_id"], j["file_revision"]) for j in jobs]
        assert len(keys) == len(set(keys))                  # 0 duplicate jobs
        assert {j["state"] for j in jobs} == {"READY"}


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


def test_u05_ad5_a_generic_noun_stem_never_sets_scope():
    """ADDENDUM 01 AD-5 U05: with only 보고서.pdf, "새 보고서 초안 써줘" scopes nothing."""
    from app.knowledge.references import named_workspace_files

    for name in ("보고서.pdf", "문서.docx", "파일.txt", "요약.md", "자료.pdf", "회의록.hwp", "Report.pdf",
                 "document.md", "FILE.txt"):
        unique, candidates = named_workspace_files(f"새 {name.split('.')[0]} 초안 써줘", [_ref("wf_g", name)])
        assert unique is None and candidates == [], name
    unique, _ = named_workspace_files("새 보고서 초안 써줘", [_ref("wf_g", "보고서.pdf"), _ref("wf_q", "분기_보고서.pdf")])
    assert unique is None                                                  # a partial name never matches
    unique, _ = named_workspace_files("분기 보고서 요약", [_ref("wf_g", "보고서.pdf"), _ref("wf_q", "분기_보고서.pdf")])
    assert unique is not None and unique.document_id == "wf_q"            # a specific stem still scopes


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


async def test_a3b_ad5_a_later_turn_after_expiry_makes_renew_not_resumable(monkeypatch):
    """ADDENDUM 01 AD-5 A3-b: once the conversation has a later turn, "다시 요청" issues no card;
    the run stays needs_input (approval_expired_not_resumable), never failed, no run.failed."""
    from app.main import app
    from tests.test_b01_s05_uat_hf03_close01 import _paused
    from tests.test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status

    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        run_id, paused = await _paused(client, monkeypatch, "a3b", "a3b.md", headers)
        from app.runtime.runner import runner

        session = runner.get_session(run_id)
        await runner._expire_approval(session, paused["pending_approval"]["approval_id"])
        later = await client.post("/api/v1/agent/runs", headers=headers, json={
            "message": "다른 질문", "workspace_id": session.state.workspace_id, "conversation_id": "conv-a3b"})
        assert later.status_code in (200, 201, 202), later.text
        await _wait_for_status(client, later.json()["run_id"], headers, {"completed", "partial", "failed"})
        renewed = await client.post(f"/api/v1/agent/runs/{run_id}/approval/renew", headers=headers)
        assert renewed.status_code == 200, renewed.text
        body = renewed.json()
        assert body["status"] == "needs_input" and body["reason"] == "approval_expired_not_resumable"
        assert body["pending_approval"] is None and "새로 요청" in body["message"]
        snap = (await client.get(f"/api/v1/agent/runs/{run_id}", headers=headers)).json()
        assert snap["status"] == "needs_input" and snap["error"] is None
        assert snap["termination_reason"] == "approval_expired_not_resumable"
        assert not [e for _, e in session.event_bus._buffer if e.event == "run.failed"]
        again = await client.post(f"/api/v1/agent/runs/{run_id}/approval/renew", headers=headers)
        assert again.json()["pending_approval"] is None                         # still no card


async def test_a3b_ad5_after_an_app_restart_an_expired_turn_is_not_resumable(monkeypatch):
    from app.main import app
    from tests.test_b01_s05_uat_hf03_close01 import _paused
    from tests.test_r35_fix002_a2_http_gate import _auth_headers

    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        run_id, paused = await _paused(client, monkeypatch, "a3r", "a3r.md", headers)
        from app.runtime.runner import runner

        session = runner.get_session(run_id)
        await runner._expire_approval(session, paused["pending_approval"]["approval_id"])
        runner.sessions.pop(run_id)                                              # process restart: memory gone
        renewed = await client.post(f"/api/v1/agent/runs/{run_id}/approval/renew", headers=headers)
        assert renewed.status_code == 410
        body = renewed.json()
        assert body["status"] == "needs_input" and body["reason"] == "approval_expired_not_resumable"
        assert body["pending_approval"] is None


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


def test_a2_ad6_no_claim_regex_or_auto_rewrite_only_the_measure_rule():
    """ADDENDUM 01 AD-6: no "추정" claim check, no hard-coded N자 regex, no ±5% rewrite; the rule only
    points length questions / N자 requests at text.measure, default unit chars_with_spaces."""
    from types import SimpleNamespace

    import app.runtime.truthfulness as truth
    from app.runtime.runner import LENGTH_RULE

    assert not hasattr(truth, "check_length_claim") and not hasattr(truth, "_LENGTH_CLAIM")
    state = SimpleNamespace(final_answer="작성한 글은 1,000자입니다.", messages=[], status="completed", claim_checks=[])
    assert truth.apply(state) is None and state.final_answer == "작성한 글은 1,000자입니다."
    assert "text.measure" in LENGTH_RULE and "chars_with_spaces" in LENGTH_RULE
    assert "±" not in LENGTH_RULE and "고쳐" not in LENGTH_RULE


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


# --------------------------------------------------------------------------- R1 read page sized from the run budget
def _read_env(tmp_path, chars=200_000):
    from app.workspace.citations import CitationService
    from app.workspace.context import ContextAssembler
    from app.workspace.tools import WorkspaceToolAdapter

    emb, settings = _gateway(tmp_path, _profile())
    env = _env(tmp_path, emb, settings)
    body = ("가나다라마바사 아자차카타파하 " * (chars // 16 + 1))[:chars]
    env.manager.upload_file(env.ws, env.scope, "long.txt", [body.encode()])
    adapter = WorkspaceToolAdapter(env.manager, env.retriever,
                                   ContextAssembler(env.store, settings, env.retriever, CitationService(env.store)), settings)
    return env, adapter


def _read(env, adapter, run_budget, **arguments):
    from types import SimpleNamespace

    from app.runtime.task_state import active_task_run
    from app.workspace.tools import ToolInvocationContext

    token = active_task_run.set(SimpleNamespace(named_file_scope=[], tool_read_budget_tokens=run_budget)) \
        if run_budget is not None else None
    try:
        return adapter._workspace_read_file({"workspace_id": env.ws, "path": "long.txt", **arguments},
                                            ToolInvocationContext(scope=env.scope))
    finally:
        if token is not None:
            active_task_run.reset(token)


def _window(out):
    return out.get("text") or (out.get("content") or {}).get("text") or ""


def _tokens(out):
    from app.runtime.context import context_manager

    return context_manager.estimate_tokens(_window(out))


def test_r1_default_read_page_in_a_run_is_a_fixed_6k_capped_by_the_remaining_budget(tmp_path):
    env, adapter = _read_env(tmp_path)
    big = _read(env, adapter, 200_000)            # a 256k route with a short prompt: the fixed default, not 32k
    assert 5_900 <= _tokens(big) <= 6_000
    small = _read(env, adapter, 3_000)             # little room left: half of what remains
    assert 1_400 <= _tokens(small) <= 1_500 and small["has_more"] is True


def test_r1_an_explicit_large_page_is_allowed_up_to_the_cap(tmp_path):
    env, adapter = _read_env(tmp_path)
    out = _read(env, adapter, 200_000, max_tokens=32_000)
    assert 31_000 <= _tokens(out) <= 32_000


def test_r1_a_korean_page_is_sized_by_its_token_cost_not_three_chars_per_token(tmp_path):
    env, adapter = _read_env(tmp_path)
    out = _read(env, adapter, 200_000, max_tokens=32_000)
    # Hangul is ~1 estimated token per character: 32k tokens must not become 96k characters (~3x over budget).
    assert len(_window(out)) < 40_000 and _tokens(out) <= 32_000


def test_r1_an_ascii_page_keeps_three_chars_per_token(tmp_path):
    from app.workspace.tools import ToolInvocationContext

    env, adapter = _read_env(tmp_path)
    env.manager.upload_file(env.ws, env.scope, "en.txt", [("lorem ipsum dolor sit amet " * 20_000).encode()])
    out = adapter._workspace_read_file({"workspace_id": env.ws, "path": "en.txt", "max_tokens": 2_000},
                                       ToolInvocationContext(scope=env.scope))
    assert len(_window(out)) == 6_000


def test_r1_an_explicit_page_size_is_capped_by_the_remaining_run_budget(tmp_path):
    env, adapter = _read_env(tmp_path)
    out = _read(env, adapter, 3_000, max_tokens=32_000)
    assert _tokens(out) <= 1_500 and out["has_more"] is True


def test_r1_without_a_run_budget_the_previous_default_is_kept(tmp_path):
    env, adapter = _read_env(tmp_path)
    assert 1_900 <= _tokens(_read(env, adapter, None)) <= 2_000


def test_r1_the_model_step_records_the_remaining_input_budget():
    from types import SimpleNamespace

    from app.runtime.graph import record_tool_read_budget

    state = SimpleNamespace(tool_read_budget_tokens=None)
    record_tool_read_budget(state, input_budget=240_000, prompt_tokens=40_000)
    assert state.tool_read_budget_tokens == 200_000
    record_tool_read_budget(state, input_budget=None, prompt_tokens=40_000)
    assert state.tool_read_budget_tokens is None
    record_tool_read_budget(state, input_budget=10_000, prompt_tokens=12_000)
    assert state.tool_read_budget_tokens == 0


def test_r1_reads_in_one_step_share_the_remaining_budget(tmp_path):
    from types import SimpleNamespace

    from app.runtime.task_state import active_task_run
    from app.workspace.tools import ToolInvocationContext

    env, adapter = _read_env(tmp_path)
    run = SimpleNamespace(named_file_scope=[], tool_read_budget_tokens=40_000)
    token = active_task_run.set(run)
    try:
        pages = [adapter._workspace_read_file({"workspace_id": env.ws, "path": "long.txt", "offset_chars": offset,
                                               "max_tokens": 32_000},
                                              ToolInvocationContext(scope=env.scope)) for offset in (0, 50_000, 100_000)]
    finally:
        active_task_run.reset(token)
    spent = sum(_tokens(page) for page in pages)
    assert spent <= 40_000 and _tokens(pages[0]) > _tokens(pages[1]) > _tokens(pages[2])
