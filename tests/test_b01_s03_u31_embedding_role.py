"""WO-B01-S03 U3.1 — AGCore embedding role encoding against the route's embedding profile.

Only parameters the profile declares are sent; the query template is applied exactly once; a
refused parameter is never stripped and retried."""
from __future__ import annotations

import json

import httpx
import pytest

from app.workspace.config import WorkspaceSettings
from app.workspace.embedding import EmbeddingUnavailable, GatewayEmbeddingProvider, apply_query_template

QWEN = "Instruct: Given a question, retrieve passages from the documents that answer it\nQuery:{query}"


def _provider(tmp_path, profile, *, status=200, settings_template=""):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embedding-profile"):
            return httpx.Response(404) if profile is None else httpx.Response(200, json=profile)
        body = json.loads(request.content)
        sent.append(body)
        if status != 200:
            return httpx.Response(status, json={"code": "unsupported_parameter"})
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [0.6, 0.8]} for i in range(len(body["input"]))],
                                         "dimension": 2})

    settings = WorkspaceSettings.for_testing(tmp_path, embedding_gateway_url="http://dta.test",
                                             embedding_gateway_route="provider-adapter",
                                             embedding_gateway_token="t", embedding_query_template=settings_template)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return GatewayEmbeddingProvider(settings, client=client, capability={}), sent


DTA_OLLAMA = {"available": True, "state": "granted", "profile_id": "qwen-embedding", "model": "qwen3-embedding:0.6b",
              "dimensions": 1024, "version": 3, "max_batch": None, "semantic": True,
              "capability_source": "dta_embedding_route", "input_types": [], "query_template": QWEN,
              "model_revision": "REVISION_UNKNOWN"}


def test_dta_ollama_route_sends_no_input_type_and_prefixes_query_once(tmp_path):
    emb, sent = _provider(tmp_path, DTA_OLLAMA)
    assert emb.available and emb.model_id == "qwen3-embedding:0.6b" and emb.dimension == 1024
    emb.embed_documents(["passage text"])
    emb.embed_query("what is it?")
    assert sent[0] == {"model": "qwen3-embedding:0.6b", "input": ["passage text"]}           # passage raw
    assert sent[1] == {"model": "qwen3-embedding:0.6b", "input": [QWEN.replace("{query}", "what is it?")]}
    assert all("input_type" not in b for b in sent)
    assert emb.profile_facts["model_revision"] == "REVISION_UNKNOWN"


def test_role_capable_profile_sends_input_type_and_no_template(tmp_path):
    prof = {**DTA_OLLAMA, "input_types": ["query", "passage"], "query_template": None}
    emb, sent = _provider(tmp_path, prof, settings_template=QWEN)   # a settings template must not be added on top
    emb.embed_documents(["p"])
    emb.embed_query("q")
    assert sent == [{"model": "qwen3-embedding:0.6b", "input": ["p"], "input_type": "passage"},
                    {"model": "qwen3-embedding:0.6b", "input": ["q"], "input_type": "query"}]


def test_gateway_profile_without_input_types_keeps_server_behaviour(tmp_path):
    gw = {"available": True, "state": "granted", "profile_id": "nano", "model": "ollama/qwen3-embedding:0.6b",
          "dimensions": 1024, "version": 2, "max_batch": 16, "semantic": True, "capability_source": "gateway_embedding_profile"}
    emb, sent = _provider(tmp_path, gw, settings_template=QWEN)
    emb.embed_query("q")
    emb.embed_documents(["p"])
    assert sent[0] == {"model": "ollama/qwen3-embedding:0.6b", "input": [QWEN.replace("{query}", "q")]}
    assert sent[1] == {"model": "ollama/qwen3-embedding:0.6b", "input": ["p"]}
    assert emb.batch_size <= 16


def test_template_is_never_applied_twice():
    once = apply_query_template(QWEN, "x")
    assert apply_query_template(QWEN, once) == once
    assert apply_query_template("", "x") == "x"
    assert apply_query_template("{query} {query}", "x") == "x"   # malformed template is ignored, not guessed


def test_refused_parameter_is_final_no_silent_retry(tmp_path):
    prof = {**DTA_OLLAMA, "input_types": ["query", "passage"], "query_template": None}
    emb, sent = _provider(tmp_path, prof, status=422)
    with pytest.raises(EmbeddingUnavailable, match="gateway_http_422"):
        emb.embed_query("q")
    assert len(sent) == 1 and sent[0]["input_type"] == "query"


def test_no_profile_and_no_capability_means_unavailable(tmp_path):
    emb, sent = _provider(tmp_path, None)
    assert not emb.available and sent == []
    emb2, _ = _provider(tmp_path, {"available": False, "state": "not_granted"})
    assert not emb2.available and emb2.unavailable_reason == "embedding_profile_not_granted"
