"""WO-B01-S03 U3.4 — B3 deterministic Evidence Integrity Validator (PO C-4).

Detects invalid citation, stale revision and unauthorized scope; never changes the answer, never
dispatches, never calls a tool; an invalid citation makes the run not a verified success."""
from __future__ import annotations

import ast
import inspect
import json
from types import SimpleNamespace

import pytest

from app.runtime import evidence_integrity as ei
from app.runtime import graph, grounded_synthesis, langgraph_r1
from app.schemas.gateway import GatewayMessage
from app.workspace.config import WorkspaceSettings
from app.workspace.embedding import LocalHashEmbeddingProvider
from app.workspace.indexer import WorkspaceIndexer
from app.workspace.manager import WorkspaceManager
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore
from tests.test_r2_workspace_retrieval import ParagraphIngestor, Scope


@pytest.fixture()
def ws(tmp_path):
    settings = WorkspaceSettings.for_testing(tmp_path)
    store = WorkspaceStore(settings.resolved_db_path())
    manager = WorkspaceManager(store, WorkspaceStorage(settings.resolved_storage_root(),
                                                       max_file_bytes=settings.max_file_bytes), settings)
    indexer = WorkspaceIndexer(manager, settings, ParagraphIngestor(), embedder=LocalHashEmbeddingProvider(settings))
    scope = Scope()
    wid = manager.create_workspace(scope, "b3").workspace_id
    fid = manager.upload_file(wid, scope, "policy.txt", ["숙박비 상한은 1박 12만원이다.\n\n정산은 30일 이내.".encode()]).file_id
    indexer.run_pending(limit=10)
    chunk = store.chunks_for_file(fid)[0]
    cit = "cit_" + "ab12" * 4
    store.upsert_citation({"citation_id": cit, "workspace_id": wid, "file_id": fid, "file_revision": chunk["file_revision"],
                           "chunk_id": chunk["chunk_id"], "file_name": "policy.txt", "page_number": chunk["page_number"],
                           "section": None, "source_excerpt": chunk["content"][:40], "created_at": "2026-12-12T00:00:00Z"})
    return SimpleNamespace(store=store, manager=manager, scope=scope, wid=wid, fid=fid, chunk=chunk, cit=cit)


def _run(ws, answer, *, cit=None, page=None, workspace=None, call_ws=None):
    cit = cit or ws.cit
    args = {"workspace_id": call_ws or ws.wid, "query": "숙박비"}
    excerpt = {"citation_id": cit, "chunk_id": ws.chunk["chunk_id"], "file_id": ws.fid,
               "file_revision": ws.chunk["file_revision"], "page_number": page or ws.chunk["page_number"]}
    if workspace:
        excerpt["workspace_id"] = workspace
    return SimpleNamespace(
        workspace_id=None, final_answer=answer, status="completed", claim_checks=[], context_report={},
        messages=[GatewayMessage(role="user", content="숙박비 상한은?"),
                  GatewayMessage(role="assistant", tool_calls=[{"id": "c1", "function": {
                      "name": "workspace_retrieve", "arguments": json.dumps(args)}}]),
                  GatewayMessage(role="tool", tool_call_id="c1", name="workspace_retrieve", content=json.dumps({
                      "status": "ok", "tool": "workspace.retrieve",
                      "result": {"workspace_id": ws.wid, "excerpts": [excerpt]}}))])


def test_valid_citation_passes_and_answer_is_untouched(ws):
    st = _run(ws, f"상한은 12만원입니다 [{ws.cit}]")
    report = ei.apply(st, lambda: ws.store)
    assert report["verdict"] == "valid" and st.status == "completed" and st.claim_checks == []
    assert st.final_answer == f"상한은 12만원입니다 [{ws.cit}]"
    assert report["model_calls"] == 0 and report["answer_replaced"] is False
    assert st.context_report["grounded_synthesis"]["validator"] == ei.VALIDATOR


def test_invalid_citation_detected(ws):
    st = _run(ws, "상한은 12만원 [cit_deadbeefdeadbeef]")
    report = ei.apply(st, lambda: ws.store)
    assert report["verdict"] == "invalid" and report["findings"][0]["code"] == "not_retrieved_in_run"
    assert st.status == "partial" and st.claim_checks[0]["code"] == "citation_integrity_failed"
    assert st.final_answer == "상한은 12만원 [cit_deadbeefdeadbeef]"
    # retrieved in the run but with no citation record
    st2 = _run(ws, "x [cit_feedfacefeedface]", cit="cit_feedfacefeedface")
    assert ei.apply(st2, lambda: ws.store)["findings"][0]["code"] == "citation_not_found"


def test_chunk_not_found_detected(ws):
    with ws.store.write() as conn:
        conn.execute("DELETE FROM workspace_chunk WHERE chunk_id=?", (ws.chunk["chunk_id"],))
    assert ei.apply(_run(ws, f"x [{ws.cit}]"), lambda: ws.store)["findings"][0]["code"] == "chunk_not_found"


def test_page_mismatch_detected(ws):
    st = _run(ws, f"x [{ws.cit}]", page=(ws.chunk["page_number"] or 0) + 7)
    assert ei.apply(st, lambda: ws.store)["findings"][0]["code"] == "page_mismatch"


def test_stale_revision_detected(ws):
    ws.manager.upload_file(ws.wid, ws.scope, "policy.txt", ["숙박비 상한은 1박 15만원이다.".encode()], overwrite=True)
    st = _run(ws, f"x [{ws.cit}]")
    report = ei.apply(st, lambda: ws.store)
    assert report["findings"][0]["code"] == "stale_revision" and st.status == "partial"


def test_unauthorized_scope_detected(ws):
    st = _run(ws, f"x [{ws.cit}]", workspace="ws_not_authorized", call_ws=ws.wid)
    assert ei.apply(st, lambda: ws.store)["findings"][0]["code"] == "unauthorized_scope"


def test_no_store_means_unverified_never_valid(ws):
    st = _run(ws, f"x [{ws.cit}]")
    report = ei.apply(st, lambda: None)
    assert report["verdict"] == "unverified" and st.status == "completed"


def test_answers_without_citations_do_not_touch_the_store(ws):
    called = []
    st = _run(ws, "인용 없이 답합니다")
    assert ei.apply(st, lambda: called.append(1))["verdict"] == "no_citations" and called == []


def test_c4_guards_are_explicit_and_wired():
    assert grounded_synthesis.GROUNDED_DISPATCH_ALLOWED is False
    assert grounded_synthesis.ABSTAIN_REPLACEMENT_ALLOWED is False
    assert langgraph_r1._abstain_replacement_allowed() is False
    src = inspect.getsource(langgraph_r1)
    assert "can_abstain=_abstain_replacement_allowed() and" in src
    assert "if _abstain_replacement_allowed() and packet and packet.retrieval_complete" in src
    gsrc = inspect.getsource(graph)
    assert "strict = strict and not pending_enrichment and GROUNDED_DISPATCH_ALLOWED" in gsrc
    # the validator module has no model client, no tool dispatch and no answer writer
    tree = ast.parse(inspect.getsource(ei))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
            {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not names & {"execute", "_invoke_client", "dispatch", "emit", "abstention"}
    assert "final_answer" not in {t.attr for n in ast.walk(tree) if isinstance(n, ast.Assign)
                                  for t in n.targets if isinstance(t, ast.Attribute)}
