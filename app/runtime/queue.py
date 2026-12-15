"""WO-B01-S05-UAT-HF01 (WP-C / WP-D) · Persistent Session Message Queue.

Single authoritative SQLite WAL table (`session_message_queue`) stored inside the
existing AGCore persistence database (`workspace.db` / `AGCORE_STATE_DIR`).
- Additive-only schema (`CREATE TABLE IF NOT EXISTS`), zero existing table changes.
- Max 5 pending items per session (including PAUSED and ADMISSION_UNKNOWN).
- Atomic `BEGIN IMMEDIATE` idempotent enqueue keyed by `(scope, session_id, client_request_id)`.
- Restart-safe: `recover_on_restart()` transitions leftover QUEUED -> PAUSED and
  SENDING -> ACCEPTED (if run_id present) or ADMISSION_UNKNOWN (never auto-executes).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

QueueState = Literal[
    "QUEUED",
    "SENDING",
    "ACCEPTED",
    "SEND_FAILED",
    "PAUSED",
    "REMOVED",
    "ADMISSION_UNKNOWN",
]

MAX_PENDING_PER_SESSION = 5
PENDING_STATES = ("QUEUED", "SENDING", "PAUSED", "ADMISSION_UNKNOWN")


class QueueError(RuntimeError):
    def __init__(self, code: str, message: str, *, status: int = 409, context: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.context = context or {}


def _default_db_path() -> Path:
    ws_db = os.environ.get("AGCORE_WORKSPACE_DB_PATH")
    if ws_db:
        return Path(ws_db)
    state_dir = os.environ.get("AGCORE_STATE_DIR")
    if state_dir:
        return Path(state_dir) / "workspace.db"
    return Path(__file__).resolve().parents[2] / "data" / "workspace.db"


class SessionMessageQueue:
    """SQLite WAL authoritative queue for per-session serialized root-run admission."""

    def __init__(self, db_path: Optional[Path] = None):
        self.path = Path(db_path) if db_path is not None else _default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()
        self.recover_on_restart()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS session_message_queue (
                    queue_item_id TEXT PRIMARY KEY,
                    client_request_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    service_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    workspace_id TEXT,
                    message TEXT NOT NULL,
                    context_refs_json TEXT NOT NULL DEFAULT '[]',
                    workflow_json TEXT,
                    skill_selection_json TEXT,
                    definition_revision TEXT,
                    enqueue_order INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    run_id TEXT,
                    error_code TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(tenant_id, owner_id, service_id, session_id, client_request_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_smq_scope_session_order
                ON session_message_queue (tenant_id, owner_id, service_id, session_id, enqueue_order)
                """
            )

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "queue_item_id": row["queue_item_id"],
            "client_request_id": row["client_request_id"],
            "tenant_id": row["tenant_id"],
            "owner_id": row["owner_id"],
            "service_id": row["service_id"],
            "session_id": row["session_id"],
            "workspace_id": row["workspace_id"],
            "message": row["message"],
            "context_refs": json.loads(row["context_refs_json"] or "[]"),
            "workflow": json.loads(row["workflow_json"]) if row["workflow_json"] else None,
            "skill_selection": json.loads(row["skill_selection_json"]) if row["skill_selection_json"] else None,
            "definition_revision": row["definition_revision"],
            "enqueue_order": row["enqueue_order"],
            "state": row["state"],
            "run_id": row["run_id"],
            "error_code": row["error_code"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def recover_on_restart(self) -> Dict[str, int]:
        """WP-C §9.6: Never auto-execute leftover items after backend/runtime restart."""
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur_q = conn.execute(
                    "UPDATE session_message_queue SET state='PAUSED', error_code='paused_after_restart', updated_at=? "
                    "WHERE state='QUEUED'",
                    (now,),
                )
                cur_sa = conn.execute(
                    "UPDATE session_message_queue SET state='ACCEPTED', updated_at=? "
                    "WHERE state='SENDING' AND run_id IS NOT NULL AND run_id != ''",
                    (now,),
                )
                cur_su = conn.execute(
                    "UPDATE session_message_queue SET state='ADMISSION_UNKNOWN', "
                    "error_code='admission_unknown_after_restart', updated_at=? "
                    "WHERE state='SENDING' AND (run_id IS NULL OR run_id = '')",
                    (now,),
                )
                conn.execute("COMMIT")
                return {
                    "paused": cur_q.rowcount,
                    "recovered_accepted": cur_sa.rowcount,
                    "marked_unknown": cur_su.rowcount,
                }
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def enqueue(
        self,
        *,
        scope: Any,
        session_id: str,
        client_request_id: str,
        message: str,
        workspace_id: Optional[str] = None,
        context_refs: Optional[List[str]] = None,
        workflow: Optional[Dict[str, Any]] = None,
        skill_selection: Optional[Dict[str, Any]] = None,
        definition_revision: Optional[str] = None,
    ) -> tuple[Dict[str, Any], bool]:
        """Atomically enqueue a message or return the existing idempotent item.

        Returns `(item, created)`.
        """
        if not client_request_id or not client_request_id.strip():
            raise QueueError("invalid_client_request_id", "client_request_id is required.", status=422)
        if not message or not message.strip():
            raise QueueError("empty_message", "Message cannot be empty.", status=422)

        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM session_message_queue "
                    "WHERE tenant_id=? AND owner_id=? AND service_id=? AND session_id=? AND client_request_id=?",
                    (scope.tenant_id, scope.owner_id, scope.service_id, session_id, client_request_id),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    return self._row_to_dict(existing), False

                pending_count = conn.execute(
                    "SELECT COUNT(*) FROM session_message_queue "
                    "WHERE tenant_id=? AND owner_id=? AND service_id=? AND session_id=? "
                    "AND state IN ('QUEUED','SENDING','PAUSED','ADMISSION_UNKNOWN')",
                    (scope.tenant_id, scope.owner_id, scope.service_id, session_id),
                ).fetchone()[0]
                if pending_count >= MAX_PENDING_PER_SESSION:
                    conn.execute("ROLLBACK")
                    raise QueueError(
                        "queue_capacity_exceeded",
                        f"Session queue limit ({MAX_PENDING_PER_SESSION}) reached. Wait or remove a queued message.",
                        status=409,
                        context={"max_pending": MAX_PENDING_PER_SESSION, "pending": pending_count},
                    )

                max_ord = conn.execute(
                    "SELECT COALESCE(MAX(enqueue_order), 0) FROM session_message_queue "
                    "WHERE tenant_id=? AND owner_id=? AND service_id=? AND session_id=?",
                    (scope.tenant_id, scope.owner_id, scope.service_id, session_id),
                ).fetchone()[0]

                item_id = f"q_{uuid.uuid4().hex[:16]}"
                conn.execute(
                    """
                    INSERT INTO session_message_queue (
                        queue_item_id, client_request_id, tenant_id, owner_id, service_id,
                        session_id, workspace_id, message, context_refs_json, workflow_json,
                        skill_selection_json, definition_revision, enqueue_order, state,
                        run_id, error_code, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED', NULL, NULL, ?, ?)
                    """,
                    (
                        item_id, client_request_id, scope.tenant_id, scope.owner_id, scope.service_id,
                        session_id, workspace_id, message,
                        json.dumps(list(context_refs or []), ensure_ascii=False),
                        json.dumps(workflow, ensure_ascii=False) if workflow is not None else None,
                        json.dumps(skill_selection, ensure_ascii=False) if skill_selection is not None else None,
                        definition_revision, int(max_ord) + 1, now, now,
                    ),
                )
                row = conn.execute("SELECT * FROM session_message_queue WHERE queue_item_id=?", (item_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row), True
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def list_session(self, *, scope: Any, session_id: str, include_terminal: bool = False) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if include_terminal:
                rows = conn.execute(
                    "SELECT * FROM session_message_queue "
                    "WHERE tenant_id=? AND owner_id=? AND service_id=? AND session_id=? "
                    "ORDER BY enqueue_order ASC",
                    (scope.tenant_id, scope.owner_id, scope.service_id, session_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM session_message_queue "
                    "WHERE tenant_id=? AND owner_id=? AND service_id=? AND session_id=? "
                    "AND state IN ('QUEUED','SENDING','PAUSED','ADMISSION_UNKNOWN','SEND_FAILED') "
                    "ORDER BY enqueue_order ASC",
                    (scope.tenant_id, scope.owner_id, scope.service_id, session_id),
                ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def claim_next(self, *, scope: Any, session_id: str) -> Optional[Dict[str, Any]]:
        """Atomically claim the next QUEUED item for `session_id` if queue is RUNNABLE."""
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                blocked = conn.execute(
                    "SELECT COUNT(*) FROM session_message_queue "
                    "WHERE tenant_id=? AND owner_id=? AND service_id=? AND session_id=? "
                    "AND state IN ('SENDING','PAUSED','ADMISSION_UNKNOWN')",
                    (scope.tenant_id, scope.owner_id, scope.service_id, session_id),
                ).fetchone()[0]
                if blocked > 0:
                    conn.execute("COMMIT")
                    return None
                row = conn.execute(
                    "SELECT * FROM session_message_queue "
                    "WHERE tenant_id=? AND owner_id=? AND service_id=? AND session_id=? "
                    "AND state='QUEUED' ORDER BY enqueue_order ASC LIMIT 1",
                    (scope.tenant_id, scope.owner_id, scope.service_id, session_id),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                conn.execute(
                    "UPDATE session_message_queue SET state='SENDING', updated_at=? WHERE queue_item_id=?",
                    (now, row["queue_item_id"]),
                )
                updated = conn.execute(
                    "SELECT * FROM session_message_queue WHERE queue_item_id=?",
                    (row["queue_item_id"],),
                ).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(updated)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def mark_accepted(self, queue_item_id: str, run_id: str) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE session_message_queue SET state='ACCEPTED', run_id=?, error_code=NULL, updated_at=? "
                    "WHERE queue_item_id=? AND state='SENDING'",
                    (run_id, now, queue_item_id),
                )
                row = conn.execute("SELECT * FROM session_message_queue WHERE queue_item_id=?", (queue_item_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row) if row else None
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def mark_failed(self, queue_item_id: str, error_code: str, *, unknown: bool = False) -> Optional[Dict[str, Any]]:
        now = time.time()
        new_state = "ADMISSION_UNKNOWN" if unknown else "SEND_FAILED"
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE session_message_queue SET state=?, error_code=?, updated_at=? "
                    "WHERE queue_item_id=? AND state='SENDING'",
                    (new_state, error_code, now, queue_item_id),
                )
                row = conn.execute("SELECT * FROM session_message_queue WHERE queue_item_id=?", (queue_item_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row) if row else None
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def pause_session(self, *, scope: Any, session_id: str, reason: str) -> int:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE session_message_queue SET state='PAUSED', error_code=?, updated_at=? "
                    "WHERE tenant_id=? AND owner_id=? AND service_id=? AND session_id=? AND state='QUEUED'",
                    (reason, now, scope.tenant_id, scope.owner_id, scope.service_id, session_id),
                )
                conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def resume_session(self, *, scope: Any, session_id: str) -> int:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE session_message_queue SET state='QUEUED', error_code=NULL, updated_at=? "
                    "WHERE tenant_id=? AND owner_id=? AND service_id=? AND session_id=? AND state='PAUSED'",
                    (now, scope.tenant_id, scope.owner_id, scope.service_id, session_id),
                )
                conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def remove_item(self, *, scope: Any, session_id: str, queue_item_id: str) -> Dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM session_message_queue "
                    "WHERE queue_item_id=? AND tenant_id=? AND owner_id=? AND service_id=? AND session_id=?",
                    (queue_item_id, scope.tenant_id, scope.owner_id, scope.service_id, session_id),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise QueueError("queue_item_not_found", queue_item_id, status=404)
                if row["state"] not in ("QUEUED", "PAUSED", "SEND_FAILED", "ADMISSION_UNKNOWN"):
                    conn.execute("ROLLBACK")
                    raise QueueError("queue_item_not_removable", f"Cannot remove item in state {row['state']}", status=409)
                conn.execute(
                    "UPDATE session_message_queue SET state='REMOVED', updated_at=? WHERE queue_item_id=?",
                    (now, queue_item_id),
                )
                updated = conn.execute(
                    "SELECT * FROM session_message_queue WHERE queue_item_id=?", (queue_item_id,),
                ).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(updated)
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def cancel_session_queue(self, *, scope: Any, session_id: str, reason: str = "session_cancelled") -> int:
        """WP-C §9.7: Fail-closed cancel all pending queue items on workspace rebind or session deletion."""
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE session_message_queue SET state='REMOVED', error_code=?, updated_at=? "
                    "WHERE tenant_id=? AND owner_id=? AND service_id=? AND session_id=? "
                    "AND state IN ('QUEUED','PAUSED','ADMISSION_UNKNOWN','SEND_FAILED')",
                    (reason, now, scope.tenant_id, scope.owner_id, scope.service_id, session_id),
                )
                conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                conn.execute("ROLLBACK")
                raise


_queue_singleton: Optional[SessionMessageQueue] = None
_queue_lock = threading.Lock()


def get_session_queue() -> SessionMessageQueue:
    global _queue_singleton
    with _queue_lock:
        if _queue_singleton is None or _queue_singleton.path != _default_db_path():
            _queue_singleton = SessionMessageQueue()
        return _queue_singleton
