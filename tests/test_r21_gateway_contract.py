"""WO-INT-01 Mandatory #5 — AGCore ↔ AI Gateway (AGPilot0010) contract agreement.

The Gateway is the single place that decides which model answers a request.  AGCore must
therefore never name an embedding or vision model itself; it reads the Gateway's
``knowledge_payload`` (``embedding_models``) and calls ``POST /internal/{route}/embeddings``
with the route's bearer token.

``tests/fixtures/gateway_knowledge_payload.json`` is **produced by the Gateway's own module**
(``AGPilot0010 f1d3b12 capabilities.build_snapshot()`` + ``knowledge_payload()``) with a four
model policy, so these tests fail if either side of the contract moves:

* the payload still carries ``embedding_models`` as a list of model ids (what AGCore reads);
* the embedding route, bearer authentication, request body, batch cap and both accepted
  response shapes are the ones the Gateway really serves;
* an auth/quota failure degrades with a visible reason and is never silently retried;
* vision stays Gateway/AGTools-owned — AGCore never invents a vision model.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import httpx
import pytest

from app.workspace.config import WorkspaceSettings
from app.workspace.embedding import (
    GATEWAY_MAX_BATCH,
    EmbeddingUnavailable,
    GatewayEmbeddingProvider,
    select_embedding_model,
)

FIXTURE = Path(__file__).parent / "fixtures" / "gateway_knowledge_payload.json"
ROUTE = "hd2ai-admin"
ROUTE_TOKEN = "route-token-abc"


@pytest.fixture(scope="module")
def contract() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _settings(tmp_path, capability: dict, **overrides) -> WorkspaceSettings:
    path = tmp_path / "gateway-capability.json"
    path.write_text(json.dumps(capability), encoding="utf-8")
    return WorkspaceSettings.for_testing(
        tmp_path,
        embedding_provider="gateway",
        embedding_gateway_url="http://gateway.test",
        embedding_gateway_route=ROUTE,
        embedding_gateway_token=ROUTE_TOKEN,
        embedding_capability_file=str(path),
        **overrides,
    )


def _vectors(dimension: int = 4, *, status: int = 200, shape: str = "embeddings"):
    def handler(request: httpx.Request) -> httpx.Response:
        if status != 200:
            return httpx.Response(status, json={"error": "not_allowed"})
        body = json.loads(request.content.decode("utf-8"))
        rows = []
        for index, _text in enumerate(body["input"]):
            vector = [0.0] * dimension
            vector[index % dimension] = 2.0
            vector[-1] = 1.0
            rows.append(vector)
        if shape == "data":
            # OpenAI-compatible answers may arrive out of order; ``index`` orders them.
            items = [{"index": i, "embedding": row} for i, row in enumerate(rows)][::-1]
            return httpx.Response(200, json={"data": items, "usage": {"total_tokens": 1}})
        return httpx.Response(200, json={"embeddings": rows, "dimensions": dimension})

    return handler


# --------------------------------------------------------------------------- capability


def test_the_gateway_payload_names_the_embedding_model_agcore_must_use(contract):
    payload = contract["knowledge_payload"]
    # The Gateway publishes the enabled embedding model ids; AGCore takes the first one.
    assert payload["embedding_models"] == ["nvidia/bge-m3"]
    assert select_embedding_model(payload) == ("nvidia/bge-m3", "gateway:embedding_models")
    # The full snapshot (``models[]`` with a capability list) is the other accepted shape.
    assert select_embedding_model(contract["snapshot"]) == ("nvidia/bge-m3", "gateway:models")


def test_agcore_never_falls_back_to_a_hard_coded_model(tmp_path, contract):
    assert select_embedding_model({}) == (None, "embedding_capability_absent")
    # A payload that names no embedding model leaves the provider visibly unavailable.
    settings = _settings(tmp_path, {"models": [{"id": "nvidia/qwen3-next", "capabilities": ["text"]}]})
    assert GatewayEmbeddingProvider(settings, capability={}).model_id == ""
    provider = GatewayEmbeddingProvider(
        settings, capability={"models": [{"id": "nvidia/qwen3-next", "capabilities": ["text"]}]}
    )
    assert provider.model_id == ""
    assert provider.available is False
    assert provider.unavailable_reason == "embedding_capability_absent"


def test_vision_is_gateway_owned_and_agcore_does_not_implement_it(contract):
    """Vision is delegated: the Gateway names the vision model for AGTools to call.

    AGCore only consumes the embedding half, so this pins the agreement without inventing a
    vision client that neither service asked for.
    """

    payload = contract["knowledge_payload"]
    assert payload["available"] is True
    assert payload["model"] == "ollama/llava"
    assert "vision" in {cap for item in payload["models"] if item["id"] == "ollama/llava"
                        for cap in item["capabilities"]}
    # AGCore's embedding selector ignores vision models entirely.
    assert select_embedding_model(payload)[0] == "nvidia/bge-m3"


# --------------------------------------------------------------------------- wire


def test_the_provider_speaks_the_gateway_embedding_route(tmp_path, contract):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({
            "method": request.method,
            "url": str(request.url),
            "authorization": request.headers.get("authorization"),
            "body": json.loads(request.content.decode("utf-8")),
        })
        return _vectors(4)(request)

    provider = GatewayEmbeddingProvider(
        _settings(tmp_path, contract["knowledge_payload"]),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert provider.available is True
    vectors = provider.embed_documents(["문서 정책", "임베딩 경로"])

    assert len(vectors) == 2
    call = seen[0]
    assert call["method"] == "POST"
    assert call["url"] == f"http://gateway.test/internal/{ROUTE}/embeddings"
    assert call["authorization"] == f"Bearer {ROUTE_TOKEN}"
    assert call["body"] == {"model": "nvidia/bge-m3", "input": ["문서 정책", "임베딩 경로"]}
    for vector in vectors:
        assert math.isclose(math.sqrt(sum(value * value for value in vector)), 1.0, rel_tol=1e-6)
    # The dimension the Gateway reported owns the index key.
    assert provider.dimension == 4
    assert provider.index_key == "nvidia/bge-m3:4"


def test_the_openai_shaped_gateway_answer_is_accepted_in_index_order(tmp_path, contract):
    provider = GatewayEmbeddingProvider(
        _settings(tmp_path, contract["knowledge_payload"]),
        client=httpx.Client(transport=httpx.MockTransport(_vectors(3, shape="data"))),
    )
    first, second = provider.embed_documents(["가", "나"])
    # Reversed ``data[]`` still comes back in request order (index 0 first).
    assert first[0] > second[0]


def test_a_batch_never_exceeds_the_gateway_limit(tmp_path, contract):
    batches: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        batches.append(len(body["input"]))
        return _vectors(4)(request)

    provider = GatewayEmbeddingProvider(
        _settings(tmp_path, contract["knowledge_payload"], embedding_batch_size=500),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    provider.embed_documents([f"문서 {index}" for index in range(GATEWAY_MAX_BATCH + 6)])
    assert max(batches) <= GATEWAY_MAX_BATCH
    assert sum(batches) == GATEWAY_MAX_BATCH + 6


def test_an_auth_failure_degrades_with_a_reason_and_is_not_retried(tmp_path, contract):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return _vectors(status=403)(request)

    provider = GatewayEmbeddingProvider(
        _settings(tmp_path, contract["knowledge_payload"]),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(EmbeddingUnavailable) as excinfo:
        provider.embed_query("질의")
    assert "gateway_http_403" in str(excinfo.value)
    assert len(calls) == 1

    limited = GatewayEmbeddingProvider(
        _settings(tmp_path, contract["knowledge_payload"]),
        client=httpx.Client(transport=httpx.MockTransport(_vectors(status=429))),
    )
    with pytest.raises(EmbeddingUnavailable) as limited_info:
        limited.embed_query("질의")
    assert "gateway_rate_limited" in str(limited_info.value)


def test_a_count_mismatch_is_an_error_not_a_short_vector_list(tmp_path, contract):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [[1.0, 0.0]], "dimensions": 2})

    provider = GatewayEmbeddingProvider(
        _settings(tmp_path, contract["knowledge_payload"]),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(EmbeddingUnavailable) as excinfo:
        provider.embed_documents(["가", "나"])
    assert "gateway_count_mismatch" in str(excinfo.value)
