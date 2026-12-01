"""WO-PRERELEASE-01 WP-09: workspace file preview / PDF export through AGCore → AGTools render."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import render as render_api
from app.workspace.api import get_scope, router as workspace_router
from app.workspace.contracts import FileKind
from app.workspace.runtime import WorkspaceRuntime, set_runtime

from tests.test_r2_workspace_am01_folder import _by_rel, _make_folder, _open, env  # noqa: F401


@pytest.fixture()
def api(env, monkeypatch):  # noqa: F811
    runtime = WorkspaceRuntime(settings=env["settings"], store=env["store"], storage=env["storage"],
                               manager=env["manager"], indexer=env["indexer"], retriever=None, assembler=None,
                               citations=None, embedder=None, tools=None, watcher=env["watcher"])
    set_runtime(runtime)
    app = FastAPI()
    app.include_router(workspace_router)
    app.include_router(render_api.router, prefix="/api/v1")
    app.dependency_overrides[get_scope] = lambda: env["scope"]
    app.dependency_overrides[render_api._scope] = lambda: env["scope"]
    seen = []

    def agtools(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/render/preview"):
            return httpx.Response(200, json={"kind": "docx", "blocks": [{"type": "heading", "level": 1, "text": "보고서"}],
                                             "fidelity": "structured"})
        if request.url.path.endswith("/render/capabilities"):
            return httpx.Response(200, json={"preview": ["docx"], "pdf": {"available": True}})
        if request.url.path.endswith("/render/pdf") or request.url.path.endswith("/render/pdf/file"):
            return httpx.Response(200, content=b"%PDF-1.7 fake", headers={"content-type": "application/pdf", "x-pdf-pages": "1"})
        return httpx.Response(404)

    monkeypatch.setattr(render_api, "_TRANSPORT", httpx.MockTransport(agtools))
    yield TestClient(app), env, seen
    set_runtime(None)


def _workspace(env):
    folder = _make_folder(env["allowed"], "docs", {"notes.md": "# 노트\n", "main.py": "print(1)\n", "logo.bin": "\x00\x01"})
    (folder / "report.docx").write_bytes(b"PK\x03\x04 fake docx")
    workspace = _open(env, folder)
    return workspace.workspace_id, _by_rel(env, workspace.workspace_id)


def test_office_preview_forwards_the_file_with_the_caller_identity(api):
    client, env, seen = api
    ws, files = _workspace(env)
    response = client.get(f"/api/v1/workspaces/{ws}/files/{files['report.docx'].file_id}/preview")
    assert response.status_code == 200 and response.json()["fidelity"] == "structured"
    assert response.json()["file_id"] == files["report.docx"].file_id
    forwarded = seen[-1]
    assert forwarded.headers["x-owner-id"] == env["scope"].owner_id
    assert b"PK\x03\x04 fake docx" in forwarded.content
    assert client.get(f"/api/v1/workspaces/{ws}/files/{files['notes.md'].file_id}/preview").status_code == 415


def test_pdf_export_picks_the_source_format(api):
    client, env, seen = api
    ws, files = _workspace(env)
    md = client.get(f"/api/v1/workspaces/{ws}/files/{files['notes.md'].file_id}/pdf")
    assert md.status_code == 200 and md.headers["content-type"] == "application/pdf" and md.content.startswith(b"%PDF")
    assert json.loads(seen[-1].content)["format"] == "markdown"
    client.get(f"/api/v1/workspaces/{ws}/files/{files['main.py'].file_id}/pdf")
    assert json.loads(seen[-1].content)["format"] == "code"
    office = client.get(f"/api/v1/workspaces/{ws}/files/{files['report.docx'].file_id}/pdf")
    assert office.status_code == 200 and seen[-1].url.path.endswith("/render/pdf/file")
    refused = client.get(f"/api/v1/workspaces/{ws}/files/{files['logo.bin'].file_id}/pdf")
    assert refused.status_code == 415


def test_content_pdf_and_unavailable_engine(api, monkeypatch):
    client, env, seen = api
    ok = client.post("/api/v1/render/pdf", json={"format": "markdown", "content": "# 제목", "title": "보고서"})
    assert ok.status_code == 200 and ok.content.startswith(b"%PDF")
    assert client.post("/api/v1/render/pdf", json={"format": "docx", "content": "x"}).status_code == 415
    assert client.post("/api/v1/render/pdf", json={"format": "markdown", "content": " "}).status_code == 422
    monkeypatch.setattr(render_api, "_TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(503, json={"detail": {"code": "pdf_unavailable", "message": "no font"}})))
    unavailable = client.post("/api/v1/render/pdf", json={"format": "text", "content": "x"})
    assert unavailable.status_code == 502 and unavailable.json()["detail"]["code"] == "pdf_unavailable"
    assert client.get("/api/v1/render/capabilities").json()["pdf"]["available"] is False
