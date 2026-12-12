"""WO-B01-S03-HF01 WP-01 (AGCore side) + WP-02 retrieval policy separated from the index fingerprint."""
from __future__ import annotations

import json

from app.workspace import index_identity as ii
from app.workspace import retrieval_policy as rp
from app.workspace.contracts import SearchMode
from tests.test_b01_s03_u32_index_identity import TEMPLATE, _env, _gateway, _profile

NV = "nvidia/nemotron-3.5-embed-8b"


def _nv_profile(**over):
    p = _profile(model=NV, dimensions=8, profile_id="p-nv", model_config_id="custom/nv43ba082fdf81",
                 model_revision="REVISION_UNKNOWN", input_types=["query", "passage"], input_type_required=True,
                 query_template=None, capability_source="gateway_embedding_profile",
                 embedding_identity="gateway:custom/nv43ba082fdf81->nvidia/nemotron-3.5-embed-8b@integrate.api.nvidia.com")
    p.update(over)
    return p


# ---------------------------------------------------------------- WP-01 (AGCore consumer)
def test_required_role_without_declared_roles_fails_closed(tmp_path):
    emb, _ = _gateway(tmp_path, _nv_profile(input_types=[]))
    assert emb.available is False and emb.unavailable_reason == "embedding_input_type_contract"
    ok, _ = _gateway(tmp_path, _nv_profile())
    assert ok.available and ok.input_types == {"query", "passage"} and ok.query_template == ""


def test_gateway_model_identity_joins_the_fingerprint_but_dta_identity_does_not(tmp_path):
    a, s = _gateway(tmp_path, _nv_profile())
    b, _ = _gateway(tmp_path, _nv_profile(embedding_identity="gateway:custom/other->vendor/x@other.example"))
    da = ii.fingerprint_document(a, s)
    assert da["provider"]["endpoint_identity"].endswith("@integrate.api.nvidia.com")
    assert ii.fingerprint_sha(da) != ii.fingerprint_sha(ii.fingerprint_document(b, s))
    # a structured (DTA) identity is not folded in: existing Desktop keys are unchanged
    d1, s1 = _gateway(tmp_path, _profile())
    d2, _ = _gateway(tmp_path, _profile(embedding_identity={"model": "x", "normalization": "l2"}))
    assert ii.fingerprint_sha(ii.fingerprint_document(d1, s1)) == ii.fingerprint_sha(ii.fingerprint_document(d2, s1))


# ---------------------------------------------------------------- WP-02
def test_product_default_for_local_hash_and_the_nano_reference(tmp_path):
    emb, s = _gateway(tmp_path, _profile(dimensions=1024))
    doc = ii.fingerprint_document(emb, s)
    pol = rp.resolve(doc, s, semantic=True)
    assert pol["policy_id"] == "product-default" and pol["calibration_status"] == "product_default"
    assert (pol["min_term_coverage"], pol["min_similarity"]) == (s.search_evidence_min_coverage, s.search_evidence_min_similarity)
    assert rp.resolve(None, s, semantic=False)["calibration_status"] == "product_default"
    # the existing setting still drives the default policy (no behaviour change)
    s.search_evidence_min_similarity = 0.61
    assert rp.resolve(doc, s, semantic=True)["min_similarity"] == 0.61


def test_nvidia_candidate_is_listed_never_applied(tmp_path):
    emb, s = _gateway(tmp_path, _nv_profile(dimensions=4096))
    doc = ii.fingerprint_document(emb, s)
    pol = rp.resolve(doc, s, semantic=True)
    assert pol["calibration_status"] == "uncalibrated_for_index"           # stated, not hidden
    assert pol["min_similarity"] == s.search_evidence_min_similarity == 0.55  # 0.30 is NOT active
    assert pol["candidates"] == ["nemotron-3.5-embed-8b-diagnostic"]
    cand = rp.candidates_for(doc)
    assert cand[0]["min_similarity"] == 0.30 and cand[0]["status"] == "diagnostic_candidate"
    shipped = json.loads(rp.DEFAULT_FILE.read_text())
    assert [p["status"] for p in shipped["policies"]] == ["product_default", "diagnostic_candidate"]


def test_threshold_change_reuses_vectors_and_keeps_the_fingerprint(tmp_path, monkeypatch):
    calls = []
    emb, s = _gateway(tmp_path, _nv_profile(), calls=calls)
    env = _env(tmp_path, emb, s)
    key, sha = emb.index_key, emb.fingerprint
    before = sum(calls)
    first = env.retriever.search(env.ws, "숙박비 상한", mode=SearchMode.HYBRID, top_k=5)
    assert first.evidence["policy"]["calibration_status"] == "uncalibrated_for_index"
    # a calibrated policy for exactly this index identity (written by an operator after a calibration WO)
    binding = rp.index_binding(emb.fingerprint_doc)
    pfile = tmp_path / "policies.json"
    pfile.write_text(json.dumps({"schema": rp.SCHEMA, "policies": [
        {"policy_id": "nv-calibrated-test", "version": 2, "status": "calibrated", "min_term_coverage": 0.9,
         "min_similarity": -1.0, "binds_to": {k: binding[k] for k in ("model_id", "dimension", "query_input_type")},
         "evidence_ref": "test"}]}))
    monkeypatch.setenv("AGCORE_RETRIEVAL_POLICY_FILE", str(pfile))
    query_calls = sum(calls)
    second = env.retriever.search(env.ws, "숙박비 상한", mode=SearchMode.HYBRID, top_k=5)
    pol = second.evidence["policy"]
    assert pol["policy_id"] == "nv-calibrated-test" and pol["calibration_status"] == "calibrated"
    assert second.evidence["min_similarity"] == -1.0 and second.evidence["min_term_coverage"] == 0.9
    assert (emb.index_key, emb.fingerprint) == (key, sha)                 # the index identity did not move
    assert sum(calls) - query_calls <= 1                                  # only the query embedding, no re-index
    assert env.store.chunks_missing_vectors(env.ws, key, 100) == []       # every vector still under the same key
    assert env.indexer.index_identity_status(env.ws)["state"] == "active"


def test_candidate_binds_to_the_model_served_behind_a_gateway_profile():
    """Via the shared Gateway the index model id is the Gateway reference; the diagnostic candidate
    still binds to the provider model named in the profile's embedding identity (listed, not applied)."""
    from app.workspace.retrieval_policy import resolve
    from types import SimpleNamespace
    doc = {"provider": {"semantic": True, "model_id": "custom/nv43ba082fdf81", "dimension": 4096,
                        "endpoint_identity": "gateway:custom/nv43ba082fdf81->nvidia/nemotron-3.5-embed-8b@integrate.api.nvidia.com",
                        "model_revision": "REVISION_UNKNOWN"},
           "vector_space": {"query_input_type": "query", "query_prefix": None}, "unverified_epoch": "x"}
    s = SimpleNamespace(search_evidence_min_coverage=0.5, search_evidence_min_similarity=0.55)
    r = resolve(doc, s, semantic=True)
    assert r["candidates"] == ["nemotron-3.5-embed-8b-diagnostic"]
    assert r["calibration_status"] == "uncalibrated_for_index" and r["min_similarity"] == 0.55
    other = dict(doc, provider=dict(doc["provider"], endpoint_identity="gateway:custom/x->vendor/other@h"))
    assert resolve(other, s, semantic=True)["candidates"] == []
