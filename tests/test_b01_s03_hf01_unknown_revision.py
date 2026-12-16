"""WO-B01-S03-HF01 WP-04 — unknown model revision safety across a restart (AGCore workspace).

A restart is simulated exactly as it happens: a new process epoch and a new embedder / indexer /
retriever over the same persistent store."""
from __future__ import annotations

import uuid

from app.workspace import index_identity as ii
from app.workspace.contracts import SearchMode
from app.workspace.indexer import WorkspaceIndexer
from app.workspace.retrieval import WorkspaceRetriever
from tests.test_b01_s03_u32_index_identity import DIGEST, _env, _gateway, _profile
from tests.test_r2_workspace_retrieval import ParagraphIngestor

UNKNOWN = dict(model_revision="REVISION_UNKNOWN")


def _restart(tmp_path, env, profile, monkeypatch, calls):
    monkeypatch.setattr(ii, "_PROCESS_EPOCH", uuid.uuid4().hex)
    emb, settings = _gateway(tmp_path, profile, calls=calls)
    indexer = WorkspaceIndexer(env.manager, settings, ParagraphIngestor(), embedder=emb)
    retriever = WorkspaceRetriever(env.store, settings, emb)
    return emb, indexer, retriever


def test_unknown_revision_restart_needs_explicit_reindex_and_never_loops(tmp_path, monkeypatch):
    calls = []
    emb, settings = _gateway(tmp_path, _profile(**UNKNOWN), calls=calls)
    env = _env(tmp_path, emb, settings)
    first_key = emb.index_key
    assert env.indexer.index_identity_status(env.ws)["state"] == "active" and calls

    # ---- restart
    calls.clear()
    emb2, idx2, ret2 = _restart(tmp_path, env, _profile(**UNKNOWN), monkeypatch, calls)
    st = idx2.index_identity_status(env.ws)
    assert st["index_key"] != first_key and st["state"] == "reindex_required"
    assert st["reindex_reason"] == "revision_unknown_restart" and first_key in st["stale"]
    for _ in range(3):                                     # worker passes: no automatic re-embedding
        assert idx2.backfill_vectors() == 0
        idx2.run_pending(limit=10)
    assert calls == []
    r = ret2.search(env.ws, "숙박비 상한", mode=SearchMode.HYBRID, top_k=5)
    assert r.mode_effective is SearchMode.KEYWORD and r.degraded
    assert r.provider_status.embedding == "reindex_required" and r.degradation_reason == "vector_index_empty"
    assert calls == []                                     # not even the query is embedded
    assert all("vector" not in (x.matched_by or []) for x in r.results)   # no cross-fingerprint read
    # WO-B01-S05-UAT-HF03-CLOSE-02 U01-a (PO-ordered contract change): a file first indexed in this process
    # is embedded under this process's key (no reuse of unprovable vectors); only the old vectors wait.
    env.manager.upload_file(env.ws, env.scope, "new.txt", ["항공권은 이코노미석이 원칙이다.".encode()])
    idx2.run_pending(limit=10)
    assert len(calls) == 1                                         # the new file's one chunk, nothing old
    with env.store.read() as conn:
        errs = {r[0]: r[1] for r in conn.execute("SELECT name, index_error FROM workspace_file WHERE workspace_id=?", (env.ws,))}
    assert errs["new.txt"] is None
    assert idx2.index_identity_status(env.ws)["state"] == "reindex_required"   # the old file still waits
    calls.clear()

    # ---- explicit reindex (existing API path) rebuilds once
    idx2.reindex(env.ws, env.scope)
    idx2.run_pending(limit=20)
    assert calls, "explicit reindex embeds"
    st = idx2.index_identity_status(env.ws)
    assert st["state"] == "active" and st["missing_vectors"] == 0 and st["reindex_reason"] is None
    r = ret2.search(env.ws, "숙박비 상한", mode=SearchMode.HYBRID, top_k=5)
    assert r.mode_effective is SearchMode.HYBRID and not r.degraded
    n = len(calls)
    idx2.run_pending(limit=10)
    assert idx2.backfill_vectors() == 0 and len(calls) == n             # nothing re-embedded again

    # ---- a second restart is blocked again (no loop); the predecessor index is kept, never auto-purged
    calls.clear()
    second_key = emb2.index_key
    emb3, idx3, _ = _restart(tmp_path, env, _profile(**UNKNOWN), monkeypatch, calls)
    assert idx3.index_identity_status(env.ws)["state"] == "reindex_required"
    assert idx3.backfill_vectors() == 0 and calls == []
    assert env.store.vector_keys(env.ws).get(second_key)


def test_known_revision_restart_reuses_the_index(tmp_path, monkeypatch):
    calls = []
    emb, settings = _gateway(tmp_path, _profile(model_revision=DIGEST), calls=calls)
    env = _env(tmp_path, emb, settings)
    key = emb.index_key
    calls.clear()
    emb2, idx2, ret2 = _restart(tmp_path, env, _profile(model_revision=DIGEST), monkeypatch, calls)
    st = idx2.index_identity_status(env.ws)
    assert st["index_key"] == key and st["state"] == "active" and st["reindex_reason"] is None
    assert idx2.backfill_vectors() == 0 and calls == []
    r = ret2.search(env.ws, "숙박비 상한", mode=SearchMode.HYBRID, top_k=5)
    assert r.mode_effective is SearchMode.HYBRID and not r.degraded and len(calls) == 1   # only the query


def test_a_new_workspace_after_restart_indexes_normally(tmp_path, monkeypatch):
    calls = []
    emb, settings = _gateway(tmp_path, _profile(**UNKNOWN), calls=calls)
    env = _env(tmp_path, emb, settings)
    calls.clear()
    emb2, idx2, _ = _restart(tmp_path, env, _profile(**UNKNOWN), monkeypatch, calls)
    ws2 = env.manager.create_workspace(env.scope, "fresh").workspace_id
    env.manager.upload_file(ws2, env.scope, "a.txt", ["새 문서의 내용이다.".encode()])
    idx2.run_pending(limit=10)
    assert calls and idx2.index_identity_status(ws2)["state"] == "active"
    assert idx2.index_identity_status(env.ws)["state"] == "reindex_required"   # the old one still waits
