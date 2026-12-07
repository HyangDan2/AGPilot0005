"""WO-B01-S01 U1.1 — Workspace CRUD, Storage Provider Lifecycle, Scope Isolation & LLM/AGTools-free E2E."""
from __future__ import annotations

from pathlib import Path
from typing import Dict

import httpx
import pytest

from app.core.auth import ExecutionScope
from app.main import app
from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import WorkspaceErrorCode, WorkspaceLifecycleState, WorkspaceStorageProvider
from app.workspace.manager import WorkspaceFailure, WorkspaceManager
from app.workspace.rootfs import AllowedRoot
from app.workspace.runtime import WorkspaceRuntime
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore


def _scope(tenant: str = "t-u11", owner: str = "u-alice", service: str = "hd2ai-beta") -> ExecutionScope:
    return ExecutionScope(
        authenticated=True,
        auth_source="verified_test",
        tenant_id=tenant,
        owner_id=owner,
        service_id=service,
        role="user",
    )


def _build_manager(tmp_path: Path, *, allowed_roots=(), allow_source_delete: bool = False) -> WorkspaceManager:
    settings = WorkspaceSettings(
        db_path=tmp_path / "ws.db",
        storage_root=tmp_path / "blobs",
        allowed_roots=tuple(allowed_roots),
        allow_source_delete=allow_source_delete,
    )
    store = WorkspaceStore(settings.db_path)
    storage = WorkspaceStorage(settings.storage_root, max_file_bytes=settings.max_file_bytes)
    return WorkspaceManager(store, storage, settings=settings)


def test_u11_server_managed_crud_lifecycle_and_cas(tmp_path: Path):
    mgr = _build_manager(tmp_path)
    scope = _scope()

    ws = mgr.create_workspace(scope, "Alpha Workspace", "Initial description")
    assert ws.root.storage_provider == WorkspaceStorageProvider.SERVER_MANAGED
    assert ws.lifecycle_state == WorkspaceLifecycleState.OPEN
    assert ws.revision == 1

    # List & Get
    listed = mgr.list_workspaces(scope)
    assert [w.workspace_id for w in listed] == [ws.workspace_id]
    fetched = mgr.get_workspace(ws.workspace_id, scope)
    assert fetched.name == "Alpha Workspace"

    # Update with CAS
    updated = mgr.update_workspace(ws.workspace_id, scope, name="Alpha Renamed", expected_revision=1)
    assert updated.name == "Alpha Renamed"
    assert updated.revision == 2

    # Stale expected_revision must raise existing REVISION_CONFLICT (409)
    with pytest.raises(WorkspaceFailure) as exc:
        mgr.update_workspace(ws.workspace_id, scope, name="Stale Name", expected_revision=1)
    assert exc.value.error.code == WorkspaceErrorCode.REVISION_CONFLICT

    # Close -> write refused -> Reopen (now works for server_managed blob workspaces!)
    closed = mgr.close_workspace(ws.workspace_id, scope, reason="uat_pause")
    assert closed.lifecycle_state == WorkspaceLifecycleState.CLOSED
    with pytest.raises(WorkspaceFailure) as exc_closed:
        mgr.create_file(ws.workspace_id, scope, name="blocked.txt", content=b"nope")
    assert exc_closed.value.error.code == WorkspaceErrorCode.WORKSPACE_CLOSED

    reopened = mgr.reopen_workspace(ws.workspace_id, scope)
    assert reopened.lifecycle_state == WorkspaceLifecycleState.OPEN
    f = mgr.create_file(ws.workspace_id, scope, name="ok.txt", content=b"hello")
    assert f.name == "ok.txt"

    # Delete removes managed metadata & blobs
    res = mgr.delete_workspace(ws.workspace_id, scope)
    assert res["status"] == "deleted"
    assert res["removed_blobs"] >= 1
    assert mgr.list_workspaces(scope) == []


def test_u11_external_mounted_folder_disconnect_never_deletes_host_files(tmp_path: Path):
    host_root = tmp_path / "external_projects"
    proj = host_root / "t-u11" / "u-alice" / "client_a"
    proj.mkdir(parents=True)
    host_file = proj / "keep_me.txt"
    host_file.write_text("precious external data", encoding="utf-8")

    # Even if allow_source_delete=True, external workspace disconnect MUST NEVER delete host files!
    mgr = _build_manager(
        tmp_path,
        allowed_roots=(AllowedRoot(root_id="ext", path=str(host_root)),),
        allow_source_delete=True,
    )
    scope = _scope()
    ws = mgr.open_folder(scope, str(proj), name="Client A")
    assert ws.root.storage_provider == WorkspaceStorageProvider.SERVER_MOUNTED_FOLDER

    # Attempting delete_source_files=True on external folder MUST be rejected
    with pytest.raises(WorkspaceFailure) as exc:
        mgr.disconnect_workspace(ws.workspace_id, scope, delete_source_files=True, confirm=True)
    assert exc.value.error.code == WorkspaceErrorCode.SOURCE_DELETE_NOT_PERMITTED
    assert host_file.exists() and host_file.read_text(encoding="utf-8") == "precious external data"

    # Normal disconnect removes DB metadata only; host file stays 100% untouched
    res = mgr.disconnect_workspace(ws.workspace_id, scope, delete_source_files=False)
    assert res["status"] == "deleted"
    assert res["source_files_deleted"] == 0
    assert host_file.exists() and host_file.read_text(encoding="utf-8") == "precious external data"


def test_u11_local_browser_lifecycle_and_scope_isolation(tmp_path: Path):
    mgr = _build_manager(tmp_path)
    alice = _scope(tenant="t-a", owner="alice", service="hd2ai-beta")
    bob = _scope(tenant="t-b", owner="bob", service="hd2ai-beta")
    other_svc = _scope(tenant="t-a", owner="alice", service="hdai-desktop")

    ws = mgr.create_local_browser_workspace(alice, name="Browser Folder", client_handle_id="hdl-notes-1")
    assert ws.root.storage_provider == WorkspaceStorageProvider.LOCAL_BROWSER

    # Cross-tenant & cross-service isolation
    for foreign in (bob, other_svc):
        with pytest.raises(WorkspaceFailure):
            mgr.get_workspace(ws.workspace_id, foreign)
        assert mgr.list_workspaces(foreign) == []

    # Close -> Reopen -> Disconnect
    assert mgr.close_workspace(ws.workspace_id, alice).lifecycle_state == WorkspaceLifecycleState.CLOSED
    assert mgr.reopen_workspace(ws.workspace_id, alice).lifecycle_state == WorkspaceLifecycleState.OPEN
    assert mgr.disconnect_workspace(ws.workspace_id, alice)["status"] == "deleted"


@pytest.mark.asyncio
async def test_u11_http_e2e_without_llm_or_agtools(tmp_path: Path, monkeypatch):
    """Workspace CRUD HTTP E2E runs cleanly with zero LLM/Gateway and zero AGTools."""
    from app.config import settings
    from app.workspace import api as ws_api

    monkeypatch.setattr(settings, "AGTOOLS_ENABLED", False)
    monkeypatch.setattr(settings, "WORKSPACE_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_ALLOWED_SERVICES", "hd2ai-beta")

    from app.workspace.runtime import WorkspaceRuntime as _WRT
    rt = _WRT.build(WorkspaceSettings(db_path=tmp_path / "ws.db", storage_root=tmp_path / "blobs"))
    monkeypatch.setattr(ws_api, "get_runtime", lambda: rt)

    headers: Dict[str, str] = {
        "X-HD2Lab-User": "u11-e2e",
        "X-HD2Lab-Tenant": "t-u11",
        "X-HD2Lab-Service": "hd2ai-beta",
        "X-HD2Lab-Role": "user",
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_create = await client.post("/api/v1/workspaces", json={"name": "Standalone WS"}, headers=headers)
        assert r_create.status_code == 201, r_create.text
        ws_id = r_create.json()["workspace_id"]

        r_close = await client.post(f"/api/v1/workspaces/{ws_id}/close", json={"reason": "test"}, headers=headers)
        assert r_close.status_code == 200 and r_close.json()["lifecycle_state"] == "closed"

        r_reopen = await client.post(f"/api/v1/workspaces/{ws_id}/reopen", headers=headers)
        assert r_reopen.status_code == 200 and r_reopen.json()["lifecycle_state"] == "open"

        r_del = await client.delete(f"/api/v1/workspaces/{ws_id}", headers=headers)
        assert r_del.status_code == 200 and r_del.json()["status"] == "deleted"
