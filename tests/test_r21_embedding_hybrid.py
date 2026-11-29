"""R21 FIX-01: the real Gateway embedding path and vector/lexical hybrid retrieval.

The Gateway decides the embedding model (`/internal/{route}/embeddings`); AGCore reads it
from the capability snapshot and never hard-codes a model.  When the Gateway cannot serve
the request, hybrid search degrades to keyword with an explicit reason instead of pretending
the vector side ran.
"""

from __future__ import annotations

import json
import math

import httpx
import pytest

from app.knowledge.service import DocumentKnowledgeService
from app.knowledge.providers import AgtoolsProvider, SessionAttachmentProvider
from app.knowledge.contracts import FederatedSearchRequest, ProviderKind
from app.workspace.config import WorkspaceSettings
from app.workspace.embedding import (
    GatewayEmbeddingProvider,
    LocalHashEmbeddingProvider,
    build_embedder,
    load_embedding_capability,
    select_embedding_model,
)
from app.workspace.indexer import WorkspaceIndexer
from app.workspace.ingest import ExtractionResult
from app.workspace.manager import WorkspaceManager
from app.workspace.runtime import WorkspaceRuntime
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore
from app.workspace.textutil import estimate_tokens


class ParagraphIngestor:
    def for_scope(self, tenant_id, owner_id):
        return self

    def supports(self, name, mime_type):
        return True

    def extract(self, name, mime_type, data):
        from app.workspace.chunking import SourceChunk

        text = data.decode("utf-8", errors="replace")
        chunks = [
            SourceChunk(
                content=paragraph,
                token_count=estimate_tokens(paragraph),
                page_number=index + 1,
                section=f"sec-{index + 1}",
                offset_start=0,
                offset_end=len(paragraph),
            )
            for index, paragraph in enumerate(p.strip() for p in text.split("\n\n"))
            if paragraph
        ]
        return ExtractionResult(chunks=chunks, parser_version="stub", chunking_version="stub", extraction_source="stub")


class Scope:
    tenant_id = "default_tenant"
    owner_id = "owner_a"
    service_id = "hd2ai-admin"
    authenticated = True


MODEL = "ollama/bge-m3"


def capability_file(tmp_path, models=(MODEL,), full_snapshot=False):
    path = tmp_path / "embedding-capability.json"
    if full_snapshot:
        payload = {
            "schema": 1,
            "available": True,
            "engine": "gateway",
            "models": [
                {"id": "nvidia/text-model", "capabilities": ["text"]},
                {"id": models[0], "capabilities": ["text", "embedding"]},
            ],
            "embedding_models": [],
        }
    else:
        payload = {"available": True, "engine": "gateway", "embedding_models": list(models)}
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def gateway_vectors(texts, dimension=4, fail=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/internal/hd2ai-admin/embeddings":
            return httpx.Response(404)
        assert request.headers.get("authorization") == "Bearer route-token"
        body = json.loads(request.content)
        assert body["model"] == MODEL
        if fail:
            return httpx.Response(fail, json={"code": "busy"})
        vectors = []
        for index, _text in enumerate(body["input"]):
            vector = [0.0] * dimension
            vector[index % dimension] = 3.0
            vector[-1] = 1.0
            vectors.append(vector)
        return httpx.Response(200, json={"model": MODEL, "embeddings": vectors, "dimensions": dimension})

    return handler


def gateway_settings(tmp_path, **overrides):
    settings = WorkspaceSettings.for_testing(
        tmp_path,
        embedding_provider="gateway",
        embedding_gateway_url="http://gateway.test",
        embedding_gateway_route="hd2ai-admin",
        embedding_gateway_token="route-token",
        embedding_capability_file=str(capability_file(tmp_path)),
        **overrides,
    )
    return settings


def runtime_for(tmp_path, settings, embedder):
    store = WorkspaceStore(settings.resolved_db_path())
    storage = WorkspaceStorage(settings.resolved_storage_root(), max_file_bytes=settings.max_file_bytes)
    manager = WorkspaceManager(store, storage, settings)
    indexer = WorkspaceIndexer(manager, settings, ParagraphIngestor(), embedder=embedder)
    from app.workspace.citations import CitationService
    from app.workspace.context import ContextAssembler
    from app.workspace.retrieval import WorkspaceRetriever
    from app.workspace.tools import WorkspaceToolAdapter

    retriever = WorkspaceRetriever(store, settings, embedder)
    citations = CitationService(store)
    assembler = ContextAssembler(store, settings, retriever, citations)
    return WorkspaceRuntime(
        settings=settings,
        store=store,
        storage=storage,
        manager=manager,
        indexer=indexer,
        retriever=retriever,
        assembler=assembler,
        citations=citations,
        embedder=embedder,
        tools=WorkspaceToolAdapter(manager, retriever, assembler),
    )


def seed_workspace(runtime, scope=None):
    from app.workspace.contracts import WorkspaceWriteRequest

    scope = scope or Scope()
    workspace = runtime.manager.create_workspace(scope, "R21 embedding")
    runtime.manager.write_file(
        workspace.workspace_id,
        scope,
        WorkspaceWriteRequest(
            path="notes/policy.md",
            content="# 문서 정책\n\n페이지 단위 인용과 표 보존 규칙을 설정한다.\n\n임베딩 경로는 게이트웨이가 결정한다.",
            mime_type="text/markdown",
            overwrite=True,
        ),
    )
    return workspace, scope


# --------------------------------------------------------------------------- capability


def test_capability_file_selects_the_gateway_embedding_model(tmp_path):
    assert select_embedding_model({"embedding_models": ["ollama/bge-m3"]}) == (MODEL, "gateway:embedding_models")
    full = json.loads(capability_file(tmp_path, full_snapshot=True).read_text())
    assert select_embedding_model(full) == (MODEL, "gateway:models")
    assert select_embedding_model({}) == (None, "embedding_capability_absent")


def test_gateway_provider_is_unavailable_without_endpoint_token_or_model(tmp_path):
    settings = WorkspaceSettings.for_testing(tmp_path, embedding_provider="gateway")
    provider = GatewayEmbeddingProvider(settings, capability={"embedding_models": [MODEL]})
    assert provider.available is False and provider.unavailable_reason == "gateway_url_not_configured"

    settings = WorkspaceSettings.for_testing(
        tmp_path,
        embedding_provider="gateway",
        embedding_gateway_url="http://gateway.test",
        embedding_gateway_token="",
    )
    provider = GatewayEmbeddingProvider(settings, capability={"embedding_models": [MODEL]})
    assert provider.available is False and provider.unavailable_reason == "gateway_token_not_configured"


def test_auto_mode_uses_gateway_capability_or_falls_back_to_local(tmp_path):
    configured = WorkspaceSettings.for_testing(
        tmp_path,
        embedding_provider="auto",
        embedding_gateway_url="http://gateway.test",
        embedding_gateway_token="route-token",
        embedding_capability_file=str(capability_file(tmp_path)),
    )
    assert isinstance(build_embedder(configured), GatewayEmbeddingProvider)
    # No capability file: nothing names a model, so the offline baseline is used explicitly.
    unconfigured = WorkspaceSettings.for_testing(
        tmp_path, embedding_provider="auto", embedding_gateway_url="http://gateway.test",
        embedding_gateway_token="route-token",
    )
    assert isinstance(build_embedder(unconfigured), LocalHashEmbeddingProvider)


# --------------------------------------------------------------------------- wire


def test_gateway_embeddings_are_requested_batched_and_normalised(tmp_path):
    settings = gateway_settings(tmp_path, embedding_batch_size=2)
    provider = GatewayEmbeddingProvider(
        settings, client=httpx.Client(transport=httpx.MockTransport(gateway_vectors([], dimension=4)))
    )
    assert provider.available and provider.index_key == f"{MODEL}:512"
    vectors = provider.embed_documents(["가", "나", "다"])
    assert len(vectors) == 3
    assert provider.dimension == 4 and provider.index_key == f"{MODEL}:4"
    for vector in vectors:
        assert math.isclose(math.sqrt(sum(value * value for value in vector)), 1.0, rel_tol=1e-6)


def test_gateway_rate_limit_is_not_retried_and_stays_visible(tmp_path):
    settings = gateway_settings(tmp_path)
    provider = GatewayEmbeddingProvider(
        settings, client=httpx.Client(transport=httpx.MockTransport(gateway_vectors([], fail=429)))
    )
    from app.workspace.embedding import EmbeddingUnavailable

    with pytest.raises(EmbeddingUnavailable) as excinfo:
        provider.embed_query("질의")
    assert "gateway_rate_limited" in str(excinfo.value)


# --------------------------------------------------------------------------- hybrid


def test_hybrid_search_fuses_vector_and_keyword_results(tmp_path):
    settings = WorkspaceSettings.for_testing(tmp_path, embedding_provider="local")
    embedder = LocalHashEmbeddingProvider(settings)
    runtime = runtime_for(tmp_path, settings, embedder)
    workspace, scope = seed_workspace(runtime)
    runtime.indexer.run_pending(limit=10)

    response = runtime.retriever.search(workspace.workspace_id, "페이지 단위 인용", mode="hybrid")
    assert response.mode_effective.value == "hybrid"
    assert response.degraded is False
    assert response.results
    top = response.results[0]
    assert top.vector_score is not None and top.keyword_score is not None
    assert set(top.matched_by) >= {"keyword", "vector"}


def test_gateway_embedding_failure_degrades_hybrid_to_keyword_with_reason(tmp_path):
    settings = gateway_settings(tmp_path)
    provider = GatewayEmbeddingProvider(
        settings, client=httpx.Client(transport=httpx.MockTransport(gateway_vectors([], dimension=4)))
    )
    runtime = runtime_for(tmp_path, settings, provider)
    workspace, scope = seed_workspace(runtime)
    # Index through the Gateway so the vector index exists under the model's real dimension,
    # then let the provider fail: the query embedding is what breaks, not the index.
    runtime.indexer.run_pending(limit=10)
    assert provider.dimension == 4
    provider._client = httpx.Client(transport=httpx.MockTransport(gateway_vectors([], fail=503)))

    response = runtime.retriever.search(workspace.workspace_id, "페이지 단위 인용", mode="hybrid")
    assert response.mode_effective.value == "keyword"
    assert response.degraded is True and response.degradation_reason == "embedding_failed"
    assert response.provider_status.embedding == "unavailable"
    assert response.results  # keyword still answers; nothing is silently empty


def test_knowledge_search_reports_the_degraded_embedding_path(tmp_path):
    settings = gateway_settings(tmp_path)
    provider = GatewayEmbeddingProvider(
        settings, client=httpx.Client(transport=httpx.MockTransport(gateway_vectors([], dimension=4)))
    )
    runtime = runtime_for(tmp_path, settings, provider)
    workspace, scope = seed_workspace(runtime)
    runtime.indexer.run_pending(limit=10)
    provider._client = httpx.Client(transport=httpx.MockTransport(gateway_vectors([], fail=429)))

    service = DocumentKnowledgeService(
        runtime,
        agtools=AgtoolsProvider(base_url="http://agtools.test", transport=httpx.MockTransport(lambda r: httpx.Response(503))),
        attachments=SessionAttachmentProvider(base_url="http://agtools.test", transport=httpx.MockTransport(lambda r: httpx.Response(503))),
    )
    response = service.search(
        scope,
        FederatedSearchRequest(
            query="페이지 단위 인용",
            workspace_id=workspace.workspace_id,
            sources=[ProviderKind.WORKSPACE],
        ),
    )
    assert response.results
    assert response.mode_effective.value == "keyword"
    assert response.degraded is True
    assert "embedding" in (response.degradation_reason or "") or response.provider_status.embedding == "unavailable"
