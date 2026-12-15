"""WO-B01-S05-UAT-HF02-CLOSE-03 FIX-11: non-blocking workspace admission and indexing.

The admission scan is gated (its hashing blocks on an Event inside the admission worker thread only),
so every assertion below observes the product WHILE the background scan is still running.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from app.workspace import folder as folderfs
from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import FileKind, WorkspaceLifecycleState, WorkspaceWriteRequest
from app.workspace.indexer import WorkspaceIndexer
from app.workspace.manager import WorkspaceManager
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore
from app.workspace.tools import resolve_file
from tests.test_r2_workspace_am01_folder import ParagraphIngestor, Scope, _make_folder


def _manager(tmp_path, **overrides):
    from dataclasses import replace

    settings = replace(WorkspaceSettings.for_testing(tmp_path), scan_commit_batch=5, **overrides)
    store = WorkspaceStore(settings.resolved_db_path())
    storage = WorkspaceStorage(settings.resolved_storage_root(), max_file_bytes=settings.max_file_bytes)
    manager = WorkspaceManager(store, storage, settings)
    indexer = WorkspaceIndexer(manager, settings, ParagraphIngestor(), embedder=None)
    return settings, manager, indexer


@pytest.fixture()
def gate(monkeypatch):
    """Blocks content hashing inside admission workers until released (foreground threads pass)."""

    release = threading.Event()
    entered = threading.Event()
    original = folderfs.hash_relative

    def gated(root, relative, *, max_bytes=0):
        if threading.current_thread().name.startswith("ws-admission"):
            entered.set()
            if not release.wait(10):
                raise AssertionError("gate never released")
        return original(root, relative, max_bytes=max_bytes)

    monkeypatch.setattr(folderfs, "hash_relative", gated)
    yield release, entered
    release.set()


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _rels(manager, workspace_id, scope):
    return {item.relative_path for item in manager.list_files(workspace_id, scope, recursive=True) if item.kind is FileKind.FILE}


def _files(n):
    return {f"docs/part-{i // 10}/note-{i:03d}.md": f"# note {i}\n\nbody {i}" for i in range(n)}


def test_admission_returns_before_scan_and_scan_completes_in_background(tmp_path, gate):
    release, entered = gate
    settings, manager, indexer = _manager(tmp_path)
    manager.enable_background_admission()
    scope = Scope()
    folder = _make_folder(tmp_path / "allowed", "big", _files(40))
    try:
        started = time.perf_counter()
        workspace = manager.open_folder(scope, str(folder))
        admission = time.perf_counter() - started
        assert workspace.lifecycle_state is WorkspaceLifecycleState.OPEN    # connected ...
        assert entered.wait(5)
        summary = indexer.status(workspace.workspace_id, scope)
        assert summary.scan_state in ("scanning", "committing")             # ... and still scanning
        assert len(_rels(manager, workspace.workspace_id, scope)) < 40
        assert admission < 1.0, admission
        release.set()
        assert _wait(lambda: manager.scan_status(workspace.workspace_id)["state"] == "ready")
        assert len(_rels(manager, workspace.workspace_id, scope)) == 40
        done = indexer.status(workspace.workspace_id, scope)
        assert done.files_discovered == 40 and done.files_committed == 40 and done.scan_partial is False
    finally:
        manager.shutdown_background()


def test_unreadable_root_is_never_admitted(tmp_path, monkeypatch):
    settings, manager, _indexer = _manager(tmp_path)
    manager.enable_background_admission()
    folder = _make_folder(tmp_path / "allowed", "locked", {"a.md": "a"})
    import os

    real = os.scandir

    def deny(path, *a, **k):
        if Path(path) == folder.resolve():
            raise PermissionError("denied")
        return real(path, *a, **k)

    monkeypatch.setattr("app.workspace.manager.os.scandir", deny)
    with pytest.raises(Exception):
        manager.open_folder(Scope(), str(folder))
    assert manager.store.list_workspaces("tenant_a", "owner_a", None) == []
    manager.shutdown_background()


def test_lock_is_not_held_during_scan_and_foreground_read_and_write_proceed(tmp_path, gate):
    release, entered = gate
    settings, manager, _indexer = _manager(tmp_path)
    manager.enable_background_admission()
    scope = Scope()
    files = _files(30)
    folder = _make_folder(tmp_path / "allowed", "fg", files)
    try:
        workspace = manager.open_folder(scope, str(folder))
        ws = workspace.workspace_id
        assert entered.wait(5)
        # 1. The workspace mutation lock is free while the scan hashes (no full-scan lock).
        acquired = threading.Event()

        def probe():
            with manager.sync_service.workspace_lock(ws):
                acquired.set()

        threading.Thread(target=probe, name="probe", daemon=True).start()
        assert acquired.wait(1.0)
        # 2. On-demand direct read of a file the scan has not committed yet.
        target = "docs/part-2/note-029.md"
        assert target not in _rels(manager, ws, scope)
        t0 = time.perf_counter()
        identity = resolve_file(manager, ws, scope, path=target)
        content = manager.read_file(ws, identity.file_id, scope)
        assert content.text == files[target] and time.perf_counter() - t0 < 1.0
        # 3. Approved foreground write of an existing (not yet scanned) path and a brand-new file.
        manager.write_file(ws, scope, WorkspaceWriteRequest(path="docs/part-0/note-000.md", content="FOREGROUND"))
        manager.write_file(ws, scope, WorkspaceWriteRequest(path="new/created-during-scan.md", content="NEW"))
        release.set()
        assert _wait(lambda: manager.scan_status(ws)["state"] == "ready")
        rels = _rels(manager, ws, scope)
        assert "new/created-during-scan.md" in rels and len(rels) == 31     # never deleted by the scan
        rows = {item.relative_path: item for item in manager.list_files(ws, scope, recursive=True)}
        latest = manager.read_file(ws, rows["docs/part-0/note-000.md"].file_id, scope)
        assert latest.text == "FOREGROUND"                                  # scanner never overwrote it
        names = [item.relative_path for item in manager.list_files(ws, scope, recursive=True)]
        assert len(names) == len(set(names))                                # no duplicate rows
    finally:
        manager.shutdown_background()


def test_close_during_scan_blocks_late_commits(tmp_path, gate):
    release, entered = gate
    settings, manager, _indexer = _manager(tmp_path)
    manager.enable_background_admission()
    scope = Scope()
    folder = _make_folder(tmp_path / "allowed", "closing", _files(30))
    try:
        workspace = manager.open_folder(scope, str(folder))
        ws = workspace.workspace_id
        assert entered.wait(5)
        before = manager.store.count_files(ws, kind="file")
        manager.close_workspace(ws, scope)
        release.set()
        assert _wait(lambda: manager.scan_status(ws)["state"] in ("cancelled",))
        time.sleep(0.2)
        assert manager.store.count_files(ws, kind="file") == before          # nothing committed after close
        assert manager.store.get_workspace(ws)["lifecycle_state"] == "closed"
    finally:
        manager.shutdown_background()


def test_one_scan_per_workspace_and_other_workspaces_unaffected(tmp_path, gate):
    release, entered = gate
    settings, manager, _indexer = _manager(tmp_path)
    manager.enable_background_admission()
    scope = Scope()
    big = manager.open_folder(scope, str(_make_folder(tmp_path / "allowed", "one", _files(20))))
    assert entered.wait(5)
    record = manager.store.get_workspace(big.workspace_id)
    assert manager.schedule_scan(record) is True and manager.schedule_scan(record) is True
    assert manager._admission_running == {big.workspace_id: True} and manager._admission_rerun[big.workspace_id]
    # Another workspace is admitted (worker pool has room) while the first is still scanning.
    other = manager.open_folder(scope, str(_make_folder(tmp_path / "allowed", "two", {"x.md": "x"})))
    assert other.lifecycle_state is WorkspaceLifecycleState.OPEN
    release.set()
    assert _wait(lambda: not manager._admission_running)
    assert len(_rels(manager, big.workspace_id, scope)) == 20 and _rels(manager, other.workspace_id, scope) == {"x.md"}
    manager.shutdown_background()


def test_restart_reconciles_unfinished_admission_and_requeues_index_jobs(tmp_path, gate):
    release, entered = gate
    settings, manager, _indexer = _manager(tmp_path)
    manager.enable_background_admission()
    scope = Scope()
    workspace = manager.open_folder(scope, str(_make_folder(tmp_path / "allowed", "restart", _files(25))))
    ws = workspace.workspace_id
    assert entered.wait(5)
    manager.shutdown_background(wait=False)    # process "dies" mid-scan
    release.set()
    time.sleep(0.2)
    assert not (manager.store.get_watch_state(ws) or {}).get("last_scan_at")
    # Simulate an index job interrupted mid-flight.
    with manager.store.write() as conn:
        conn.execute("INSERT INTO workspace_index_job(job_id, workspace_id, file_id, file_revision, state, attempts, "
                     "created_at) VALUES('job_x', ?, 'wf_interrupted', 1, 'INDEXING', 1, '2026-01-01')", (ws,))
    _s2, restarted, _i2 = _manager(tmp_path)
    recovered = restarted.recover()
    assert restarted.store.get_job("job_x")["state"] == "PENDING"
    restarted.enable_background_admission()
    assert restarted.reconcile_admissions() == 1
    assert _wait(lambda: restarted.scan_status(ws)["state"] == "ready")
    assert len(_rels(restarted, ws, scope)) == 25
    assert restarted.reconcile_admissions() == 0                            # completed: not rescheduled
    restarted.shutdown_background()


def test_on_demand_registration_keeps_root_and_exclusion_gate(tmp_path):
    settings, manager, _indexer = _manager(tmp_path)
    scope = Scope()
    folder = _make_folder(tmp_path / "allowed", "gate", {"keep.md": "k"})
    workspace = manager.open_folder(scope, str(folder))
    ws = workspace.workspace_id
    (folder / "node_modules").mkdir()
    (folder / "node_modules" / "pkg.js").write_text("x")
    (folder / ".gitignore").write_text("secret/\n")
    (folder / "secret").mkdir()
    (folder / "secret" / "token.txt").write_text("t")
    (folder / "late.md").write_text("late")
    outside = tmp_path / "outside.md"
    outside.write_text("nope")
    (folder / "link.md").symlink_to(outside)
    from app.workspace.manager import WorkspaceFailure

    for rel in ("node_modules/pkg.js", "secret/token.txt", "link.md", "../outside.md"):
        with pytest.raises(WorkspaceFailure):
            resolve_file(manager, ws, scope, path=rel)
    assert resolve_file(manager, ws, scope, path="late.md").relative_path == "late.md"


def test_search_results_state_incomplete_index_coverage(tmp_path, gate):
    from app.workspace.tools import WorkspaceToolAdapter

    release, entered = gate
    settings, manager, indexer = _manager(tmp_path)
    manager.enable_background_admission()
    scope = Scope()
    workspace = manager.open_folder(scope, str(_make_folder(tmp_path / "allowed", "cov", _files(20))))
    ws = workspace.workspace_id
    try:
        assert entered.wait(5)
        adapter = WorkspaceToolAdapter(manager, None, None, settings=settings)
        ctx = type("Ctx", (), {"scope": scope, "context_budget": None})()
        result = adapter._workspace_search_text({"workspace_id": ws, "query": "body"}, ctx)
        coverage = result["index_coverage"]
        assert coverage["complete"] is False and coverage["scan_state"] in ("scanning", "committing")
        assert "workspace_read_file" in coverage["note"]
        release.set()
        assert _wait(lambda: manager.scan_status(ws)["state"] == "ready")
        # Index jobs still pending (no worker in this test): coverage stays explicit.
        after = adapter._workspace_search_text({"workspace_id": ws, "query": "body"}, ctx)
        assert after["index_coverage"]["files_pending_index"] == 20
    finally:
        manager.shutdown_background()
    managed = manager.create_workspace(scope, "managed")
    assert manager.scan_status(managed.workspace_id)["state"] == "ready"


def test_concurrent_probes_of_one_path_share_a_single_flight(tmp_path, monkeypatch):
    """A background scan and a foreground write probing the same root never fail each other."""
    from concurrent.futures import ThreadPoolExecutor

    from app.workspace import rootfs

    calls = []
    real = os.lstat
    started = threading.Event()

    def slow_lstat(path, *a, **k):
        calls.append(str(path))
        started.set()
        time.sleep(0.2)
        return real(path, *a, **k)

    monkeypatch.setattr(rootfs.os, "lstat", slow_lstat)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _i: rootfs.bounded_stat_probe(tmp_path, timeout_seconds=2.0), range(6)))
    assert all(r.st_ino == results[0].st_ino for r in results)
    assert calls.count(str(tmp_path)) < 6          # deduplicated: shared in-flight probe(s)
    assert not rootfs._INFLIGHT_PROBES              # released afterwards


def test_quota_skips_are_reported_not_counted_as_registered(tmp_path):
    settings, manager, indexer = _manager(tmp_path, max_files_per_workspace=12)
    scope = Scope()
    workspace = manager.open_folder(scope, str(_make_folder(tmp_path / "allowed", "quota", _files(20))))
    summary = indexer.status(workspace.workspace_id, scope)
    assert summary.files_discovered == 20 and summary.files_committed == 12 and summary.files_total == 12
    assert summary.scan_partial is True                         # shown as partial, never as complete
