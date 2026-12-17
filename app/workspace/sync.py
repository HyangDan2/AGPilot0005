"""Folder scan reconciliation for zero-copy workspaces (Amendment 01 §A1.4).

One `sync` pass compares the real folder tree with the metadata rows and applies the difference
through the existing revision and index lifecycle:

    create → file.created + PENDING index job
    modify → new revision, in-flight job cancelled, chunks dropped, file.updated
    move   → file.moved, file_id and index kept (same content hash detected by path difference)
    delete → chunks/vectors removed, jobs cancelled, file.deleted

Folders are rows too (kind=folder) so the explorer tree and display paths work unchanged. The
engine writes nothing into the workspace root: all state stays in the metadata store.
"""
from __future__ import annotations

import mimetypes
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from app.workspace import folder
from app.workspace.contracts import FileKind, IndexState, WorkspaceSyncResult


def _basename(rel: str) -> str:
    return rel.rsplit("/", 1)[-1]


def _dirname(rel: str) -> Optional[str]:
    return rel.rsplit("/", 1)[0] if "/" in rel else None



# CLOSE-03 ADDENDUM 01 F01: scan error code -> exclusion reason. A discovered file that this pass did
# not register is counted here (counts only; paths stay in the sync result for the caller's scope).
# HF03 Live UAT F-LIVE-07: a file over the per-file size limit is discovered but never registered; it is an
# exclusion like the others (counted, path recorded), so the model is told it exists instead of "absent".
_EXCLUSION_REASONS = {"file_limit": "quota_exceeded", "unreadable": "unreadable", "file_too_large": "file_too_large"}
# A pass that reported any of these did not register every discovered file: its result is partial. The
# live scan and the summary restored after a restart use this one set (HF03 Live Delta D03).
PARTIAL_SCAN_CODES = frozenset({"max_depth", "scan_truncated", "unreadable", "file_limit", "file_too_large"})


def exclusion_fields(errors: List[Dict[str, Any]]) -> Dict[str, Any]:
    reasons: Dict[str, int] = {}
    for error in errors or []:
        reason = _EXCLUSION_REASONS.get(str(error.get("code") or ""))
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
    # a truncated / depth-limited walk did not see every file: the discovered total is a lower bound
    complete = not any(str(e.get("code")) in {"max_depth", "scan_truncated"} for e in errors or [])
    return {"excluded": sum(reasons.values()), "excluded_reasons": reasons, "discovery_complete": complete}

_EXCLUDED_PATHS_MAX = 2000


def excluded_paths(errors: List[Dict[str, Any]]) -> Tuple[Dict[str, str], bool]:
    """REV.01 R06: the paths this pass excluded and why (bounded; truncated=True when more were excluded)."""
    out: Dict[str, str] = {}
    truncated = False
    for error in errors or []:
        reason = _EXCLUSION_REASONS.get(str(error.get("code") or ""))
        rel = error.get("path")
        if not reason or not isinstance(rel, str):
            continue
        if len(out) >= _EXCLUDED_PATHS_MAX:
            truncated = True
            break
        out[rel] = reason
    return out, truncated


class ScanCancelled(Exception):
    """A background scan was superseded, or its workspace was closed / revoked: nothing more is committed."""


class FolderSyncService:
    """Reconciles one folder-backed workspace. Owned by the manager; never touches other rows."""

    def __init__(self, manager: Any, settings: Any) -> None:
        self.manager = manager
        self.store = manager.store
        self.settings = settings
        self.clock = manager.clock
        self._locks: Dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        self._state_guard = threading.Lock()
        self._scan_state: Dict[str, Dict[str, Any]] = {}

    @contextmanager
    def workspace_lock(self, workspace_id: str) -> Iterator[None]:
        """Serialise everything that mutates one workspace's file tree.

        The watcher thread, an opening scan and a Canvas write can otherwise insert the same row
        concurrently (unique file name) or double-apply a change.
        """

        with self._locks_guard:
            lock = self._locks.get(workspace_id)
            if lock is None:
                lock = threading.RLock()
                self._locks[workspace_id] = lock
        with lock:
            yield

    # ------------------------------------------------------------------ scan state (FIX-11)
    def _state_entry(self, workspace_id: str) -> Dict[str, Any]:
        entry = self._scan_state.get(workspace_id)
        if entry is None:
            entry = {"state": "idle", "epoch": 0, "generation": 0, "discovered": None, "committed": 0, "partial": False,
                     "error": None, "started_at": None, "finished_at": None}
            self._scan_state[workspace_id] = entry
        return entry

    def scan_status(self, workspace_id: str) -> Dict[str, Any]:
        """In-memory scan progress of one workspace (never a fabricated total)."""

        with self._state_guard:
            return dict(self._state_entry(workspace_id))

    def mark_queued(self, workspace_id: str) -> None:
        with self._state_guard:
            entry = self._state_entry(workspace_id)
            if entry["state"] not in ("scanning", "committing"):
                entry.update({"state": "queued", "discovered": None, "committed": 0, "error": None})

    def scan_in_progress(self, workspace_id: str) -> bool:
        with self._state_guard:
            return self._state_entry(workspace_id)["state"] in ("queued", "scanning", "committing")

    def cancel(self, workspace_id: str, reason: str = "cancelled") -> None:
        """Close / revoke / shutdown: every in-flight scan stops before its next commit section."""

        with self._state_guard:
            entry = self._state_entry(workspace_id)
            entry["epoch"] += 1
            if entry["state"] in ("queued", "scanning", "committing"):
                entry.update({"state": "cancelled", "error": reason, "finished_at": self.clock()})

    def _begin(self, workspace_id: str) -> Tuple[int, int]:
        """(scan generation, cancel epoch). Generations order progress reports; concurrent scans stay
        safe because every commit section re-validates rows against the latest revision."""

        with self._state_guard:
            entry = self._state_entry(workspace_id)
            entry["generation"] += 1
            entry.update({"state": "scanning", "discovered": None, "committed": 0, "partial": False,
                          "error": None, "started_at": self.clock(), "finished_at": None,
                          "excluded": None, "excluded_reasons": {}, "discovery_complete": None})
            return entry["generation"], entry["epoch"]

    def _progress(self, workspace_id: str, token: Tuple[int, int], **fields: Any) -> None:
        with self._state_guard:
            entry = self._state_entry(workspace_id)
            if entry["generation"] == token[0] and (entry["epoch"] == token[1] or fields.get("state") == "cancelled"):
                entry.update(fields)

    @contextmanager
    def _commit(self, workspace_id: str, token: Tuple[int, int]) -> Iterator[None]:
        """A short commit section: scope, liveness and scan generation are re-checked under the lock,
        so a closed / revoked / superseded scan never commits a late result."""

        with self.workspace_lock(workspace_id):
            with self._state_guard:
                epoch = self._state_entry(workspace_id)["epoch"]
            if epoch != token[1]:
                raise ScanCancelled("cancelled")
            record = self.store.get_workspace(workspace_id)
            if record is None or record.get("status") == "deleted" or record.get("lifecycle_state") != "open":
                raise ScanCancelled("workspace_closed")
            yield

    # ------------------------------------------------------------------ public
    def sync(self, workspace: Dict[str, Any], *, full: bool = False) -> WorkspaceSyncResult:
        """Reconcile the folder with its metadata.

        FIX-11: the recursive scan and content hashing run WITHOUT the workspace mutation lock;
        metadata is committed in short locked batches that re-validate the row against the latest
        revision (a foreground write made meanwhile always wins). A partial scan never deletes.
        """

        workspace_id = workspace["workspace_id"]
        generation = self._begin(workspace_id)
        try:
            result = self._sync(workspace, generation, full=full)
        except ScanCancelled as exc:
            self._progress(workspace_id, generation, state="cancelled", error=str(exc), finished_at=self.clock())
            raise
        except Exception as exc:
            self._progress(workspace_id, generation, state="error", error=str(exc)[:300], finished_at=self.clock())
            raise
        self._progress(workspace_id, generation, state="ready", partial=bool(result.errors and any(
            e.get("code") in PARTIAL_SCAN_CODES for e in result.errors)),
            finished_at=result.finished_at, **exclusion_fields(result.errors))
        return result

    def _sync(self, workspace: Dict[str, Any], generation: Tuple[int, int], *, full: bool) -> WorkspaceSyncResult:
        workspace_id = workspace["workspace_id"]
        root = self.manager._root_path(workspace)
        started = self.clock()
        entries, errors = folder.scan_root(
            root,
            excludes=self.settings.scan_excludes,
            max_entries=self.settings.scan_max_entries,
            max_depth=self.settings.scan_max_depth,
        )
        # Absence from a partial scan is not evidence of deletion or a move.
        partial_scan = any(error["code"] in {"max_depth", "scan_truncated", "unreadable"} for error in errors)
        scan: Dict[str, folder.FolderEntry] = {entry.relative_path: entry for entry in entries}
        scan_files = [entry for entry in entries if entry.is_file]
        self._progress(workspace_id, generation, state="committing", discovered=len(scan_files))
        # Unlocked snapshot: what existed when the scan started. Only rows unchanged since then may
        # be deleted or used as move sources (a foreground write after this point is newer).
        snapshot = {row["rel_path"]: row for row in self.store.list_external_files(workspace_id) if row.get("rel_path")}
        counts = {"created": 0, "modified": 0, "moved": 0, "deleted": 0, "unchanged": 0}
        batch = max(1, int(getattr(self.settings, "scan_commit_batch", 50) or 50))

        # 1. Folders, parents before children (short batches).
        folders = sorted((item for item in entries if not item.is_file),
                         key=lambda item: (item.relative_path.count("/"), item.relative_path))
        folder_rows: Dict[str, str] = {}
        for start in range(0, len(folders), batch):
            part = folders[start:start + batch]
            with self._commit(workspace_id, generation):
                live = self.store.external_files_by_rel_paths(workspace_id, [entry.relative_path for entry in part])
                for entry in part:
                    rel = entry.relative_path
                    parent_id = folder_rows.get(_dirname(rel) or "")
                    row = live.get(rel)
                    if row is None or row["kind"] != FileKind.FOLDER.value:
                        folder_rows[rel] = self._insert_row(workspace_id, rel, FileKind.FOLDER, parent_id,
                                                            size=0, digest=None, mtime=entry.mtime)
                        counts["created"] += 1
                        continue
                    if row["parent_id"] != parent_id or row["name"] != _basename(rel):
                        self.store.update_file(workspace_id, row["file_id"], {
                            "parent_id": parent_id, "name": _basename(rel),
                            "updated_at": self.clock(), "synced_at": self.clock()})
                        counts["moved"] += 1
                    folder_rows[rel] = row["file_id"]

        # 2. Move candidates: rows of the snapshot whose path vanished from a complete scan.
        by_hash: Dict[str, List[Dict[str, Any]]] = {}
        if not partial_scan:
            for rel, row in snapshot.items():
                if rel not in scan and row["kind"] == FileKind.FILE.value and row.get("content_hash"):
                    by_hash.setdefault(row["content_hash"], []).append(row)

        # 3. Files: hash outside the lock, commit in short batches.
        file_limit = int(self.settings.max_files_per_workspace)
        registered = 0  # scan entries actually reconciled into metadata (quota / hash skips excluded)
        for start in range(0, len(scan_files), batch):
            chunk = scan_files[start:start + batch]
            hashed: Dict[str, Optional[Tuple[str, int]]] = {}
            for entry in chunk:
                row = snapshot.get(entry.relative_path)
                if row is not None and row["kind"] == FileKind.FILE.value and row.get("content_hash") \
                        and int(row.get("size_bytes") or 0) == entry.size_bytes and row.get("ext_mtime") == entry.mtime:
                    continue  # unchanged fast path, no hash needed
                hashed[entry.relative_path] = self._hash(root, entry, errors)
            with self._commit(workspace_id, generation):
                wanted = [entry.relative_path for entry in chunk]
                wanted += [cand.get("rel_path") or "" for group in by_hash.values() for cand in group]
                live = self.store.external_files_by_rel_paths(workspace_id, wanted)
                live_files = None
                for entry in chunk:
                    rel = entry.relative_path
                    row = live.get(rel)
                    if row is not None and row["kind"] == FileKind.FILE.value:
                        before = snapshot.get(rel)
                        # A precomputed hash is valid only for the revision it was computed against.
                        fresh = (before is not None and int(before.get("revision") or 0) == int(row.get("revision") or 0))
                        counts[self._refresh_existing(workspace, row, entry,
                                                      precomputed=hashed.get(rel) if fresh else None)] += 1
                        registered += 1
                        continue
                    if live_files is None:
                        live_files = self.store.count_files(workspace_id, kind=FileKind.FILE.value)
                    if live_files >= file_limit:
                        errors.append({"path": rel, "code": "file_limit"})
                        continue
                    pre = hashed.get(rel) if rel in hashed else self._hash(root, entry, errors)
                    if pre is None:
                        continue
                    digest = pre[0]
                    moved_from = self._take_move_candidate(by_hash, digest)
                    if moved_from is not None:
                        current = live.get(moved_from.get("rel_path") or "")
                        if (current is None or current["file_id"] != moved_from["file_id"]
                                or int(current.get("revision") or 0) != int(moved_from.get("revision") or 0)
                                or folder.existing_rel_paths(root, [moved_from.get("rel_path") or ""])):
                            moved_from = None  # changed or re-created meanwhile: not a move
                    if moved_from is not None:
                        parent_id = folder_rows.get(_dirname(rel) or "") or self._parent_id(workspace_id, live, rel)
                        self.store.update_file(workspace_id, moved_from["file_id"], {
                            "parent_id": parent_id, "name": _basename(rel), "rel_path": rel,
                            "ext_mtime": entry.mtime, "synced_at": self.clock(), "updated_at": self.clock()})
                        self.manager._emit(workspace_id, moved_from["file_id"], "filesystem.changed",
                                           int(moved_from["revision"]),
                                           {"change": "moved", "path": rel, "from": moved_from.get("rel_path")})
                        counts["moved"] += 1
                        registered += 1
                        live.pop(moved_from.get("rel_path") or "", None)
                        snapshot.pop(moved_from.get("rel_path") or "", None)
                        live[rel] = {**moved_from, "rel_path": rel}
                        continue
                    parent_id = folder_rows.get(_dirname(rel) or "") or self._parent_id(workspace_id, live, rel)
                    file_id = self._insert_row(workspace_id, rel, FileKind.FILE, parent_id,
                                               size=entry.size_bytes, digest=digest, mtime=entry.mtime)
                    live_files += 1
                    counts["created"] += 1
                    registered += 1
                    live[rel] = {"file_id": file_id, "kind": FileKind.FILE.value, "rel_path": rel,
                                 "parent_id": parent_id, "revision": 1}
            self._progress(workspace_id, generation, committed=registered)

        # 4. Deletions: only rows unchanged since the snapshot, absent from a complete scan AND
        #    absent on disk right now (never inferred from a partial scan or from mtime).
        if not partial_scan:
            with self._commit(workspace_id, generation):
                live = self._live_rows(workspace_id)
                gone = [rel for rel, row in live.items()
                        if rel not in scan and row["kind"] == FileKind.FILE.value
                        and rel in snapshot and int(snapshot[rel].get("revision") or 0) == int(row.get("revision") or 0)]
                present = folder.existing_rel_paths(root, gone)
                for rel in gone:
                    if rel in present:
                        continue
                    self._delete_row(workspace_id, live[rel], scan)
                    counts["deleted"] += 1
                # Folder rows with no scanned path, nothing on disk and no live children are removed too.
                folder_gone = sorted((rel for rel, row in live.items()
                                      if row["kind"] == FileKind.FOLDER.value and rel not in scan and rel in snapshot),
                                     key=lambda item: item.count("/"), reverse=True)
                present = folder.existing_rel_paths(root, folder_gone)
                for rel in folder_gone:
                    row = live[rel]
                    if rel in present or self.store.list_files(workspace_id, parent_id=row["file_id"]):
                        continue
                    self.store.soft_delete_file(workspace_id, row["file_id"], self.clock())
                    self.manager._emit(workspace_id, row["file_id"], "file.deleted", int(row.get("revision") or 0))
                    counts["deleted"] += 1

        finished = self.clock()
        return WorkspaceSyncResult(
            workspace_id=workspace_id,
            full=full,
            scanned=len(scan_files),
            created=counts["created"],
            modified=counts["modified"],
            moved=counts["moved"],
            deleted=counts["deleted"],
            unchanged=counts["unchanged"],
            errors=errors[:50],
            started_at=started,
            finished_at=finished,
        )

    def _live_rows(self, workspace_id: str) -> Dict[str, Dict[str, Any]]:
        return {row["rel_path"]: row for row in self.store.list_external_files(workspace_id) if row.get("rel_path")}

    def _parent_id(self, workspace_id: str, live: Dict[str, Dict[str, Any]], rel: str) -> Optional[str]:
        parent = _dirname(rel)
        if not parent:
            return None
        row = live.get(parent) or self.store.get_file_by_rel_path(workspace_id, parent)
        return row["file_id"] if row is not None and row["kind"] == FileKind.FOLDER.value else None

    def _hash(self, root: Path, entry: folder.FolderEntry, errors: List[dict]) -> Optional[Tuple[str, int]]:
        try:
            return folder.hash_relative(root, entry.relative_path, max_bytes=self.settings.max_file_bytes)
        except folder.FolderError as exc:
            errors.append({"path": entry.relative_path, "code": exc.code})
            return None

    def register_path(self, workspace: Dict[str, Any], rel: str) -> Optional[str]:
        """FIX-11 on-demand registration: one file the scan has not reached yet, through the same
        root/path/exclusion gate as the scan. Returns the file_id (existing or new) or None."""

        workspace_id = workspace["workspace_id"]
        root = self.manager._root_path(workspace)
        entry = folder.stat_relative(root, rel, excludes=self.settings.scan_excludes)
        if entry is None:
            return None
        digest, size = folder.hash_relative(root, entry.relative_path, max_bytes=self.settings.max_file_bytes)
        with self.workspace_lock(workspace_id):
            record = self.store.get_workspace(workspace_id)
            if record is None or record.get("lifecycle_state") != "open":
                return None
            existing = self.store.get_file_by_rel_path(workspace_id, entry.relative_path)
            if existing is not None:
                return existing["file_id"] if existing["kind"] == FileKind.FILE.value else None
            if self.store.count_files(workspace_id, kind=FileKind.FILE.value) >= int(self.settings.max_files_per_workspace):
                return None
            parent_id = self.manager._ensure_folder_rows(workspace_id, _dirname(entry.relative_path) or "")
            return self._insert_row(workspace_id, entry.relative_path, FileKind.FILE, parent_id,
                                    size=size, digest=digest, mtime=entry.mtime)

    # ------------------------------------------------------------------ helpers
    def _refresh_existing(
        self, workspace: Dict[str, Any], row: Dict[str, Any], entry: folder.FolderEntry,
        precomputed: Optional[Tuple[str, int]] = None,
    ) -> str:
        workspace_id = workspace["workspace_id"]
        root = Path(workspace["root_path"] or "")
        stamp = self.clock()
        # Fast path: unchanged size and mtime need no hashing or per-file SQLite write storm
        # (WO-B01-S04-NATIVE-HF01 / WP-08).
        if row.get("content_hash") and int(row.get("size_bytes") or 0) == entry.size_bytes and row.get("ext_mtime") == entry.mtime:
            return "unchanged"
        try:
            if precomputed is not None:
                digest, size = precomputed
            else:
                digest, size = folder.hash_relative(root, entry.relative_path, max_bytes=self.settings.max_file_bytes)
        except folder.FolderError as exc:
            if exc.code == "file_too_large":
                self.store.update_file(
                    workspace_id,
                    row["file_id"],
                    {"size_bytes": entry.size_bytes, "ext_mtime": entry.mtime, "synced_at": stamp},
                )
                self.store.mark_index_status(workspace_id, row["file_id"], IndexState.FAILED.value, error="file_too_large", at=stamp)
                return "unchanged"
            return "unchanged"
        if row.get("content_hash") == digest:
            self.store.update_file(
                workspace_id,
                row["file_id"],
                {"size_bytes": size, "ext_mtime": entry.mtime, "synced_at": stamp},
            )
            return "unchanged"

        revision = int(row["revision"]) + 1
        self.store.add_revision(
            {
                "file_id": row["file_id"],
                "workspace_id": workspace_id,
                "revision": revision,
                "content_hash": digest,
                "size_bytes": size,
                "blob_key": "external",
                "parser_version": None,
                "created_at": stamp,
            }
        )
        self.store.cancel_jobs_for_file(row["file_id"], stamp, reason="file_changed")
        self.store.delete_chunks(row["file_id"])
        self.store.update_file(
            workspace_id,
            row["file_id"],
            {
                "size_bytes": size,
                "content_hash": digest,
                "revision": revision,
                "index_status": IndexState.PENDING.value,
                "index_error": None,
                "index_updated_at": stamp,
                "ext_mtime": entry.mtime,
                "synced_at": stamp,
                "updated_at": stamp,
            },
        )
        self.manager._prune_revisions(workspace["tenant_id"], workspace_id, row["file_id"], origin="external")
        self.manager._emit(workspace_id, row["file_id"], "filesystem.changed", revision, {"change": "modified", "path": entry.relative_path})
        self.manager._emit(workspace_id, row["file_id"], "file.updated", revision)
        self.manager._notify_file(workspace_id, row["file_id"])
        return "modified"

    @staticmethod
    def _take_move_candidate(
        by_hash: Dict[str, List[Dict[str, Any]]], digest: str
    ) -> Optional[Dict[str, Any]]:
        candidates = by_hash.get(digest)
        if not candidates or len(candidates) != 1:
            return None
        return candidates.pop(0)

    def _insert_row(
        self,
        workspace_id: str,
        rel_path: str,
        kind: FileKind,
        parent_id: Optional[str],
        *,
        size: int,
        digest: Optional[str],
        mtime: Optional[float],
    ) -> str:
        stamp = self.clock()
        file_id = "wf_" + secrets.token_hex(6)
        name = _basename(rel_path)
        record = {
            "file_id": file_id,
            "workspace_id": workspace_id,
            "parent_id": parent_id,
            "kind": kind.value,
            "name": name,
            "mime_type": mimetypes.guess_type(name)[0] if kind is FileKind.FILE else None,
            "size_bytes": int(size),
            "content_hash": digest,
            "revision": 1,
            "index_status": IndexState.PENDING.value if kind is FileKind.FILE else None,
            "index_error": None,
            "index_updated_at": stamp if kind is FileKind.FILE else None,
            "created_at": stamp,
            "updated_at": stamp,
            "deleted_at": None,
            "origin": "external",
            "rel_path": rel_path,
            "ext_mtime": mtime,
            "synced_at": stamp,
        }
        try:
            self.store.insert_file(record)
        except sqlite3.IntegrityError:
            # A concurrent writer already created this path; keep that row instead of failing.
            existing = self.store.find_file_by_name(workspace_id, parent_id, name)
            if existing is None:
                raise
            return existing["file_id"]
        if kind is FileKind.FILE and digest:
            self.store.add_revision(
                {
                    "file_id": file_id,
                    "workspace_id": workspace_id,
                    "revision": 1,
                    "content_hash": digest,
                    "size_bytes": int(size),
                    "blob_key": "external",
                    "parser_version": None,
                    "created_at": stamp,
                }
            )
        self.manager._emit(workspace_id, file_id, "filesystem.changed", 1, {"change": "created", "path": rel_path})
        self.manager._emit(workspace_id, file_id, "file.created", 1)
        if kind is FileKind.FILE:
            self.manager._notify_file(workspace_id, file_id)
        return file_id

    def _delete_row(self, workspace_id: str, row: Dict[str, Any], scan: Dict[str, folder.FolderEntry]) -> None:
        stamp = self.clock()
        self.store.cancel_jobs_for_file(row["file_id"], stamp, reason="file_deleted")
        self.store.delete_chunks(row["file_id"])
        self.store.delete_revisions(row["file_id"])
        self.store.soft_delete_file(workspace_id, row["file_id"], stamp)
        self.manager._emit(
            workspace_id,
            row["file_id"],
            "filesystem.changed",
            int(row.get("revision") or 0),
            {"change": "deleted", "path": row.get("rel_path")},
        )
        self.manager._emit(workspace_id, row["file_id"], "file.deleted", int(row.get("revision") or 0))
        _ = scan
