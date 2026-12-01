"""WO-INT-01 — Unified Engine Final Integration (AGCore side).

The five R3 office capabilities have **two owners**, and the integration is only real when
every call reaches the service that owns it:

    AGCore   workspace.rag.search   POST /api/v1/knowledge/search      (dk/v1)
             workspace.file.write   POST /api/v1/workspace/files       (r3-office/v1)
    AGTools  office.xlsx.analyze    POST /api/v1/xlsx/analyze          (r3-office/v1)
             office.docx.compare    POST /api/v1/docx/compare
             office.pptx.generate   POST /api/v1/pptx/generate

What is exercised here, over HTTP and through the real adapter:

* AGCore's routes are the **real FastAPI routers** (``app.knowledge.api`` and
  ``app.knowledge.r3_bridge``) served through ``httpx.ASGITransport`` against a real
  ``WorkspaceRuntime`` — real ownership checks, real revisions, real ``dk/v1`` search.
* AGTools is served by a wire double that mirrors ``AGPilot0006 ec158fe
  app/api/v1/r3_office.py`` exactly (paths, ``{"capability","params"}`` envelope, capability
  echo, ``X-HD2Lab-*`` identity aliases, ownership from identity).  The AGTools repository
  owns the implementation-side proof (its own suite); this file proves the *contract* the
  AGCore adapter sends and reads.
* The workflow assertions cover the approval gate, evidence citation, the partial result and
  permission isolation (WO-INT-01 Mandatory #2/#6/#7).

Run:  /workspace/.venv-r2canvas/bin/python -m pytest tests/test_r3_int01_office_integration.py -v
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional

import httpx
import pytest
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.testclient import TestClient

from app.knowledge.api import router as knowledge_router
from app.knowledge.r3_bridge import router as r3_office_router
from app.workspace.config import WorkspaceSettings
from app.workspace.embedding import LocalHashEmbeddingProvider
from app.workspace.ingest import ExtractionResult
from app.workspace.manager import WorkspaceManager
from app.workspace.runtime import WorkspaceRuntime, set_runtime
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore
from app.workspace.textutil import estimate_tokens
from app.workflow.office_adapter import (
    CAPABILITY_SERVICE,
    OFFICE_CAPABILITIES,
    AdapterCallScope,
    OfficeAdapterError,
    OfficeAdapterUnavailable,
    RuntimeOfficeAdapter,
)
from app.api.workflow import WorkflowService

AGCORE_ROOT = "http://agcore.internal"
AGTOOLS_ROOT = "http://agtools.internal"

OWNER = "owner_a"
TENANT = "default_tenant"
SERVICE = "agcore"
#: The service the workflow REST API authenticates as (must be a registered service, and the
#: workspace store isolates by service).
API_SERVICE = "agcore-test"


# ======================================================================================
# AGCore: a real workspace runtime behind the real knowledge / r3-bridge routers
# ======================================================================================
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
                SourceChunk(content=part.strip(), token_count=estimate_tokens(part),
                            page_number=index + 1, section=f"sec-{index + 1}",
                            offset_start=0, offset_end=len(part))
                for index, part in enumerate(text.split("\n\n")) if part.strip()
            ],
            parser_version="stub", chunking_version="stub", extraction_source="stub",
        )


class Scope:
    def __init__(self, owner: str = OWNER, tenant: str = TENANT, service: str = SERVICE):
        self.owner_id = owner
        self.tenant_id = tenant
        self.service_id = service
        self.authenticated = True


def _build_workspace_runtime(tmp_path) -> WorkspaceRuntime:
    settings = WorkspaceSettings.for_testing(tmp_path, embedding_provider="local")
    store = WorkspaceStore(settings.resolved_db_path())
    storage = WorkspaceStorage(settings.resolved_storage_root(), max_file_bytes=settings.max_file_bytes)
    manager = WorkspaceManager(store, storage, settings)
    embedder = LocalHashEmbeddingProvider(settings)
    from app.workspace.citations import CitationService
    from app.workspace.context import ContextAssembler
    from app.workspace.indexer import WorkspaceIndexer
    from app.workspace.retrieval import WorkspaceRetriever
    from app.workspace.tools import WorkspaceToolAdapter

    indexer = WorkspaceIndexer(manager, settings, ParagraphIngestor(), embedder=embedder)
    retriever = WorkspaceRetriever(store, settings, embedder)
    citations = CitationService(store)
    assembler = ContextAssembler(store, settings, retriever, citations)
    return WorkspaceRuntime(
        settings=settings, store=store, storage=storage, manager=manager, indexer=indexer,
        retriever=retriever, assembler=assembler, citations=citations, embedder=embedder,
        tools=WorkspaceToolAdapter(manager, retriever, assembler),
    )


class AgCore:
    """A real AGCore HTTP surface (knowledge + r3 office bridge) over ASGI."""

    def __init__(self, tmp_path) -> None:
        self.runtime = _build_workspace_runtime(tmp_path)
        set_runtime(self.runtime)
        app = FastAPI()
        app.include_router(knowledge_router)
        app.include_router(r3_office_router)
        self.app = app
        self.requests: List[Dict[str, Any]] = []
        self._workspace_service: Dict[str, tuple] = {}

    def workspace(self, owner: str = OWNER, service: str = SERVICE) -> str:
        """Create a real managed workspace owned by ``owner`` for ``service``.

        Workspaces are isolated per service (``settings.service_isolation``), so the service
        here is the one the calling API will authenticate as.
        """
        workspace_id = self.runtime.manager.create_workspace(
            Scope(owner=owner, service=service), "WO-INT-01",
        ).workspace_id
        self._workspace_service[workspace_id] = (owner, service)
        return workspace_id

    def seed(self, workspace_id: str, path: str, content: str) -> None:
        from app.workspace.contracts import WorkspaceWriteRequest

        owner, service = self._workspace_service[workspace_id]
        self.runtime.manager.write_file(
            workspace_id, Scope(owner=owner, service=service),
            WorkspaceWriteRequest(path=path, content=content, overwrite=True),
        )
        self.runtime.indexer.run_pending(limit=50)

    async def transport(self, method, url, headers, payload, timeout):
        self.requests.append({"method": method, "url": url, "headers": headers, "payload": payload})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app)) as client:
            response = await client.request(method, url, headers=headers,
                                            json=payload if method != "GET" else None)
        try:
            body = response.json()
        except ValueError:  # pragma: no cover - the routes always answer JSON
            body = {}
        return response.status_code, body

    def calls_to(self, suffix: str) -> List[Dict[str, Any]]:
        return [call for call in self.requests if call["url"].endswith(suffix)]


# ======================================================================================
# AGTools: the r3-office/v1 wire contract of AGPilot0006 `ec158fe`
# ======================================================================================
class AgTools:
    """Wire double for ``AGPilot0006 ec158fe app/api/v1/r3_office.py``.

    Only the transport (storage, parsers) is simulated: the route paths, the
    ``{"capability","params"}`` request shape, the ``{"capability","ok","data"}`` answer, the
    ``X-HD2Lab-User``/``X-HD2Lab-Tenant`` identity aliases, ownership-from-identity and the
    manifest are the ones the AGTools router publishes.
    """

    PROVIDED = {
        "office.xlsx.analyze": "/api/v1/xlsx/analyze",
        "office.docx.compare": "/api/v1/docx/compare",
        "office.pptx.generate": "/api/v1/pptx/generate",
    }

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.tables: Dict[str, List[Dict[str, Any]]] = {
            "tbl_001": [{"team": "alpha", "reviews": 12}, {"team": "beta", "reviews": 7}],
        }
        self.lines: Dict[str, List[str]] = {
            "doc_a": ["alpha policy", "beta process"],
            "doc_b": ["alpha policy", "gamma process"],
        }
        self.owners: Dict[str, str] = {key: OWNER for key in ("tbl_001", "doc_a", "doc_b")}
        self.uploaded: Dict[str, Dict[str, Any]] = {}
        self.fail: Optional[int] = None
        self.app = self._app()

    # -- helpers -----------------------------------------------------------------------
    @staticmethod
    def _envelope(capability: str, data: Dict[str, Any]) -> Dict[str, Any]:
        return {"capability": capability, "ok": True, "adapter": "runtime", "untrusted": True, "data": data}

    @staticmethod
    def _caller(user: Optional[str], tenant: Optional[str]) -> str:
        if not user or not tenant:
            raise HTTPException(status_code=401, detail={"code": "authentication_required"})
        return user

    def _params(self, payload: Any, capability: str) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail={"code": "invalid_request"})
        echoed = payload.get("capability")
        if echoed is not None and echoed != capability:
            raise HTTPException(status_code=422, detail={"code": "unknown_capability", "message": str(echoed)})
        params = payload.get("params")
        return dict(params) if isinstance(params, dict) else dict(payload)

    def _owned(self, document_id: str, user: str) -> None:
        owner = self.owners.get(document_id)
        if owner is None or owner != user:
            # Ownership is never taken from the body; a foreign document is "not found".
            raise HTTPException(status_code=404, detail={"code": "document_not_found", "message": document_id})

    # -- app ---------------------------------------------------------------------------
    def _app(self) -> FastAPI:
        app = FastAPI()

        @app.middleware("http")
        async def _record(request: Request, call_next):
            body = await request.body()
            self.requests.append({
                "method": request.method,
                "url": str(request.url).replace(str(request.base_url).rstrip("/"), AGTOOLS_ROOT),
                "headers": dict(request.headers),
                "payload": json.loads(body) if body else None,
            })
            if self.fail is not None:
                from fastapi.responses import JSONResponse

                return JSONResponse({"detail": {"code": "upstream_unavailable"}}, status_code=self.fail)
            return await call_next(request)

        @app.get("/api/v1/r3/office/capabilities")
        def capabilities(
            x_hd2lab_user: Optional[str] = Header(None, alias="X-HD2Lab-User"),
            x_hd2lab_tenant: Optional[str] = Header(None, alias="X-HD2Lab-Tenant"),
        ):
            self._caller(x_hd2lab_user, x_hd2lab_tenant)
            return {
                "contract": "r3-office/v1",
                "service": "agtools",
                "capabilities": [
                    {"capability": name, "status": "provided", "method": "POST", "endpoint": path,
                     "contract": "r3-office/v1"}
                    for name, path in self.PROVIDED.items()
                ],
                "elsewhere": [
                    {"capability": "workspace.rag.search", "service": "agcore"},
                    {"capability": "workspace.file.write", "service": "agcore"},
                ],
            }

        @app.post("/api/v1/xlsx/analyze")
        def xlsx_analyze(
            payload: Dict[str, Any],
            x_hd2lab_user: Optional[str] = Header(None, alias="X-HD2Lab-User"),
            x_hd2lab_tenant: Optional[str] = Header(None, alias="X-HD2Lab-Tenant"),
        ):
            user = self._caller(x_hd2lab_user, x_hd2lab_tenant)
            params = self._params(payload, "office.xlsx.analyze")
            file_ref = str(params.get("file_ref") or "")
            self._owned(file_ref, user)
            rows = self.tables[file_ref]
            columns: List[str] = []
            for row in rows:
                for key in row:
                    if key not in columns:
                        columns.append(key)
            stats: Dict[str, Dict[str, float]] = {}
            for column in columns:
                values = [float(row[column]) for row in rows if isinstance(row.get(column), (int, float))]
                if values:
                    stats[column] = {
                        "count": len(values), "sum": round(sum(values), 6),
                        "avg": round(sum(values) / len(values), 6), "min": min(values), "max": max(values),
                    }
            return self._envelope("office.xlsx.analyze", {
                "sheet": params.get("sheet") or "Sheet1", "row_count": len(rows), "columns": columns,
                "operations": list(params.get("operations") or ["summary"]), "stats": stats, "empty": not rows,
            })

        @app.post("/api/v1/docx/compare")
        def docx_compare(
            payload: Dict[str, Any],
            x_hd2lab_user: Optional[str] = Header(None, alias="X-HD2Lab-User"),
            x_hd2lab_tenant: Optional[str] = Header(None, alias="X-HD2Lab-Tenant"),
        ):
            user = self._caller(x_hd2lab_user, x_hd2lab_tenant)
            params = self._params(payload, "office.docx.compare")
            base_ref, target_ref = str(params.get("base_ref") or ""), str(params.get("target_ref") or "")
            self._owned(base_ref, user)
            self._owned(target_ref, user)
            base, target = set(self.lines[base_ref]), set(self.lines[target_ref])
            added = [line for line in self.lines[target_ref] if line not in base]
            removed = [line for line in self.lines[base_ref] if line not in target]
            union = base | target
            return self._envelope("office.docx.compare", {
                "base_ref": base_ref, "target_ref": target_ref,
                "granularity": params.get("granularity") or "paragraph",
                "added": added, "removed": removed, "added_count": len(added),
                "removed_count": len(removed), "changed": bool(added or removed),
                "similarity": round(len(base & target) / len(union), 4) if union else 1.0,
            })

        @app.post("/api/v1/pptx/generate")
        def pptx_generate(
            payload: Dict[str, Any],
            x_hd2lab_user: Optional[str] = Header(None, alias="X-HD2Lab-User"),
            x_hd2lab_tenant: Optional[str] = Header(None, alias="X-HD2Lab-Tenant"),
        ):
            user = self._caller(x_hd2lab_user, x_hd2lab_tenant)
            params = self._params(payload, "office.pptx.generate")
            title = str(params.get("title") or "").strip()
            if not title:
                raise HTTPException(status_code=422, detail={"code": "missing_parameter", "message": "title"})
            slides = params.get("slides") or []
            if not isinstance(slides, list):
                raise HTTPException(status_code=422, detail={"code": "invalid_request", "message": "slides"})
            document_id = f"ppt_{len(self.uploaded) + 1}"
            blob = json.dumps({"title": title, "slides": slides}, sort_keys=True, ensure_ascii=False)
            digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()
            self.uploaded[document_id] = {"title": title, "slides": slides, "owner": user}
            self.owners[document_id] = user
            return self._envelope("office.pptx.generate", {
                "document_id": document_id, "name": f"{title[:60]}.pptx", "revision": 1,
                "slide_count": len(slides), "title": title, "checksum": f"sha256:{digest}",
                "created": True, "warnings": [],
            })

        return app

    def transport(self):
        async def _send(method, url, headers, payload, timeout):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app)) as client:
                response = await client.request(
                    method, url, headers=headers, json=payload if method != "GET" else None,
                )
            try:
                body = response.json()
            except ValueError:
                body = {}
            return response.status_code, body

        return _send

    def calls_to(self, suffix: str) -> List[Dict[str, Any]]:
        return [call for call in self.requests if call["url"].endswith(suffix)]


# ======================================================================================
# fixtures
# ======================================================================================
@pytest.fixture()
def agcore(tmp_path, monkeypatch):
    monkeypatch.setenv("AGCORE_KNOWLEDGE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    server = AgCore(tmp_path)
    try:
        yield server
    finally:
        set_runtime(None)


@pytest.fixture()
def agtools() -> AgTools:
    return AgTools()


def _adapter(agcore: AgCore, agtools: AgTools, **overrides: Any) -> RuntimeOfficeAdapter:
    async def transport(method, url, headers, payload, timeout):
        if url.startswith(AGCORE_ROOT):
            return await agcore.transport(method, url, headers, payload, timeout)
        if url.startswith(AGTOOLS_ROOT):
            return await agtools.transport()(method, url, headers, payload, timeout)
        raise AssertionError(f"unrouted {method} {url}")

    options: Dict[str, Any] = {
        "service_roots": {"agcore": AGCORE_ROOT, "agtools": AGTOOLS_ROOT},
        "transport": transport,
        "workspace_enabled": lambda _service: True,
    }
    options.update(overrides)
    return RuntimeOfficeAdapter(None, **options)


def _scope(**overrides: Any) -> AdapterCallScope:
    values = {
        "tenant_id": TENANT, "owner_id": OWNER, "service_id": SERVICE,
        "workspace_id": None, "conversation_id": "conv-int01",
    }
    values.update(overrides)
    return AdapterCallScope(**values)


# ======================================================================================
# Mandatory #2 — routing: one root per owning service
# ======================================================================================
class TestServiceRouting:
    def test_every_capability_is_routed_to_the_service_that_owns_it(self, agcore, agtools):
        adapter = _adapter(agcore, agtools)
        report = adapter.service_root_report()
        assert report["mode"] == "service_roots"
        assert set(report["services"]) == {"agcore", "agtools"}
        for capability, entry in adapter.availability_report().items():
            assert entry["status"] == "available", capability
            assert entry["service"] == CAPABILITY_SERVICE[capability]
            root = AGCORE_ROOT if entry["service"] == "agcore" else AGTOOLS_ROOT
            assert report["capabilities"][capability]["root"] == root
        assert report["capabilities"]["office.xlsx.analyze"]["endpoint"] == "/api/v1/xlsx/analyze"
        assert report["capabilities"]["workspace.file.write"]["endpoint"] == "/api/v1/workspace/files"

    def test_a_missing_owner_root_is_unavailable_and_never_cross_routed(self, agcore, agtools):
        adapter = _adapter(agcore, agtools, service_roots={"agcore": AGCORE_ROOT})
        for capability in ("office.xlsx.analyze", "office.docx.compare", "office.pptx.generate"):
            availability = adapter.availability(capability)
            assert availability.status == "unavailable"
            assert availability.detail == "service_root_not_configured:agtools"
            with pytest.raises(OfficeAdapterUnavailable):
                import asyncio

                asyncio.run(adapter.invoke(capability, {"file_ref": "tbl_001"}, call_scope=_scope()))
        # Nothing was sent to the AGCore root for an AGTools capability.
        assert agcore.calls_to("/api/v1/xlsx/analyze") == []
        # The AGCore half stays available.
        assert adapter.availability("workspace.file.write").status == "available"

    def test_a_service_may_not_claim_the_other_service_capability(self, agcore, agtools):
        """Discovery is fail-closed: a root advertising the other half is ignored."""
        import asyncio

        async def transport(method, url, headers, payload, timeout):
            if "r3/office/capabilities" in url:
                return 200, {
                    "contract": "r3-office/v1", "service": "agcore",
                    "capabilities": [
                        {"capability": "workspace.rag.search", "status": "provided"},
                        {"capability": "workspace.file.write", "status": "provided"},
                        # AGCore does not own this; it must be ignored.
                        {"capability": "office.pptx.generate", "status": "provided"},
                    ],
                    "elsewhere": [],
                }
            return 404, {}

        adapter = _adapter(agcore, agtools, transport=transport, service_roots={"agcore": AGCORE_ROOT})
        report = asyncio.run(adapter.discover_capabilities(call_scope=_scope()))
        assert report["services"]["agcore"]["accepted"] == ["workspace.file.write", "workspace.rag.search"]
        assert report["services"]["agcore"]["ignored"] == ["office.pptx.generate"]
        assert report["provided"] == ["workspace.file.write", "workspace.rag.search"]

        applied = asyncio.run(adapter.refresh_capabilities(call_scope=_scope()))
        assert applied["applied"] == ["workspace.file.write", "workspace.rag.search"]
        assert adapter.availability("office.pptx.generate").status == "unavailable"

    def test_discovery_confirms_the_real_manifests(self, agcore, agtools):
        import asyncio

        adapter = _adapter(agcore, agtools)
        report = asyncio.run(adapter.discover_capabilities(call_scope=_scope()))
        assert report["errors"] == {}
        assert report["services"]["agtools"]["accepted"] == sorted(
            ("office.xlsx.analyze", "office.docx.compare", "office.pptx.generate")
        )
        assert report["services"]["agcore"]["accepted"] == sorted(
            ("workspace.rag.search", "workspace.file.write")
        )
        assert sorted(report["provided"]) == sorted(OFFICE_CAPABILITIES)
        assert {item for item in report["elsewhere"]} >= {"workspace.rag.search", "workspace.file.write"}


# ======================================================================================
# Mandatory #2/#6 — the AGCore-owned half really runs on AGCore's own routes
# ======================================================================================
class TestAgCoreRoutes:
    @pytest.mark.asyncio
    async def test_workspace_write_lands_in_a_real_workspace_revision(self, agcore, agtools):
        workspace_id = agcore.workspace()
        adapter = _adapter(agcore, agtools)
        result = await adapter.invoke(
            "workspace.file.write",
            {"workspace_id": workspace_id, "path": "reports/int01.md",
             "content": "# WO-INT-01\n\n통합 결과", "overwrite": False},
            call_scope=_scope(workspace_id=workspace_id),
        )
        assert result.data["path"] == "reports/int01.md"
        assert result.data["revision"] == 1
        assert result.data["created"] is True
        calls = agcore.calls_to("/api/v1/workspace/files")
        assert len(calls) == 1 and calls[0]["url"].startswith(AGCORE_ROOT)
        assert calls[0]["payload"]["capability"] == "workspace.file.write"

        # The file is in the workspace store (the route wrote it, not the adapter).
        listing = agcore.runtime.store.list_files(workspace_id, recursive=True)
        assert any(row["name"] == "int01.md" for row in listing if row["kind"] == "file")

        # A second write without overwrite is refused by the route's own contract.
        with pytest.raises(OfficeAdapterError) as excinfo:
            await adapter.invoke(
                "workspace.file.write",
                {"workspace_id": workspace_id, "path": "reports/int01.md", "content": "x"},
                call_scope=_scope(workspace_id=workspace_id),
            )
        assert excinfo.value.code == "upstream_rejected"

    @pytest.mark.asyncio
    async def test_search_returns_the_real_dk_v1_hit_with_a_body(self, agcore, agtools):
        workspace_id = agcore.workspace()
        agcore.seed(workspace_id, "policies/leave.md",
                    "# 휴가 정책\n\n연차는 15일이며 이월은 5일까지 가능하다.\n\n임베딩 경로는 게이트웨이가 결정한다.")
        adapter = _adapter(agcore, agtools)
        result = await adapter.invoke(
            "workspace.rag.search",
            {"workspace_id": workspace_id, "query": "연차 이월", "limit": 5},
            call_scope=_scope(workspace_id=workspace_id),
        )
        hit = result.data["hits"][0]
        assert result.data["contract_version"] == "dk/v1"
        assert hit["snippet"], "a real dk/v1 hit carries its excerpt"
        assert hit["document_id"] and hit["revision"] == 1
        assert hit["snippet"] in (
            "연차는 15일이며 이월은 5일까지 가능하다.", "임베딩 경로는 게이트웨이가 결정한다.",
            "# 휴가 정책",
        )
        calls = agcore.calls_to("/api/v1/knowledge/search")
        assert len(calls) == 1
        # dk/v1 body, not an R3 envelope.
        assert "capability" not in calls[0]["payload"]
        assert calls[0]["payload"]["workspace_id"] == workspace_id
        assert calls[0]["headers"]["X-HD2Lab-User"] == OWNER
        assert calls[0]["headers"]["X-HD2Lab-Tenant"] == TENANT

    @pytest.mark.asyncio
    async def test_a_foreign_workspace_is_refused_by_the_adapter_and_by_the_route(self, agcore, agtools):
        mine = agcore.workspace(OWNER)
        theirs = agcore.workspace("owner_b")
        adapter = _adapter(agcore, agtools)
        # The adapter refuses a workspace that is not the verified attribution of the run.
        with pytest.raises(OfficeAdapterError) as excinfo:
            await adapter.invoke(
                "workspace.file.write",
                {"workspace_id": theirs, "path": "x.md", "content": "x"},
                call_scope=_scope(workspace_id=mine),
            )
        assert excinfo.value.code == "workspace_scope_mismatch"
        # Even without the adapter check the real route refuses the foreign workspace.
        with pytest.raises(OfficeAdapterError):
            await adapter.invoke(
                "workspace.file.write",
                {"workspace_id": theirs, "path": "x.md", "content": "x"},
                call_scope=_scope(),
            )
        assert agcore.calls_to("/api/v1/workspace/files") == [] or all(
            call["payload"]["params"]["workspace_id"] != mine
            for call in agcore.calls_to("/api/v1/workspace/files")
        )


# ======================================================================================
# Mandatory #2/#6/#7 — the full Office workflow: approval, citations, partial, isolation
# ======================================================================================
class _Resolver:
    """Server-side attribution double that knows the real workspace of this test."""

    def __init__(self, workspace_id: str) -> None:
        self.workspace_id = workspace_id

    def resolve(self, scope, *, conversation_id=None, workspace_id=None):
        from app.workflow.scope import ScopeEvidence
        from app.workflow.safety import ScopeViolation

        if workspace_id and workspace_id != self.workspace_id:
            raise ScopeViolation("workspace_not_accessible", detail=str(workspace_id))
        return ScopeEvidence(
            identity_source="stub", conversation_bound=True, workspace_verified=True,
            conversation_id=conversation_id, workspace_id=self.workspace_id,
        )


def _workflow_client(workspace_id: str, adapter: RuntimeOfficeAdapter):
    from app.api.agent import router as agent_router
    from app.api.workflow import router as workflow_router
    from app.api.workflow import set_workflow_service
    from app.workflow.scope import ExecutionScopeAuthority
    from app.workflow import WorkflowRuntime
    from app.workflow.checkpoint import WorkflowCheckpointStore
    from app.workflow.scope import WorkspaceToolPolicy
    from tests.test_r3_fix01_hardening import build_workflow_stack

    stack = build_workflow_stack(office_adapter=adapter)
    runtime = WorkflowRuntime(
        registry=stack.registry,
        mcp=stack.mcp,
        office=adapter,
        approvals=stack.safety["approvals"],
        ledger=stack.safety["idempotency"],
        execution_ledger=stack.safety["execution_ledger"],
        run_guard=stack.safety["run_guard"],
        store=WorkflowCheckpointStore(backend="memory"),
        workspace_policy=WorkspaceToolPolicy(
            workspace_enabled=lambda _service: True, verifier=lambda _context: None,
        ),
    )
    service = WorkflowService(
        runtime=runtime, office=adapter,
        scope_authority=ExecutionScopeAuthority(_Resolver(workspace_id)),
    )
    set_workflow_service(service)
    app = FastAPI()
    app.include_router(workflow_router, prefix="/api/v1")
    app.include_router(agent_router, prefix="/api/v1")
    client = TestClient(app, headers={
        "X-HD2Lab-User": OWNER, "X-HD2Lab-Tenant": TENANT,
    })
    client._int01_service = service  # type: ignore[attr-defined]
    return client, runtime


def _workflow_body(workspace_id: str, *, declare_extra: bool = False) -> Dict[str, Any]:
    sources = [{"kind": "workspace_file", "title": "leave.md", "status": "available", "reason": None}]
    if declare_extra:
        sources.append({"kind": "workspace_file", "id": "missing_doc", "title": "없는문서.md",
                        "status": "available", "reason": None})
    return {
        "query": "휴가 정책 분석 보고서",
        "execution_mode": "workflow",
        "capabilities": [
            "workspace.rag.search", "office.xlsx.analyze", "office.docx.compare",
            "office.pptx.generate", "workspace.file.write",
        ],
        "context": {"workspace_id": workspace_id, "sources": sources},
        "replan_on_failure": False,
        "plan_steps": [
            {"step_id": "s1", "capability": "workspace.rag.search", "output_key": "research",
             "input_bindings": {"workspace_id": "$scope.workspace_id", "query": "$request.query"}},
            {"step_id": "s2", "capability": "office.xlsx.analyze", "output_key": "table",
             "depends_on": ["s1"], "input_bindings": {"file_ref": "tbl_001"}},
            {"step_id": "s3", "capability": "office.docx.compare", "output_key": "diff",
             "depends_on": ["s2"], "input_bindings": {"base_ref": "doc_a", "target_ref": "doc_b"}},
            {"step_id": "s4", "capability": "office.pptx.generate", "output_key": "deck",
             "depends_on": ["s3"], "approval_required": True,
             "input_bindings": {"title": "분기 보고", "slides": [
                 {"title": "요약", "bullets": ["연차 15일", "이월 5일"]},
                 {"title": "분석", "body": "검토 19건"},
             ]}},
            {"step_id": "s5", "capability": "workspace.file.write", "output_key": "saved",
             "depends_on": ["s4"], "approval_required": True,
             "input_bindings": {"workspace_id": "$scope.workspace_id", "path": "reports/deck.md",
                                "content": "# 분기 보고\n\n연차 15일", "overwrite": True}},
        ],
    }


class TestUnifiedOfficeWorkflow:
    @pytest.mark.asyncio
    async def test_the_workflow_is_gated_cited_and_isolated(self, agcore, agtools):
        workspace_id = agcore.workspace(service=API_SERVICE)
        agcore.seed(workspace_id, "policies/leave.md",
                    "# 휴가 정책\n\n연차는 15일이며 이월은 5일까지 가능하다.")
        adapter = _adapter(agcore, agtools)
        client, runtime = _workflow_client(workspace_id, adapter)
        try:
            created = client.post("/api/v1/agent/workflows/runs", json=_workflow_body(workspace_id))
            assert created.status_code == 202, created.text
            paused = created.json()
            run_id = paused["run_id"]
            assert paused["status"] == "awaiting_approval", paused
            # The read half already ran against both services; nothing was written yet.
            assert agcore.calls_to("/api/v1/knowledge/search")
            assert agtools.calls_to("/api/v1/xlsx/analyze")
            assert agtools.calls_to("/api/v1/docx/compare")
            assert agtools.calls_to("/api/v1/pptx/generate") == []
            assert agcore.calls_to("/api/v1/workspace/files") == []
            coverage = paused["evidence_coverage"]
            assert coverage["covered"] == 1 and coverage["complete"] is True
            entry = coverage["entries"][0]
            assert entry["status"] == "covered"
            assert entry["reference"]["citation_ref"].startswith("workspace_file:")
            assert paused["partial"] is False

            # Identity headers travelled with every outbound call.
            for call in agtools.calls_to("/api/v1/xlsx/analyze") + agtools.calls_to("/api/v1/docx/compare"):
                assert call["headers"]["x-hd2lab-user"] == OWNER
                assert call["headers"]["x-hd2lab-tenant"] == TENANT
                assert call["payload"]["capability"] == (
                    "office.xlsx.analyze" if call["url"].endswith("xlsx/analyze")
                    else "office.docx.compare"
                )

            # Two write steps are gated (the deck, then the workspace file): each gate is
            # approved by the human and resumed, and the second one must still pause.
            done = paused
            gates = 0
            while done["status"] == "awaiting_approval":
                gates += 1
                assert gates <= 3, done
                approved = client.post(f"/api/v1/agent/workflows/runs/{run_id}/approve", json={})
                assert approved.status_code == 200, approved.text
                token = approved.json()["approval"]
                resumed = client.post(f"/api/v1/agent/workflows/runs/{run_id}/resume",
                                      json={"approval": token})
                assert resumed.status_code == 200, resumed.text
                done = resumed.json()
            assert gates == 2, done
            assert done["status"] == "completed", done
            assert done["evidence_coverage"] == paused["evidence_coverage"]
            assert done["partial"] is False

            # The deck went to AGTools and the markdown to AGCore — each on its own root.
            deck_calls = agtools.calls_to("/api/v1/pptx/generate")
            assert len(deck_calls) == 1
            assert deck_calls[0]["payload"]["params"]["title"] == "분기 보고"
            assert agtools.uploaded  # the deck really exists in the AGTools contract double
            write_calls = agcore.calls_to("/api/v1/workspace/files")
            assert len(write_calls) == 1
            assert write_calls[0]["payload"]["params"]["path"] == "reports/deck.md"
            listing = agcore.runtime.store.list_files(workspace_id, recursive=True)
            assert any(row["name"] == "deck.md" for row in listing if row["kind"] == "file")

            # Permission isolation: another tenant/owner cannot see or read the run.
            from fastapi import HTTPException

            from app.core.auth import ExecutionScope
            from app.workflow.safety import ScopeViolation
            from tests.test_r3_fix01_hardening import ctx

            intruder = ExecutionScope(
                tenant_id="tenant-b", owner_id="mallory", service_id=SERVICE, role="admin",
                authenticated=True, auth_source="credential_scope:intruder",
            )
            with pytest.raises(HTTPException) as excinfo:
                client._int01_service.authorize_run(run_id, intruder)  # type: ignore[attr-defined]
            assert excinfo.value.status_code == 404
            with pytest.raises(ScopeViolation):
                runtime.get(run_id, context=ctx(tenant_id="tenant-b", owner_id="mallory",
                                                workspace_id=workspace_id))
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)

    @pytest.mark.asyncio
    async def test_a_declared_source_without_evidence_makes_the_run_partial(self, agcore, agtools):
        workspace_id = agcore.workspace(service=API_SERVICE)
        agcore.seed(workspace_id, "policies/leave.md", "# 휴가 정책\n\n연차는 15일이다.")
        adapter = _adapter(agcore, agtools)
        client, runtime = _workflow_client(workspace_id, adapter)
        try:
            body = _workflow_body(workspace_id, declare_extra=True)
            # Only the read steps: this test is about the coverage projection.
            body["capabilities"] = ["workspace.rag.search"]
            body["plan_steps"] = body["plan_steps"][:1]
            created = client.post("/api/v1/agent/workflows/runs", json=body)
            assert created.status_code == 200, created.text
            done = created.json()
            # The workflow run reports its own terminal status plus the partial contract.
            assert done["status"] == "completed", done
            assert done["partial"] is True
            assert done["evidence_coverage"]["status"] == "partial"
            run_id = done["run_id"]
            agent_view = client.get(
                f"/api/v1/agent/runs/{run_id}",
                params={"conversation_id": "conv-int01"},
            ).json()
            assert agent_view["status"] == "partial", agent_view
            assert agent_view["partial_reasons"] == done["partial_reasons"]
            assert done["evidence_coverage"]["covered"] == 1
            assert done["evidence_coverage"]["missing"] == 1
            assert set(done["partial_reasons"]) == set(done["missing_references"])
            assert any("missing_doc" in key for key in done["partial_reasons"])
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)

    @pytest.mark.asyncio
    async def test_a_service_outage_fails_the_step_instead_of_inventing_a_result(self, agcore, agtools):
        workspace_id = agcore.workspace(service=API_SERVICE)
        agcore.seed(workspace_id, "policies/leave.md", "# 휴가 정책\n\n연차는 15일이다.")
        agtools.fail = 503
        adapter = _adapter(agcore, agtools)
        client, runtime = _workflow_client(workspace_id, adapter)
        try:
            body = _workflow_body(workspace_id)
            body["capabilities"] = ["workspace.rag.search", "office.xlsx.analyze"]
            body["plan_steps"] = body["plan_steps"][:2]
            created = client.post("/api/v1/agent/workflows/runs", json=body)
            assert created.status_code in (200, 202), created.text
            done = created.json()
            assert done["status"] == "failed", done
            assert done["error"]["code"] == "upstream_unavailable"
            assert done["error"]["step_id"] == "s2"
            assert done["error"]["capability"] == "office.xlsx.analyze"
            # The failure is attributed to the AGTools step, never replaced by a fake result,
            # and the AGCore half really ran and kept its evidence.
            assert done["failures"][0]["source"] == "adapter"
            assert done["evidence_coverage"]["covered"] == 1
            assert len(agcore.calls_to("/api/v1/knowledge/search")) == 1
            assert agtools.calls_to("/api/v1/xlsx/analyze")
            assert all(call["url"].startswith(AGTOOLS_ROOT) for call in agtools.calls_to("/api/v1/xlsx/analyze"))
        finally:
            from app.api.workflow import set_workflow_service

            set_workflow_service(None)
