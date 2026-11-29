"""R21 FIX-04: Knowledge API authentication and workspace/session isolation.

Every call is resolved from the caller identity (`resolve_caller_scope`), never from a body
field.  A workspace owned by someone else is a 403/404 answer, not an empty result set, and a
session attachment tenant is derived from the verified conversation so another conversation
cannot read it.
"""

from __future__ import annotations

import json
import os

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.session_attachments import attachment_tenant
from app.knowledge import api as knowledge_api
from app.knowledge.api import router as knowledge_router
from app.knowledge.contracts import (
    DocumentNamespace,
    FederatedSearchRequest,
    KnowledgeError,
    KnowledgeErrorCode,
    ProviderKind,
)
from app.knowledge.providers import AgtoolsProvider, SessionAttachmentProvider
from app.knowledge.service import DocumentKnowledgeService
from app.workspace.config import WorkspaceSettings
from app.workspace.embedding import LocalHashEmbeddingProvider
from app.workspace.ingest import ExtractionResult
from app.workspace.manager import WorkspaceManager
from app.workspace.runtime import WorkspaceRuntime, set_runtime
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
            SourceChunk(content=paragraph.strip(), token_count=estimate_tokens(paragraph),
                        page_number=index + 1, section=f"sec-{index + 1}",
                        offset_start=0, offset_end=len(paragraph))
            for index, paragraph in enumerate(text.split("\n\n"))
            if paragraph.strip()
        ]
        return ExtractionResult(chunks=chunks, parser_version="stub", chunking_version="stub", extraction_source="stub")


class Scope:
    def __init__(self, owner="owner_a", tenant="default_tenant", service="hd2ai-admin", authenticated=True):
        self.owner_id = owner
        self.tenant_id = tenant
        self.service_id = service
        self.authenticated = authenticated


@pytest.fixture()
def runtime(tmp_path):
    settings = WorkspaceSettings.for_testing(tmp_path)
    store = WorkspaceStore(settings.resolved_db_path())
    storage = WorkspaceStorage(settings.resolved_storage_root(), max_file_bytes=settings.max_file_bytes)
    manager = WorkspaceManager(store, storage, settings)
    embedder = LocalHashEmbeddingProvider(settings)
    from app.workspace.indexer import WorkspaceIndexer

    indexer = WorkspaceIndexer(manager, settings, ParagraphIngestor(), embedder=embedder)
    from app.workspace.citations import CitationService
    from app.workspace.context import ContextAssembler
    from app.workspace.retrieval import WorkspaceRetriever
    from app.workspace.tools import WorkspaceToolAdapter

    retriever = WorkspaceRetriever(store, settings, embedder)
    citations = CitationService(store)
    assembler = ContextAssembler(store, settings, retriever, citations)
    return WorkspaceRuntime(
        settings=settings, store=store, storage=storage, manager=manager, indexer=indexer,
        retriever=retriever, assembler=assembler, citations=citations, embedder=embedder,
        tools=WorkspaceToolAdapter(manager, retriever, assembler),
    )


def seed(runtime, scope, text="비밀 문서 본문입니다. 소유자만 볼 수 있습니다."):
    from app.workspace.contracts import WorkspaceWriteRequest

    workspace = runtime.manager.create_workspace(scope, "isolation")
    runtime.manager.write_file(
        workspace.workspace_id,
        scope,
        WorkspaceWriteRequest(path="notes/secret.md", content=text, mime_type="text/markdown", overwrite=True),
    )
    runtime.indexer.run_pending(limit=10)
    return workspace


# --------------------------------------------------------------------------- workspace


def test_foreign_workspace_search_is_refused_not_empty(runtime):
    owner_a = Scope("owner_a")
    owner_b = Scope("owner_b")
    workspace = seed(runtime, owner_a)
    service = DocumentKnowledgeService(
        runtime,
        agtools=AgtoolsProvider(base_url="http://agtools.test", transport=httpx.MockTransport(lambda r: httpx.Response(503))),
        attachments=SessionAttachmentProvider(base_url="http://agtools.test", transport=httpx.MockTransport(lambda r: httpx.Response(503))),
    )
    with pytest.raises(KnowledgeError) as excinfo:
        service.search(
            owner_b,
            FederatedSearchRequest(query="비밀", workspace_id=workspace.workspace_id,
                                   sources=[ProviderKind.WORKSPACE]),
        )
    assert excinfo.value.body.code in {KnowledgeErrorCode.PERMISSION_DENIED, KnowledgeErrorCode.DOCUMENT_NOT_FOUND}


def test_foreign_workspace_is_not_merged_away_when_other_sources_are_requested(runtime):
    owner_a, owner_b = Scope("owner_a"), Scope("owner_b")
    workspace = seed(runtime, owner_a)
    service = DocumentKnowledgeService(
        runtime,
        agtools=AgtoolsProvider(base_url="http://agtools.test", transport=httpx.MockTransport(lambda r: httpx.Response(503))),
        attachments=SessionAttachmentProvider(base_url="http://agtools.test", transport=httpx.MockTransport(lambda r: httpx.Response(503))),
    )
    response = service.search(
        owner_b,
        FederatedSearchRequest(query="비밀", workspace_id=workspace.workspace_id,
                               sources=[ProviderKind.WORKSPACE, ProviderKind.AGTOOLS]),
    )
    assert response.results == []
    assert any("workspace:permission_denied" in warning or "workspace:document_not_found" in warning
               for warning in response.warnings)
    assert "비밀" not in json.dumps(response.model_dump(mode="json"))


def test_foreign_workspace_read_is_refused(runtime):
    owner_a, owner_b = Scope("owner_a"), Scope("owner_b")
    workspace = seed(runtime, owner_a)
    listing = [row for row in runtime.store.list_files(workspace.workspace_id, recursive=True) if row["kind"] == "file"]
    service = DocumentKnowledgeService(
        runtime,
        agtools=AgtoolsProvider(base_url="http://agtools.test", transport=httpx.MockTransport(lambda r: httpx.Response(503))),
        attachments=SessionAttachmentProvider(base_url="http://agtools.test", transport=httpx.MockTransport(lambda r: httpx.Response(503))),
    )
    from app.knowledge.contracts import ReadRequest

    with pytest.raises(KnowledgeError):
        service.read(owner_b, ReadRequest(document_id=listing[0]["file_id"]), workspace_id=workspace.workspace_id)


def test_owner_reads_own_document(runtime):
    owner_a = Scope("owner_a")
    workspace = seed(runtime, owner_a)
    listing = [row for row in runtime.store.list_files(workspace.workspace_id, recursive=True) if row["kind"] == "file"]
    service = DocumentKnowledgeService(
        runtime,
        agtools=AgtoolsProvider(base_url="http://agtools.test", transport=httpx.MockTransport(lambda r: httpx.Response(503))),
        attachments=SessionAttachmentProvider(base_url="http://agtools.test", transport=httpx.MockTransport(lambda r: httpx.Response(503))),
    )
    from app.knowledge.contracts import ReadRequest

    response = service.read(owner_a, ReadRequest(document_id=listing[0]["file_id"]), workspace_id=workspace.workspace_id)
    assert response.document.namespace is DocumentNamespace.WORKSPACE


# --------------------------------------------------------------------------- session


def test_session_attachment_tenant_is_bound_to_owner_and_conversation(monkeypatch):
    monkeypatch.setenv("AGCORE_SESSION_ATTACHMENT_SERVICES", "hd2ai-admin")
    owner_a, owner_b = Scope("owner_a"), Scope("owner_b")
    provider = SessionAttachmentProvider(base_url="http://agtools.test")
    a1 = provider.tenant_for(owner_a, "conv-1")
    a2 = provider.tenant_for(owner_a, "conv-2")
    b1 = provider.tenant_for(owner_b, "conv-1")
    assert len({a1, a2, b1}) == 3
    assert a1.startswith("session-attachment-")


def test_session_search_uses_the_callers_tenant_only(monkeypatch):
    monkeypatch.setenv("AGCORE_SESSION_ATTACHMENT_SERVICES", "hd2ai-admin")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-tenant-id"))
        return httpx.Response(200, json={
            "contract_version": "dk/v1", "query": "x", "mode_requested": "keyword",
            "mode_effective": "keyword", "degraded": False, "results": [],
        })

    provider = SessionAttachmentProvider(base_url="http://agtools.test", transport=httpx.MockTransport(handler))
    provider.search_for_conversation(Scope("owner_b"), "conv-1", FederatedSearchRequest(
        query="x", conversation_id="conv-1", sources=[ProviderKind.SESSION_ATTACHMENT]))
    assert seen == [attachment_tenant(Scope("owner_b"), "conv-1")]
    assert seen[0] != attachment_tenant(Scope("owner_a"), "conv-1")


# --------------------------------------------------------------------------- API surface


@pytest.fixture()
def client(runtime):
    set_runtime(runtime)
    app = FastAPI()
    app.include_router(knowledge_router)
    knowledge_api._SERVICES.clear()
    os.environ["AGCORE_KNOWLEDGE_ENABLED"] = "true"
    os.environ["AGCORE_KNOWLEDGE_ALLOWED_SERVICES"] = "hd2ai-admin"
    try:
        yield lambda owner="owner_a", service="hd2ai-admin": TestClient(
            app, headers={"X-HD2Lab-User": owner, "X-HD2Lab-Service": service}
        )
    finally:
        os.environ.pop("AGCORE_KNOWLEDGE_ENABLED", None)
        os.environ.pop("AGCORE_KNOWLEDGE_ALLOWED_SERVICES", None)
        knowledge_api._SERVICES.clear()
        set_runtime(None)


def test_api_refuses_foreign_workspace_with_a_status(client, runtime):
    workspace = seed(runtime, Scope("owner_a"))
    intruder = client("owner_b")
    search = intruder.post("/api/v1/knowledge/search",
                           json={"query": "비밀", "workspace_id": workspace.workspace_id, "sources": ["workspace"]})
    assert search.status_code in (403, 404), search.text
    assert "비밀" not in search.text
    read = intruder.post("/api/v1/knowledge/read",
                         json={"document_id": "wf_missing", "workspace_id": workspace.workspace_id})
    assert read.status_code in (403, 404)


def test_api_requires_authentication_and_an_allowlisted_service(client, monkeypatch):
    from app import config as app_config

    # Production has no dev-local shortcut: a request without a verified identity is 401.
    monkeypatch.setattr(app_config.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(app_config.settings, "TRUSTED_PROXY_SECRET", "proxy-secret")
    anonymous = TestClient(client().app, client=("10.0.0.9", 1234))
    assert anonymous.get("/api/v1/knowledge/capabilities").status_code == 401
    monkeypatch.undo()
    other = client("owner_a", "universe")
    assert other.get("/api/v1/knowledge/capabilities").status_code == 403


def test_api_is_closed_when_the_feature_flag_is_off(client, runtime):
    os.environ["AGCORE_KNOWLEDGE_ENABLED"] = "false"
    runtime.settings.enabled = False
    response = client().get("/api/v1/knowledge/capabilities")
    assert response.status_code in (403, 503)
