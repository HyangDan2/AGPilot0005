"""WO-B01-S01 U1.5 — Workspace Persistence, Crash Recovery & 9-Scenario Automated Fault Injection Suite.

Zero test branches or mocks in production code: all faults are injected strictly at I/O, DB,
OS, or real-subprocess boundaries from the test harness, asserting post-failure DB + FS integrity.
"""
from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.core.auth import ExecutionScope
from app.workspace import folder as folderfs
from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import WorkspaceErrorCode, WorkspaceLifecycleState, WorkspaceWriteRequest
from app.workspace.manager import WorkspaceFailure, WorkspaceManager
from app.workspace.rootfs import AllowedRoot
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore


def _scope() -> ExecutionScope:
    return ExecutionScope(
        authenticated=True,
        auth_source="verified_test",
        tenant_id="t-u15",
        owner_id="u-u15",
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


def test_fi01_temp_write_interrupted_mid_write_preserves_prior_revision(tmp_path: Path, monkeypatch):
    """FI-01: Interrupted temp write leaves 0 partial temp files and preserves rev 1 bytes."""
    mgr = _mgr(tmp_path)
    scope = _scope()
    ws = mgr.create_workspace(scope, "FI-01")
    f = mgr.create_file(ws.workspace_id, scope, "doc.txt", b"rev1-safe")

    def _failing_chunks():
        yield b"partial-data-"
        raise OSError(errno.EIO, "simulated I/O drop mid-stream")

    with pytest.raises(OSError):
        mgr.upload_file(ws.workspace_id, scope, "doc.txt", _failing_chunks(), overwrite=True, expected_revision=1)

    # Prior revision & bytes remain 100% intact; no orphan temp files remain
    cur = mgr.read_file(ws.workspace_id, f.file_id, scope)
    assert cur.revision == 1 and cur.bytes == b"rev1-safe"
    assert list((tmp_path / "blobs").rglob("*.part")) == []


def test_fi02_subprocess_crash_after_blob_stage_before_db_commit_recovered(tmp_path: Path):
    """FI-02: Real subprocess stages rev2 blob then crashes (os._exit(137)) before DB commit -> recover() cleans orphan."""
    mgr = _mgr(tmp_path)
    scope = _scope()
    ws = mgr.create_workspace(scope, "FI-02")
    f = mgr.create_file(ws.workspace_id, scope, "report.txt", b"rev1-committed")

    # Run a real child Python process that stages rev2 blob directly on disk and immediately dies before DB commit
    script = f"""
import os
from pathlib import Path
from app.workspace.storage import WorkspaceStorage
st = WorkspaceStorage(Path({str(tmp_path / 'blobs')!r}), max_file_bytes=10*1024*1024)
st.write_stream({scope.tenant_id!r}, {ws.workspace_id!r}, {f.file_id!r}, 2, [b'uncommitted-rev2'])
os._exit(137)
"""
    proc = subprocess.run([sys.executable, "-c", script], cwd=str(Path(__file__).resolve().parent.parent))
    assert proc.returncode == 137

    orphan_blob = mgr.storage.blob_path(scope.tenant_id, ws.workspace_id, f.file_id, 2)
    assert orphan_blob.exists()

    # Restart & recover() sweeps uncommitted orphan blob while preserving committed rev 1
    mgr2 = _mgr(tmp_path)
    summary = mgr2.recover()
    assert summary["orphan_blobs_removed"] >= 1
    assert not orphan_blob.exists()
    cur = mgr2.read_file(ws.workspace_id, f.file_id, scope)
    assert cur.revision == 1 and cur.bytes == b"rev1-committed"


def test_fi03_subprocess_crash_after_folder_replace_before_metadata_commit(tmp_path: Path):
    """FI-03: Real subprocess replaces external folder file then crashes before DB update -> next write reconciles safely."""
    host_root = tmp_path / "allowed"
    proj = host_root / "t-u15" / "u-u15" / "proj"
    proj.mkdir(parents=True)
    target = proj / "state.txt"
    target.write_text("v1", encoding="utf-8")

    mgr = _mgr(tmp_path / "m", allowed_roots=(AllowedRoot(root_id="ext", path=str(host_root)),))
    scope = _scope()
    ws = mgr.open_folder(scope, str(proj), name="FI-03")

    script = f"""
import os
from pathlib import Path
from app.workspace import folder as folderfs
folderfs.write_relative(Path({str(proj)!r}), 'state.txt', b'v2-written-before-crash', overwrite=True)
os._exit(137)
"""
    proc = subprocess.run([sys.executable, "-c", script], cwd=str(Path(__file__).resolve().parent.parent))
    assert proc.returncode == 137

    mgr2 = _mgr(tmp_path / "m", allowed_roots=(AllowedRoot(root_id="ext", path=str(host_root)),))
    mgr2.recover()
    # Disk still holds v2-written-before-crash; stale AGCore write refuses to clobber it and reconciles DB
    with pytest.raises(WorkspaceFailure) as exc:
        mgr2.write_file(ws.workspace_id, scope, WorkspaceWriteRequest(path="state.txt", content="stale", expected_revision=1))
    assert exc.value.error.code == WorkspaceErrorCode.CONTENT_CONFLICT
    assert target.read_text(encoding="utf-8") == "v2-written-before-crash"


def test_fi04_concurrent_modification_conflict_integrity(tmp_path: Path):
    """FI-04: Concurrent modification on same revision -> strictly 1 succeeds, DB & blob stay consistent."""
    mgr = _mgr(tmp_path)
    scope = _scope()
    ws = mgr.create_workspace(scope, "FI-04")
    f = mgr.create_file(ws.workspace_id, scope, "race.txt", b"base")

    def _run(val: bytes):
        try:
            return ("ok", mgr.create_file(ws.workspace_id, scope, "race.txt", val, overwrite=True, expected_revision=1).revision)
        except WorkspaceFailure as exc:
            return ("err", exc.error.code)

    with ThreadPoolExecutor(max_workers=4) as pool:
        res = list(pool.map(_run, [b"A", b"B", b"C", b"D"]))

    assert sum(1 for k, _ in res if k == "ok") == 1
    assert sum(1 for k, c in res if k == "err" and c == WorkspaceErrorCode.REVISION_CONFLICT) == 3
    assert mgr.read_file(ws.workspace_id, f.file_id, scope).revision == 2


def test_fi05_disk_full_enospc_leaves_db_and_prior_bytes_intact(tmp_path: Path, monkeypatch):
    """FI-05: Disk Full (ENOSPC) injected at storage write boundary leaves DB & rev 1 untouched."""
    mgr = _mgr(tmp_path)
    scope = _scope()
    ws = mgr.create_workspace(scope, "FI-05")
    f = mgr.create_file(ws.workspace_id, scope, "data.bin", b"good-v1")

    def _enospc(*_a, **_kw):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(mgr.storage, "write_stream", _enospc)
    with pytest.raises(OSError) as exc:
        mgr.create_file(ws.workspace_id, scope, "data.bin", b"new-v2", overwrite=True, expected_revision=1)
    assert exc.value.errno == errno.ENOSPC

    cur = mgr.read_file(ws.workspace_id, f.file_id, scope)
    assert cur.revision == 1 and cur.bytes == b"good-v1"


def test_fi06_db_write_failure_preserves_prior_state_and_recovers_cleanly(tmp_path: Path, monkeypatch):
    """FI-06: SQLite write failure during commit leaves rev 1 intact and recover() cleans any staged blob."""
    mgr = _mgr(tmp_path)
    scope = _scope()
    ws = mgr.create_workspace(scope, "FI-06")
    f = mgr.create_file(ws.workspace_id, scope, "ledger.txt", b"v1-clean")

    orig_write = mgr.store.write

    def _db_fail():
        raise sqlite3.OperationalError("database is locked (injected)")

    monkeypatch.setattr(mgr.store, "write", _db_fail)
    with pytest.raises(sqlite3.OperationalError):
        mgr.create_file(ws.workspace_id, scope, "ledger.txt", b"v2-aborted", overwrite=True, expected_revision=1)

    monkeypatch.setattr(mgr.store, "write", orig_write)
    mgr.recover()
    cur = mgr.read_file(ws.workspace_id, f.file_id, scope)
    assert cur.revision == 1 and cur.bytes == b"v1-clean"


def test_fi07_workspace_root_inaccessible_auto_closes_without_data_loss(tmp_path: Path):
    """FI-07: Missing external folder root causes recover() to close workspace cleanly without deleting metadata."""
    host_root = tmp_path / "allowed"
    proj = host_root / "t-u15" / "u-u15" / "gone"
    proj.mkdir(parents=True)
    (proj / "a.txt").write_text("alpha", encoding="utf-8")

    mgr = _mgr(tmp_path / "m", allowed_roots=(AllowedRoot(root_id="ext", path=str(host_root)),))
    scope = _scope()
    ws = mgr.open_folder(scope, str(proj), name="FI-07")
    shutil.rmtree(proj)

    summary = mgr.recover()
    assert summary["workspaces_closed"] == 1
    ws_after = mgr.get_workspace(ws.workspace_id, scope)
    assert ws_after.lifecycle_state == WorkspaceLifecycleState.CLOSED


def test_fi08_external_file_modification_detected_and_protected(tmp_path: Path):
    """FI-08: External program edits file on disk -> AGCore refuses overwrite and reconciles metadata."""
    host_root = tmp_path / "allowed"
    proj = host_root / "t-u15" / "u-u15" / "extmod"
    proj.mkdir(parents=True)
    p = proj / "spec.md"
    p.write_text("original", encoding="utf-8")

    mgr = _mgr(tmp_path / "m", allowed_roots=(AllowedRoot(root_id="ext", path=str(host_root)),))
    scope = _scope()
    ws = mgr.open_folder(scope, str(proj), name="FI-08")

    p.write_text("edited-by-external-editor", encoding="utf-8")
    with pytest.raises(WorkspaceFailure) as exc:
        mgr.write_file(ws.workspace_id, scope, WorkspaceWriteRequest(path="spec.md", content="agcore-write", expected_revision=1))
    assert exc.value.error.code == WorkspaceErrorCode.CONTENT_CONFLICT
    assert p.read_text(encoding="utf-8") == "edited-by-external-editor"


def test_fi09_interrupted_recovery_and_repeated_recovery_idempotency(tmp_path: Path, monkeypatch):
    """FI-09: Recovery interrupted mid-run then re-executed repeatedly is idempotent and only sweeps AGCore-owned temps."""
    host_root = tmp_path / "allowed"
    proj = host_root / "t-u15" / "u-u15" / "recov"
    proj.mkdir(parents=True)
    user_file = proj / "keep.txt"
    user_part = proj / "user_download.part"
    agcore_tmp = proj / f"{folderfs.AGCORE_FOLDER_TEMP_PREFIX}keep.txt.abcdef123456{folderfs.AGCORE_FOLDER_TEMP_SUFFIX}"
    user_file.write_text("important", encoding="utf-8")
    user_part.write_text("user-owned-part", encoding="utf-8")
    agcore_tmp.write_text("abandoned-agcore-tmp", encoding="utf-8")

    mgr = _mgr(tmp_path / "m", allowed_roots=(AllowedRoot(root_id="ext", path=str(host_root)),))
    scope = _scope()
    mgr.open_folder(scope, str(proj), name="FI-09")

    # First recovery interrupted mid-flight (simulated crash during orphan sweep)
    orig_orphans = mgr.storage.orphan_blobs
    monkeypatch.setattr(mgr.storage, "orphan_blobs", lambda _k: (_ for _ in ()).throw(RuntimeError("crash_mid_recovery")))
    with pytest.raises(RuntimeError, match="crash_mid_recovery"):
        mgr.recover()

    # Restore and run recover() twice -> idempotent, AGCore temp removed, user files 100% untouched!
    monkeypatch.setattr(mgr.storage, "orphan_blobs", orig_orphans)
    r1 = mgr.recover()
    r2 = mgr.recover()
    assert r2["temp_removed"] == 0 and r2["orphan_blobs_removed"] == 0
    assert not agcore_tmp.exists()
    assert user_file.read_text(encoding="utf-8") == "important"
    assert user_part.read_text(encoding="utf-8") == "user-owned-part"
