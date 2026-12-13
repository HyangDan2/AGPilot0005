"""Session attachment registry (WO-B01-S02 U2.1, Contract Lock §3 / §16.5).

One row per upload of one conversation, stored in the existing conversation archive
database (P-3). The registry is the authority on whether an attachment may still be read:
REST reads, the AGTools adapter, run admission and attachment search all ask it.

* ``upload_state``: ``uploading`` → ``stored`` | ``rejected`` | ``interrupted``.
  An ``uploading`` row of an earlier process (other ``boot_id``) is ``interrupted``; a row of
  this process is still in flight and is never failed by a list call.
* ``parse_status`` mirrors AGTools verbatim (queued, processing, completed, failed, deleting,
  deleted). Only ``completed`` is readable.
* ``lifecycle``: ``active`` ↔ ``detached`` → ``deleted``.
* ``physical_delete``: ``not_requested`` → ``pending`` → ``completed`` | ``failed``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from app.core.session_attachments import ATTACHMENT_PREFIX

BOOT_ID = uuid.uuid4().hex

UPLOAD_STATES = ("uploading", "stored", "rejected", "interrupted")
PARSE_STATUSES = ("queued", "processing", "completed", "failed", "deleting", "deleted")
LIFECYCLES = ("active", "detached", "deleted")
PHYSICAL_DELETE = ("not_requested", "pending", "completed", "failed")

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_attachment(
  row_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL, service_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
  attachment_id TEXT, upstream_document_id TEXT,
  display_name TEXT NOT NULL, size_bytes INTEGER NOT NULL DEFAULT 0, detected_type TEXT NOT NULL DEFAULT '',
  sha256 TEXT NOT NULL DEFAULT '',
  upload_state TEXT NOT NULL, parse_status TEXT, lifecycle TEXT NOT NULL DEFAULT 'active',
  physical_delete TEXT NOT NULL DEFAULT 'not_requested', delete_detail TEXT,
  orphan_untracked INTEGER NOT NULL DEFAULT 0, origin TEXT NOT NULL DEFAULT 'upload',
  boot_id TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL, deleted_at REAL,
  UNIQUE(tenant_id, owner_id, service_id, conversation_id, attachment_id));
CREATE INDEX IF NOT EXISTS session_attachment_scope
  ON session_attachment(tenant_id, owner_id, service_id, conversation_id, created_at);
"""

_PUBLIC_FIELDS = (
    "attachment_id", "display_name", "size_bytes", "detected_type", "sha256", "upload_state", "parse_status",
    "lifecycle", "physical_delete", "orphan_untracked", "origin", "created_at", "updated_at", "deleted_at",
)


# WO-B01-S02 U2.4 (§7): one mapping from a registry refusal to the canonical error code.
ATTACHMENT_REASON_CODES = {
    "attachment_detached": ("stale_reference", False),
    "attachment_deleted": ("stale_reference", False),
    "attachment_upload_uploading": ("index_not_ready", True),
    "attachment_upload_rejected": ("file_not_found", False),
    "attachment_upload_interrupted": ("file_not_found", False),
}


def attachment_error(reason: str) -> tuple[str, bool]:
    """``(code, retryable)`` for an ``AttachmentUnavailable.reason``."""
    return ATTACHMENT_REASON_CODES.get(reason, ("file_not_found", False))


class AttachmentUnavailable(ValueError):
    """The attachment exists in this conversation but may not be read (detached, deleted, not parsed)."""

    def __init__(self, reason: str, attachment_id: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.attachment_id = attachment_id


def _key(scope: Any, conversation_id: str) -> tuple:
    return (scope.tenant_id, scope.owner_id, scope.service_id, conversation_id)


class AttachmentRegistry:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    # ------------------------------------------------------------------ writes
    def begin_upload(self, scope: Any, conversation_id: str, *, display_name: str, size_bytes: int,
                     detected_type: str, sha256: str) -> str:
        row_id = "upl-" + uuid.uuid4().hex
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO session_attachment(row_id, tenant_id, owner_id, service_id, conversation_id,"
                " display_name, size_bytes, detected_type, sha256, upload_state, boot_id, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,'uploading',?,?,?)",
                (row_id, *_key(scope, conversation_id), display_name, size_bytes, detected_type, sha256,
                 BOOT_ID, now, now),
            )
        return row_id

    def finish_upload(self, row_id: str, *, upstream_document_id: str, parse_status: Optional[str]) -> Dict[str, Any]:
        """Bind the AGTools ID. A second row for the same upstream ID in this scope is refused."""
        attachment_id = ATTACHMENT_PREFIX + upstream_document_id
        status = parse_status if parse_status in PARSE_STATUSES else "queued"
        with self._lock, self._connect() as conn:
            try:
                conn.execute(
                    "UPDATE session_attachment SET attachment_id=?, upstream_document_id=?, upload_state='stored',"
                    " parse_status=?, updated_at=? WHERE row_id=?",
                    (attachment_id, upstream_document_id, status, time.time(), row_id),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("attachment_registry_conflict") from exc
            return self._row(conn, "row_id=?", (row_id,))

    def fail_upload(self, row_id: str, state: str, detail: str = "") -> None:
        assert state in ("rejected", "interrupted")
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE session_attachment SET upload_state=?, orphan_untracked=?, delete_detail=?, updated_at=?"
                " WHERE row_id=? AND upload_state='uploading'",
                (state, 1 if state == "interrupted" else 0, detail[:200] or None, time.time(), row_id),
            )

    def adopt_legacy(self, scope: Any, conversation_id: str, attachment_id: str, *, display_name: str,
                     parse_status: Optional[str]) -> Dict[str, Any]:
        """Register a pre-registry upload that AGTools proved to own (derived-tenant probe).

        Insert-if-absent: an existing row, including a ``deleted`` tombstone, always wins, so a
        migration can neither duplicate a row nor resurrect a deleted attachment.
        """
        now = time.time()
        status = parse_status if parse_status in PARSE_STATUSES else "queued"
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO session_attachment(row_id, tenant_id, owner_id, service_id, conversation_id,"
                " attachment_id, upstream_document_id, display_name, upload_state, parse_status, origin, boot_id,"
                " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,'stored',?,'legacy',?,?,?)",
                ("leg-" + uuid.uuid4().hex, *_key(scope, conversation_id), attachment_id,
                 attachment_id.removeprefix(ATTACHMENT_PREFIX), display_name[:240], status, BOOT_ID, now, now),
            )
            return self._row(conn, *self._by_id(scope, conversation_id, attachment_id))

    def set_parse_status(self, scope: Any, conversation_id: str, attachment_id: str, status: str) -> None:
        if status not in PARSE_STATUSES:
            return
        with self._lock, self._connect() as conn:
            where, args = self._by_id(scope, conversation_id, attachment_id)
            conn.execute(f"UPDATE session_attachment SET parse_status=?, updated_at=? WHERE {where}"
                         " AND lifecycle != 'deleted'", (status, time.time(), *args))

    def set_lifecycle(self, scope: Any, conversation_id: str, attachment_id: str, lifecycle: str) -> Dict[str, Any]:
        """``active`` ↔ ``detached``. A deleted attachment cannot come back."""
        assert lifecycle in ("active", "detached")
        with self._lock, self._connect() as conn:
            where, args = self._by_id(scope, conversation_id, attachment_id)
            row = self._row(conn, where, args)
            if row is None:
                raise LookupError("attachment_not_found")
            if row["lifecycle"] == "deleted":
                raise PermissionError("attachment_deleted")
            conn.execute(f"UPDATE session_attachment SET lifecycle=?, updated_at=? WHERE {where}",
                         (lifecycle, time.time(), *args))
            return self._row(conn, where, args)

    def mark_deleted(self, scope: Any, conversation_id: str, attachment_id: str) -> Dict[str, Any]:
        """Revoke first: from here every read path refuses the attachment."""
        now = time.time()
        with self._lock, self._connect() as conn:
            where, args = self._by_id(scope, conversation_id, attachment_id)
            conn.execute(
                "UPDATE session_attachment SET lifecycle='deleted', deleted_at=COALESCE(deleted_at, ?),"
                " physical_delete=CASE WHEN physical_delete='completed' THEN 'completed' ELSE 'pending' END,"
                f" updated_at=? WHERE {where}", (now, now, *args))
            return self._row(conn, where, args)

    def record_physical_delete(self, scope: Any, conversation_id: str, attachment_id: str, state: str,
                               detail: Dict[str, Any]) -> Dict[str, Any]:
        assert state in ("pending", "completed", "failed")
        with self._lock, self._connect() as conn:
            where, args = self._by_id(scope, conversation_id, attachment_id)
            conn.execute(
                "UPDATE session_attachment SET physical_delete=?, delete_detail=?,"
                " parse_status=CASE WHEN ?='completed' THEN 'deleted' ELSE parse_status END, updated_at=?"
                f" WHERE {where}", (state, json.dumps(detail, sort_keys=True)[:4000], state, time.time(), *args))
            return self._row(conn, where, args)

    def bind_legacy_original(self, scope: Any, conversation_id: str, attachment_id: str,
                             digest: str, size: int) -> None:
        """Bind a pre-registry upload to the immutable identity attested by AGTools."""
        with self._lock, self._connect() as conn:
            where, args = self._by_id(scope, conversation_id, attachment_id)
            conn.execute(f"UPDATE session_attachment SET sha256=?, size_bytes=? WHERE {where}"
                         " AND lifecycle='active' AND upload_state='stored' AND origin='legacy' AND sha256=''",
                         (digest, size, *args))

    # ------------------------------------------------------------------ reads
    def get(self, scope: Any, conversation_id: str, attachment_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            return self._row(conn, *self._by_id(scope, conversation_id, attachment_id))

    def list(self, scope: Any, conversation_id: str, *, include_deleted: bool = False) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM session_attachment WHERE tenant_id=? AND owner_id=? AND service_id=?"
                " AND conversation_id=? ORDER BY created_at, row_id", _key(scope, conversation_id),
            ).fetchall()
        items = [self._public(dict(row)) for row in rows]
        return items if include_deleted else [item for item in items if item["lifecycle"] != "deleted"]

    def require_readable(self, scope: Any, conversation_id: str, attachment_id: str) -> Optional[Dict[str, Any]]:
        """The read guard. ``None`` = no row (a pre-registry upload: the caller may adopt it)."""
        row = self.get(scope, conversation_id, attachment_id)
        if row is None:
            return None
        if row["lifecycle"] != "active":
            raise AttachmentUnavailable(f"attachment_{row['lifecycle']}", attachment_id)
        if row["upload_state"] != "stored":
            raise AttachmentUnavailable(f"attachment_upload_{row['upload_state']}", attachment_id)
        return row

    def readable_ids(self, scope: Any, conversation_id: str, attachment_ids: Sequence[str]) -> Dict[str, str]:
        """``{attachment_id: reason}`` for every ID that may not be read; readable IDs are absent."""
        refused: Dict[str, str] = {}
        for attachment_id in attachment_ids:
            try:
                self.require_readable(scope, conversation_id, attachment_id)
            except AttachmentUnavailable as exc:
                refused[attachment_id] = exc.reason
        return refused

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _by_id(scope: Any, conversation_id: str, attachment_id: str) -> tuple:
        return ("tenant_id=? AND owner_id=? AND service_id=? AND conversation_id=? AND attachment_id=?",
                (*_key(scope, conversation_id), attachment_id))

    def _row(self, conn: sqlite3.Connection, where: str, args: Sequence[Any]) -> Optional[Dict[str, Any]]:
        row = conn.execute(f"SELECT * FROM session_attachment WHERE {where}", tuple(args)).fetchone()
        return self._public(dict(row)) if row else None

    @staticmethod
    def _public(row: Dict[str, Any]) -> Dict[str, Any]:
        if row["upload_state"] == "uploading" and row["boot_id"] != BOOT_ID:
            # The process that started this upload is gone: the AGTools document (if any) has no
            # recorded ID, so it is an untraceable orphan, reported as such and never as cleaned.
            row = {**row, "upload_state": "interrupted", "orphan_untracked": 1}
        out = {field: row.get(field) for field in _PUBLIC_FIELDS}
        out["orphan_untracked"] = bool(out["orphan_untracked"])
        out["readable"] = (
            row["lifecycle"] == "active" and row["upload_state"] == "stored" and row.get("parse_status") == "completed"
        )
        detail = row.get("delete_detail")
        if detail and row["physical_delete"] != "not_requested":
            try:
                out["physical_delete_detail"] = json.loads(detail)
            except ValueError:
                out["physical_delete_detail"] = {"message": detail}
        elif detail:
            out["upload_detail"] = detail
        return out


_REGISTRY: Optional[AttachmentRegistry] = None
_REGISTRY_LOCK = threading.Lock()


def registry() -> AttachmentRegistry:
    """The registry lives in the conversation archive database (Contract Lock P-3)."""
    from app.runtime.conversation_archive import default_path

    global _REGISTRY
    with _REGISTRY_LOCK:
        path = default_path()
        if _REGISTRY is None or _REGISTRY.path != path:
            _REGISTRY = AttachmentRegistry(path)
        return _REGISTRY
