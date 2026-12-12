"""WO-B01-S03 U3.2 — embedding index fingerprint v1 with the PO C-3 guard.

Mandatory: full-fingerprint mismatch, truncated-key collision, unknown model revision,
profile/dimension drift, parser/chunking revision change. Plus: no reuse across fingerprints,
re-embedding (backfill), stale view, audited purge, legacy keys not adopted, no secrets."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest

from app.workspace import index_identity as ii
from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import SearchMode
from app.workspace.embedding import GatewayEmbeddingProvider, LocalHashEmbeddingProvider
from app.workspace.indexer import WorkspaceIndexer
from app.workspace.manager import WorkspaceManager
from app.workspace.retrieval import WorkspaceRetriever
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore
from tests.test_r2_workspace_retrieval import ParagraphIngestor, Scope

DIGEST = "ac6da0dfba84a81fdbfbaf330198c33cd77c4cdfc53e8bc50eb581914a15621d"
TEMPLATE = "Instruct: Given a question, retrieve passages from the documents that answer it\nQuery:{query}"


def _profile(**over):
    p = {"available": True, "state": "granted", "profile_id": "qwen-embedding", "model": "qwen3-embedding:0.6b",
         "dimensions": 8, "version": 3, "max_batch": 8, "semantic": True, "capability_source": "dta_embedding_route",
         "model_config_id": "qwen-embedding", "model_revision": DIGEST, "normalization": "l2",
         "distance_metric": "cosine", "input_types": [], "query_template": TEMPLATE, "dimension_source": "declared"}
    p.update(over)
    return p


def _gateway(tmp_path, profile, *, dim=8, calls=None, token="tok-SECRET-123"):
    calls = calls if calls is not None else []

    def handler(request):
        if request.url.path.endswith("/embedding-profile"):
            return httpx.Response(200, json=profile)
        body = json.loads(request.content)
        calls.append(len(body["input"]))
        vecs = [[b / 255.0 for b in hashlib.sha256(t.encode()).digest()[:dim]] for t in body["input"]]
        return httpx.Response(200, json={"data": [{"index": i, "embedding": v} for i, v in enumerate(vecs)], "dimension": dim})

    settings = WorkspaceSettings.for_testing(tmp_path, embedding_gateway_url="http://dta.test",
                                             embedding_gateway_route="provider-adapter", embedding_gateway_token=token)
    return GatewayEmbeddingProvider(settings, client=httpx.Client(transport=httpx.MockTransport(handler)), capability={}), settings


def _env(tmp_path, embedder, settings):
    store = WorkspaceStore(settings.resolved_db_path())
    storage = WorkspaceStorage(settings.resolved_storage_root(), max_file_bytes=settings.max_file_bytes)
    manager = WorkspaceManager(store, storage, settings)
    indexer = WorkspaceIndexer(manager, settings, ParagraphIngestor(), embedder=embedder)
    retriever = WorkspaceRetriever(store, settings, embedder)
    scope = Scope()
    ws = manager.create_workspace(scope, "u32").workspace_id
    manager.upload_file(ws, scope, "policy.txt", ["출장비 정산은 30일 이내에 한다.\n\n숙박비 상한은 1박 12만원이다.".encode()])
    indexer.run_pending(limit=10)
    return SimpleNamespace(store=store, manager=manager, indexer=indexer, retriever=retriever, ws=ws, scope=scope,
                           settings=settings)


def test_key_format_and_full_fingerprint_stored(tmp_path):
    emb, settings = _gateway(tmp_path, _profile())
    env = _env(tmp_path, emb, settings)
    sha = emb.fingerprint
    assert len(sha) == 64 and emb.index_key == f"qwen3-embedding:0.6b:8:fp-{sha[:16]}"
    row = env.store.index_identity(emb.index_key)
    assert row["fingerprint_sha256"] == sha and json.loads(row["canonical"]) == emb.fingerprint_doc
    assert "tok-SECRET-123" not in row["canonical"] and "dta.test" not in row["canonical"]
    st = env.indexer.index_identity_status(env.ws)
    assert st["state"] == "active" and st["missing_vectors"] == 0 and st["active_vectors"] == 2
    assert env.retriever.search(env.ws, "숙박비 상한", mode=SearchMode.VECTOR).total_matches > 0


def test_full_fingerprint_mismatch_is_a_different_index_never_reused(tmp_path):
    calls = []
    emb, settings = _gateway(tmp_path, _profile(), calls=calls)
    env = _env(tmp_path, emb, settings)
    first = emb.index_key
    # a template change alters the vector space -> different full fingerprint -> different key
    emb2, _ = _gateway(tmp_path, _profile(query_template=None), calls=calls)
    env.indexer.embedder = env.retriever.embedder = emb2
    ii.ensure_identity(emb2, settings, env.store)
    assert emb2.fingerprint != emb.fingerprint and emb2.index_key != first
    assert env.store.count_vectors(env.ws, emb2.index_key) == 0
    hybrid = env.retriever.search(env.ws, "숙박비 상한", mode=SearchMode.HYBRID)
    assert hybrid.degraded and hybrid.provider_status.embedding == "index_building"   # never the old vectors
    before = sum(calls)
    assert env.indexer.backfill_vectors(env.ws) == 2 and sum(calls) - before == 2       # re-embedding job
    st = env.indexer.index_identity_status(env.ws)
    assert st["state"] == "active" and st["stale"] == {first: 2}                       # old index kept as stale


def test_truncated_key_collision_fails_closed(tmp_path):
    emb, settings = _gateway(tmp_path, _profile())
    env = _env(tmp_path, emb, settings)
    # another identity forged onto the same truncated key
    other = dict(emb.fingerprint_doc, provider=dict(emb.fingerprint_doc["provider"], model_revision="other"))
    with pytest.raises(ii.IndexIdentityCollision):
        env.store.register_index_identity(emb.index_key, ii.fingerprint_sha(other), ii.canonical(other))
    # an embedder whose key collides becomes unavailable (never shares the vectors)
    emb3, _ = _gateway(tmp_path, _profile())
    real = ii.fingerprint_sha
    try:
        ii.fingerprint_sha = lambda doc: emb.fingerprint[:16] + "0" * 48  # same 16-hex prefix, different full SHA
        ii.ensure_identity(emb3, settings, env.store)
    finally:
        ii.fingerprint_sha = real
    assert emb3.available is False and emb3.unavailable_reason == "index_identity_collision"
    assert env.indexer.status(env.ws, env.scope).embedder.degraded_reason in ("index_identity_collision", None)


def test_unknown_revision_never_proves_identity_across_processes(tmp_path):
    emb, settings = _gateway(tmp_path, _profile(model_revision="REVISION_UNKNOWN"))
    env = _env(tmp_path, emb, settings)
    assert emb.fingerprint_doc["provider"]["model_revision"] == "REVISION_UNKNOWN"
    assert "unverified_epoch" in emb.fingerprint_doc
    persisted = emb.index_key
    # a restarted process (new epoch) must not adopt the persisted vectors
    old_epoch = ii._PROCESS_EPOCH
    try:
        ii._PROCESS_EPOCH = "restarted"
        emb2, _ = _gateway(tmp_path, _profile(model_revision="REVISION_UNKNOWN"))
        ii.ensure_identity(emb2, settings, env.store)
    finally:
        ii._PROCESS_EPOCH = old_epoch
    assert emb2.index_key != persisted
    # a declared revision is stable across processes
    d1, _ = _gateway(tmp_path, _profile())
    ii.ensure_identity(d1, settings, env.store)
    try:
        ii._PROCESS_EPOCH = "restarted"
        d2, _ = _gateway(tmp_path, _profile())
        ii.ensure_identity(d2, settings, env.store)
    finally:
        ii._PROCESS_EPOCH = old_epoch
    assert d1.index_key == d2.index_key and "unverified_epoch" not in d1.fingerprint_doc


def test_profile_and_dimension_drift_revalidate(tmp_path):
    emb, settings = _gateway(tmp_path, _profile(dimensions=None, dimension_source="unknown"), dim=8)
    env = _env(tmp_path, emb, settings)
    key8 = emb.index_key
    assert emb.dimension == 8 and ":8:fp-" in key8
    emb.dimension = 6                         # provider now reports another dimension
    assert ii.ensure_identity(emb, settings, env.store) != key8
    emb.dimension = 8
    assert ii.ensure_identity(emb, settings, env.store) == key8
    # registry generation alone (profile ``version``) is not a vector-space change ...
    emb.profile_facts = dict(emb.profile_facts, version=99)
    assert ii.ensure_identity(emb, settings, env.store) == key8
    # ... but another route model or another model revision is
    emb.profile_facts = dict(emb.profile_facts, model_config_id="other-embedding")
    assert ii.ensure_identity(emb, settings, env.store) != key8
    emb.profile_facts = dict(emb.profile_facts, model_config_id="qwen-embedding", model_revision="sha256-other")
    assert ii.ensure_identity(emb, settings, env.store) != key8


def test_parser_and_chunking_revision_change_the_fingerprint(tmp_path, monkeypatch):
    emb, settings = _gateway(tmp_path, _profile())
    base = ii.fingerprint_sha(ii.fingerprint_document(emb, settings))
    monkeypatch.setattr(ii, "CHUNKING_VERSION", "r2w-chunker-v2")
    assert ii.fingerprint_sha(ii.fingerprint_document(emb, settings)) != base
    monkeypatch.undo()
    monkeypatch.setattr(ii, "INGEST_PIPELINE_VERSION", "r2w-ingest-v2")
    assert ii.fingerprint_sha(ii.fingerprint_document(emb, settings)) != base
    monkeypatch.undo()
    settings.chunk_target_tokens = 512
    assert ii.fingerprint_sha(ii.fingerprint_document(emb, settings)) != base


def test_legacy_key_not_adopted_and_purge_is_explicit_and_audited(tmp_path):
    settings = WorkspaceSettings.for_testing(tmp_path)
    emb = LocalHashEmbeddingProvider(settings)
    env = _env(tmp_path, emb, settings)
    legacy = f"{emb.model_id}:{emb.dimension}"
    chunk = env.store.chunks_missing_vectors(env.ws, "nonexistent", 10)[0]
    env.store.upsert_vector(chunk["chunk_id"], env.ws, legacy, emb.dimension, b"\x00" * 4 * emb.dimension)
    st = env.indexer.index_identity_status(env.ws)
    assert st["index_key"] != legacy and st["stale"] == {legacy: 1}
    with pytest.raises(ValueError):
        env.indexer.purge_stale_index(env.ws, env.scope, st["index_key"], actor="po")
    out = env.indexer.purge_stale_index(env.ws, env.scope, legacy, actor="po")
    assert out["vectors"] == 1 and env.indexer.index_identity_status(env.ws)["stale"] == {}
    events = [e for e in env.store.list_events(env.ws, limit=500) if e["type"] == "index.stale_purged"]
    assert len(events) == 1 and json.loads(events[0]["payload"]) == out and out["actor"] == "po"


def test_index_status_exposes_identity(tmp_path):
    emb, settings = _gateway(tmp_path, _profile())
    env = _env(tmp_path, emb, settings)
    s = env.indexer.status(env.ws, env.scope).embedder
    assert s.index_key == emb.index_key and s.fingerprint_sha256 == emb.fingerprint
    assert s.model_revision == DIGEST and s.index_state == "active" and s.stale_vectors == 0
