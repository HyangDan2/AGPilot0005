"""WO-B01-S01 U1.4 — File Identity, Revision CAS Concurrency, Managed Blob Atomicity & Folder Pre-write Check."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.core.auth import ExecutionScope
from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import WorkspaceErrorCode, WorkspaceWriteRequest
from app.workspace.manager import WorkspaceFailure, WorkspaceManager
from app.workspace.rootfs import AllowedRoot
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore


def _scope() -> ExecutionScope:
    return ExecutionScope(
        authenticated=True,
        auth_source="verified_test",
        tenant_id="t-u14",
        owner_id="u-u14",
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


def test_u14_rename_and_move_preserve_file_id_and_chained_cas(tmp_path: Path):
    mgr = _mgr(tmp_path)
    scope = _scope()
    ws = mgr.create_workspace(scope, "U14 Identity")
    folder = mgr.create_folder(ws.workspace_id, scope, "archive")
    f = mgr.create_file(ws.workspace_id, scope, "draft.md", b"initial content")
    orig_id = f.file_id

    # Combined Rename + Move with expected_revision=1 must succeed atomically and preserve file_id
    updated = mgr.update_file(
        ws.workspace_id,
        orig_id,
        scope,
        name="final.md",
        parent_id=folder.file_id,
        expected_revision=1,
        move_parent=True,
    )
    assert updated.file_id == orig_id
    assert updated.name == "final.md"
    assert updated.parent_id == folder.file_id
    assert mgr.read_file(ws.workspace_id, orig_id, scope).bytes == b"initial content"


def test_u14_concurrent_same_revision_writes_exactly_one_wins_and_loser_preserves_bytes(tmp_path: Path):
    mgr = _mgr(tmp_path)
    scope = _scope()
    ws = mgr.create_workspace(scope, "U14 Concurrency")
    f = mgr.create_file(ws.workspace_id, scope, "shared.txt", b"rev1-original")

    def _attempt(payload: str):
        try:
            res = mgr.write_file(
                ws.workspace_id,
                scope,
                WorkspaceWriteRequest(path="shared.txt", content=payload, expected_revision=1, overwrite=True),
            )
            return ("ok", res.revision, payload)
        except WorkspaceFailure as exc:
            return ("err", exc.error.code, payload)

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(_attempt, [f"writer-{i}" for i in range(6)]))

    winners = [o for o in outcomes if o[0] == "ok"]
    losers = [o for o in outcomes if o[0] == "err"]
    assert len(winners) == 1, f"Expected strictly 1 winner, got {outcomes}"
    assert len(losers) == 5
    assert all(code == WorkspaceErrorCode.REVISION_CONFLICT for _, code, _ in losers)

    # Winning content is intact at revision 2; original rev1 blob is still preserved!
    cur = mgr.read_file(ws.workspace_id, f.file_id, scope)
    assert cur.revision == 2
    assert cur.text == winners[0][2]
    prev = mgr.read_file(ws.workspace_id, f.file_id, scope, revision=1)
    assert prev.text == "rev1-original"


def test_u14_folder_backed_external_modification_detected_reconciled_and_never_overwritten(tmp_path: Path):
    host_root = tmp_path / "allowed"
    proj = host_root / "t-u14" / "u-u14" / "repo"
    proj.mkdir(parents=True)
    target = proj / "notes.md"
    target.write_text("v1-from-disk", encoding="utf-8")

    mgr = _mgr(tmp_path / "m", allowed_roots=(AllowedRoot(root_id="ext", path=str(host_root)),))
    scope = _scope()
    ws = mgr.open_folder(scope, str(proj), name="External Repo")

    row_before = mgr.store.get_file_by_rel_path(ws.workspace_id, "notes.md")
    assert row_before is not None and int(row_before["revision"]) == 1

    # Simulate an EXTERNAL process editing notes.md directly on disk (even with same byte length!)
    target.write_text("v2-from-EXT!", encoding="utf-8")

    # AGCore write attempt MUST detect external content_hash drift, refuse overwrite, reconcile DB, and raise 409 CONTENT_CONFLICT!
    with pytest.raises(WorkspaceFailure) as exc:
        mgr.write_file(
            ws.workspace_id,
            scope,
            WorkspaceWriteRequest(path="notes.md", content="agcore-stale-write", expected_revision=1, overwrite=True),
        )
    assert exc.value.error.code == WorkspaceErrorCode.CONTENT_CONFLICT
    assert exc.value.status_code == 409

    # Original external file on disk MUST remain completely untouched!
    assert target.read_text(encoding="utf-8") == "v2-from-EXT!"

    # DB metadata was reconciled to revision 2 with the live external hash
    row_after = mgr.store.get_file_by_rel_path(ws.workspace_id, "notes.md")
    assert row_after is not None
    assert int(row_after["revision"]) == 2
    assert row_after["content_hash"] != row_before["content_hash"]

    # Subsequent write with reconciled expected_revision=2 succeeds cleanly
    ok = mgr.write_file(
        ws.workspace_id,
        scope,
        WorkspaceWriteRequest(path="notes.md", content="v3-after-reconcile", expected_revision=2, overwrite=True),
    )
    assert ok.revision == 3
    assert target.read_text(encoding="utf-8") == "v3-after-reconcile"
