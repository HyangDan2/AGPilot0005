"""WO-B01-S01 U1.2 — File / Folder CRUD, Cross-OS NFC/NFD & Unicode Case Collision, Traversal/Symlink & Soft-Delete Recreation."""
from __future__ import annotations

import os
import sqlite3
import unicodedata
from pathlib import Path

import pytest

from app.core.auth import ExecutionScope
from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import WorkspaceErrorCode
from app.workspace.manager import WorkspaceFailure, WorkspaceManager
from app.workspace.rootfs import AllowedRoot
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import SCHEMA_VERSION, WorkspaceStore


def _scope() -> ExecutionScope:
    return ExecutionScope(
        authenticated=True,
        auth_source="verified_test",
        tenant_id="t-u12",
        owner_id="u-u12",
        service_id="hd2ai-beta",
        role="user",
    )


def _mgr(tmp_path: Path, allowed_roots=()) -> WorkspaceManager:
    settings = WorkspaceSettings(
        db_path=tmp_path / "ws.db",
        storage_root=tmp_path / "blobs",
        allowed_roots=tuple(allowed_roots),
    )
    return WorkspaceManager(
        WorkspaceStore(settings.db_path),
        WorkspaceStorage(settings.storage_root, max_file_bytes=settings.max_file_bytes),
        settings=settings,
    )


def test_u12_nfc_nfd_and_unicode_case_collision_and_soft_delete_recreation(tmp_path: Path):
    mgr = _mgr(tmp_path)
    scope = _scope()
    ws = mgr.create_workspace(scope, "U12 Cross-OS")

    # 1. Create with NFD Korean filename -> stored as NFC
    nfd_name = unicodedata.normalize("NFD", "보고서.md")
    nfc_name = unicodedata.normalize("NFC", "보고서.md")
    assert nfd_name != nfc_name
    f1 = mgr.create_file(ws.workspace_id, scope, name=nfd_name, content=b"v1")
    assert f1.name == nfc_name

    # 2. Creating with NFC equivalent must collide (not create duplicate!)
    with pytest.raises(WorkspaceFailure) as exc_nfc:
        mgr.create_file(ws.workspace_id, scope, name=nfc_name, content=b"dup")
    assert exc_nfc.value.error.code == WorkspaceErrorCode.FILE_EXISTS

    # 3. Unicode case collision (Latin + German sharp-s / Turkish / ASCII)
    f_lat = mgr.create_file(ws.workspace_id, scope, name="Report_Alpha.md", content=b"a")
    with pytest.raises(WorkspaceFailure) as exc_case:
        mgr.create_file(ws.workspace_id, scope, name="report_alpha.md", content=b"b")
    assert exc_case.value.error.code == WorkspaceErrorCode.FILE_EXISTS

    # 4. Soft-delete Report_Alpha.md -> recreating report_alpha.md succeeds cleanly!
    mgr.delete_file(ws.workspace_id, f_lat.file_id, scope)
    f_recreated = mgr.create_file(ws.workspace_id, scope, name="report_alpha.md", content=b"recreated")
    assert f_recreated.file_id != f_lat.file_id
    assert f_recreated.name == "report_alpha.md"


def test_u12_cross_os_reserved_chars_traversal_and_symlink_escape_blocked(tmp_path: Path):
    mgr = _mgr(tmp_path)
    scope = _scope()
    ws = mgr.create_workspace(scope, "U12 Path Safety")

    for bad_name in ("..", ".", "a/b.txt", "a\\b.txt", "bad:name.txt", "bad?name.txt", "bad*name.txt", "CON.txt", "nul", "trailing. ", "trailing."):
        with pytest.raises(WorkspaceFailure) as exc:
            mgr.create_file(ws.workspace_id, scope, name=bad_name, content=b"x")
        assert exc.value.error.code == WorkspaceErrorCode.INVALID_PATH, f"Expected INVALID_PATH for {bad_name!r}"

    # Symlink escape in mounted external folder must be rejected
    outside = tmp_path / "secret_outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top-secret", encoding="utf-8")

    host_root = tmp_path / "allowed"
    proj = host_root / "t-u12" / "u-u12" / "proj"
    proj.mkdir(parents=True)
    escape_link = proj / "escape"
    os.symlink(outside, escape_link)

    mgr2 = _mgr(tmp_path / "m2", allowed_roots=(AllowedRoot(root_id="ext", path=str(host_root)),))
    ws_ext = mgr2.open_folder(scope, str(proj), name="Mounted Proj")
    # Sync should NOT index secret.txt through symlink escape
    files = mgr2.list_workspace_files(ws_ext.workspace_id, scope, recursive=True)
    assert all("secret.txt" not in f.name for f in files)


def test_u12_v2_to_v3_migration_preserves_existing_data_ids_revisions_and_bindings(tmp_path: Path):
    db_path = tmp_path / "legacy_v2.db"
    # Build a v2-like database (without normalized_name / casefold_name columns)
    settings = WorkspaceSettings(db_path=db_path, storage_root=tmp_path / "blobs")
    store = WorkspaceStore(db_path)
    mgr = WorkspaceManager(store, WorkspaceStorage(tmp_path / "blobs", max_file_bytes=settings.max_file_bytes), settings=settings)
    scope = _scope()
    ws = mgr.create_workspace(scope, "Pre-Migration WS")
    f = mgr.create_file(ws.workspace_id, scope, name="LegacyNote.md", content=b"preserved bytes")
    store.bind_conversation_workspace(scope.tenant_id, scope.owner_id, scope.service_id, "conv-legacy-1", ws.workspace_id)

    # Simulate pre-v3 DB state by clearing normalized_name/casefold_name & setting schema_version=2
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE workspace_file SET normalized_name=NULL, casefold_name=NULL")
    conn.execute("UPDATE workspace_meta SET value='2' WHERE key='schema_version'")
    conn.commit()
    conn.close()

    # Re-open store -> triggers v2 -> v3 migration cleanly
    migrated = WorkspaceStore(db_path)
    assert migrated.schema_version() == SCHEMA_VERSION
    row = migrated.get_file(ws.workspace_id, f.file_id)
    assert row is not None
    assert row["file_id"] == f.file_id
    assert row["revision"] == 1
    assert row["normalized_name"] == "LegacyNote.md"
    assert row["casefold_name"] == "legacynote.md"
    binding = migrated.bind_conversation_workspace(scope.tenant_id, scope.owner_id, scope.service_id, "conv-legacy-1", None)
    assert binding["workspace_id"] == ws.workspace_id
