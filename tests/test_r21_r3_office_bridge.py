"""R21 FIX-06: the AGCore side of the R3 office capability contract.

R3's ``RuntimeOfficeAdapter`` speaks either the ``dk/v1`` knowledge body or the
``{"capability", "params"}`` envelope.  ``workspace.rag.search`` already lives at
``/api/v1/knowledge/search``; this file pins ``workspace.file.write`` at
``/api/v1/workspace/files`` and proves the ownership rules R3 relies on are not bypassed.
"""

from __future__ import annotations

import os

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.knowledge.r3_bridge import router as r3_router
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
        return ExtractionResult(
            chunks=[
                SourceChunk(content=part.strip(), token_count=estimate_tokens(part), page_number=index + 1,
                            section=f"sec-{index + 1}", offset_start=0, offset_end=len(part))
                for index, part in enumerate(text.split("\n\n")) if part.strip()
            ],
            parser_version="stub", chunking_version="stub", extraction_source="stub",
        )


class Scope:
    def __init__(self, owner="owner_a", service="agcore-test"):
        self.owner_id = owner
        self.tenant_id = "default_tenant"
        self.service_id = service
        self.authenticated = True


@pytest.fixture()
def runtime(tmp_path):
    settings = WorkspaceSettings.for_testing(tmp_path)
    store = WorkspaceStore(settings.resolved_db_path())
    storage = WorkspaceStorage(settings.resolved_storage_root(), max_file_bytes=settings.max_file_bytes)
    manager = WorkspaceManager(store, storage, settings)
    embedder = LocalHashEmbeddingProvider(settings)
    from app.workspace.indexer import WorkspaceIndexer
    from app.workspace.citations import CitationService
    from app.workspace.context import ContextAssembler
    from app.workspace.retrieval import WorkspaceRetriever
    from app.workspace.tools import WorkspaceToolAdapter

    indexer = WorkspaceIndexer(manager, settings, ParagraphIngestor(), embedder=embedder)
    retriever = WorkspaceRetriever(store, settings, embedder)
    citations = CitationService(store)
    assembler = ContextAssembler(store, settings, retriever, citations)
    rt = WorkspaceRuntime(
        settings=settings, store=store, storage=storage, manager=manager, indexer=indexer,
        retriever=retriever, assembler=assembler, citations=citations, embedder=embedder,
        tools=WorkspaceToolAdapter(manager, retriever, assembler),
    )
    set_runtime(rt)
    try:
        yield rt
    finally:
        set_runtime(None)


@pytest.fixture()
def client(runtime):
    app = FastAPI()
    app.include_router(r3_router)
    return lambda owner="owner_a", service="agcore-test": TestClient(
        app, headers={"X-HD2Lab-User": owner, "X-HD2Lab-Service": service}
    )


def workspace_for(runtime, owner="owner_a"):
    return runtime.manager.create_workspace(Scope(owner), "R3 office")


def test_manifest_names_both_workspace_capabilities(client, runtime):
    workspace_for(runtime)
    response = client().get("/api/v1/r3/office/capabilities")
    assert response.status_code == 200, response.text
    body = response.json()
    provided = {item["capability"]: item for item in body["capabilities"]}
    assert set(provided) == {"workspace.rag.search", "workspace.file.write"}
    assert provided["workspace.rag.search"]["contract"] == "dk/v1"
    assert provided["workspace.file.write"]["endpoint"] == "/api/v1/workspace/files"
    assert {item["capability"] for item in body["elsewhere"]} == {
        "office.xlsx.analyze", "office.docx.compare", "office.pptx.generate"
    }


def test_write_envelope_creates_and_refuses_overwrite(client, runtime):
    workspace = workspace_for(runtime)
    body = {"capability": "workspace.file.write", "params": {
        "workspace_id": workspace.workspace_id, "path": "out/report.md", "content": "# 보고서\n\n본문",
    }}
    created = client().post("/api/v1/workspace/files", json=body)
    assert created.status_code == 200, created.text
    payload = created.json()
    assert payload["capability"] == "workspace.file.write" and payload["ok"] is True
    assert payload["data"]["path"] == "out/report.md"
    assert payload["data"]["file"]["path"] == "/out/report.md"
    assert payload["data"]["revision"] == 1
    listing = runtime.store.list_files(workspace.workspace_id, recursive=True)
    assert any(row["name"] == "report.md" for row in listing if row["kind"] == "file")

    clash = client().post("/api/v1/workspace/files", json=body)
    assert clash.status_code == 409
    assert clash.json()["detail"]["code"] == "file_exists"

    body["params"]["overwrite"] = True
    again = client().post("/api/v1/workspace/files", json=body)
    assert again.status_code == 200 and again.json()["data"]["overwritten"] is True


def test_write_rejects_foreign_workspace_and_escaped_path(client, runtime):
    workspace = workspace_for(runtime, "owner_a")
    intruder = client("owner_b")
    foreign = intruder.post("/api/v1/workspace/files", json={
        "workspace_id": workspace.workspace_id, "path": "out/x.md", "content": "x",
    })
    assert foreign.status_code in (403, 404)
    escaped = client().post("/api/v1/workspace/files", json={
        "workspace_id": workspace.workspace_id, "path": "../escape.md", "content": "x",
    })
    assert escaped.status_code in (400, 422)


def test_unknown_capability_is_rejected(client, runtime):
    workspace = workspace_for(runtime)
    response = client().post("/api/v1/workspace/files", json={
        "capability": "office.pptx.generate", "params": {
            "workspace_id": workspace.workspace_id, "path": "out/x.md", "content": "x",
        },
    })
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "unknown_capability"


def test_r3_adapter_shaped_call_round_trips(client, runtime):
    """The exact body the R3 adapter sends (``office_adapter.RuntimeOfficeAdapter._call``)."""

    workspace = workspace_for(runtime)
    from app.knowledge.r3_bridge import CAPABILITIES

    transport_body = {"capability": "workspace.file.write", "params": {
        "workspace_id": workspace.workspace_id, "path": "out/deck-notes.md",
        "content": "slide 1", "overwrite": False,
    }}
    response = client().post(CAPABILITIES["workspace.file.write"]["endpoint"], json=transport_body)
    assert response.status_code == 200
    assert response.json()["data"]["workspace_id"] == workspace.workspace_id
