"""SQLite metadata store for the R2-W workspace engine.

Design notes
------------
* One SQLite database holds workspace/file metadata, revisions, index jobs, chunks, keyword
  index (FTS5) and vectors. File bodies never go in the database (see `storage.py`).
* Connections are opened per operation; WAL + busy timeout matches the AGCore tracing store.
* Every access query carries tenant/owner/service; there is no "global" file lookup.
"""
from __future__ import annotations

import json
import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

SCHEMA_VERSION = 3


def normalize_logical_name(name: str) -> Tuple[str, str]:
    """Return (NFC-normalized logical name, Unicode casefolded collision key)."""
    nfc = unicodedata.normalize("NFC", name or "")
    return nfc, nfc.casefold()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workspace (
    workspace_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    service_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- Amendment 01: folder root and connection lifecycle
    storage_provider TEXT NOT NULL DEFAULT 'server_managed',
    root_id TEXT,
    root_path TEXT,
    display_path TEXT,
    lifecycle_state TEXT NOT NULL DEFAULT 'open',
    read_only INTEGER NOT NULL DEFAULT 0,
    zero_copy INTEGER NOT NULL DEFAULT 0,
    client_handle_id TEXT,
    opened_at TEXT,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_workspace_scope ON workspace(tenant_id, owner_id, service_id, status);

CREATE TABLE IF NOT EXISTS workspace_file (
    file_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    parent_id TEXT,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    mime_type TEXT,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    index_status TEXT,
    index_error TEXT,
    index_updated_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    -- Amendment 01: zero-copy files keep their real relative path in the root
    origin TEXT NOT NULL DEFAULT 'blob',
    rel_path TEXT,
    ext_mtime REAL,
    synced_at TEXT,
    normalized_name TEXT,
    casefold_name TEXT,
    FOREIGN KEY (workspace_id) REFERENCES workspace(workspace_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_file_workspace ON workspace_file(workspace_id, parent_id, deleted_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_file_name
    ON workspace_file(workspace_id, IFNULL(parent_id, ''), name)
    WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_file_id_workspace ON workspace_file(file_id, workspace_id);

CREATE TABLE IF NOT EXISTS workspace_file_revision (
    file_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    blob_key TEXT NOT NULL,
    parser_version TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (file_id, revision),
    FOREIGN KEY (file_id) REFERENCES workspace_file(file_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS workspace_conversation_ref (
    workspace_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (workspace_id, conversation_id),
    FOREIGN KEY (workspace_id) REFERENCES workspace(workspace_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conversation_workspace_binding (
    tenant_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    service_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    workspace_id TEXT,
    PRIMARY KEY (tenant_id, owner_id, service_id, conversation_id)
);

CREATE TABLE IF NOT EXISTS workspace_artifact_ref (
    artifact_ref_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'artifact',
    file_id TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE (workspace_id, artifact_id, kind),
    FOREIGN KEY (workspace_id) REFERENCES workspace(workspace_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS workspace_event (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL,
    file_id TEXT,
    type TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    at TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_event_workspace ON workspace_event(workspace_id, event_id);

CREATE TABLE IF NOT EXISTS workspace_index_job (
    job_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    file_id TEXT NOT NULL,
    file_revision INTEGER NOT NULL,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    error_code TEXT,
    error_detail TEXT,
    content_hash TEXT,
    force INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_job_state ON workspace_index_job(state, created_at);
CREATE INDEX IF NOT EXISTS idx_job_file ON workspace_index_job(file_id, state);

CREATE TABLE IF NOT EXISTS workspace_chunk (
    chunk_id TEXT PRIMARY KEY,
    citation_id TEXT,
    workspace_id TEXT NOT NULL,
    file_id TEXT NOT NULL,
    file_revision INTEGER NOT NULL,
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    token_count INTEGER NOT NULL DEFAULT 0,
    page_number INTEGER,
    section TEXT,
    offset_start INTEGER NOT NULL DEFAULT 0,
    offset_end INTEGER NOT NULL DEFAULT 0,
    parser_version TEXT,
    chunking_version TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunk_workspace ON workspace_chunk(workspace_id);
CREATE INDEX IF NOT EXISTS idx_chunk_citation ON workspace_chunk(workspace_id, citation_id);
CREATE INDEX IF NOT EXISTS idx_chunk_file ON workspace_chunk(file_id);

CREATE VIRTUAL TABLE IF NOT EXISTS workspace_chunk_fts USING fts5(
    chunk_id UNINDEXED,
    workspace_id UNINDEXED,
    file_id UNINDEXED,
    body,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS workspace_citation (
    citation_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    file_id TEXT NOT NULL,
    file_revision INTEGER NOT NULL,
    chunk_id TEXT NOT NULL,
    file_name TEXT,
    page_number INTEGER,
    section TEXT,
    source_excerpt TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_citation_workspace ON workspace_citation(workspace_id);

CREATE TABLE IF NOT EXISTS workspace_chunk_vector (
    chunk_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    index_key TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (chunk_id, index_key)
);
CREATE INDEX IF NOT EXISTS idx_vector_workspace ON workspace_chunk_vector(workspace_id, index_key);

-- WO-R34: embeddings of exact chunk text, reused across revisions (no re-embedding of unchanged text)
CREATE TABLE IF NOT EXISTS workspace_embedding_cache (
    workspace_id TEXT NOT NULL,
    index_key TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (workspace_id, index_key, content_hash)
);

-- WO-B01-S03 U3.2: full canonical fingerprint of every index key ever used (never truncated)
CREATE TABLE IF NOT EXISTS workspace_index_identity (
    index_key TEXT PRIMARY KEY,
    fingerprint_sha256 TEXT NOT NULL,
    canonical TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workspace_watch_state (
    workspace_id TEXT PRIMARY KEY,
    last_scan_at TEXT,
    last_change_at TEXT,
    changes_total INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    watching INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);

-- Browser-picked folders (`local_browser`): the text the browser captured for indexing. The
-- server owns no path and keeps no file body; chunks are built from this text only.
CREATE TABLE IF NOT EXISTS workspace_file_capture (
    file_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (file_id, revision)
);
"""

# Columns added after the v1 schema; applied on an existing database too (idempotent).
_COLUMN_MIGRATIONS = (
    # CLOSE-03 ADDENDUM 02 R03: summary of the last completed folder scan (JSON; NULL = unknown / legacy)
    ("workspace_watch_state", "last_scan_summary", "last_scan_summary TEXT"),
    ("workspace", "storage_provider", "storage_provider TEXT NOT NULL DEFAULT 'server_managed'"),
    ("workspace", "root_id", "root_id TEXT"),
    ("workspace", "root_path", "root_path TEXT"),
    ("workspace", "display_path", "display_path TEXT"),
    ("workspace", "lifecycle_state", "lifecycle_state TEXT NOT NULL DEFAULT 'open'"),
    ("workspace", "read_only", "read_only INTEGER NOT NULL DEFAULT 0"),
    ("workspace", "zero_copy", "zero_copy INTEGER NOT NULL DEFAULT 0"),
    ("workspace", "client_handle_id", "client_handle_id TEXT"),
    ("workspace", "opened_at", "opened_at TEXT"),
    ("workspace", "closed_at", "closed_at TEXT"),
    ("workspace_file", "origin", "origin TEXT NOT NULL DEFAULT 'blob'"),
    ("workspace_file", "rel_path", "rel_path TEXT"),
    ("workspace_file", "ext_mtime", "ext_mtime REAL"),
    ("workspace_file", "synced_at", "synced_at TEXT"),
    ("workspace_file", "normalized_name", "normalized_name TEXT"),
    ("workspace_file", "casefold_name", "casefold_name TEXT"),
)

_FILE_COLUMNS = (
    "file_id",
    "workspace_id",
    "parent_id",
    "kind",
    "name",
    "mime_type",
    "size_bytes",
    "content_hash",
    "revision",
    "index_status",
    "index_error",
    "index_updated_at",
    "created_at",
    "updated_at",
    "deleted_at",
    "origin",
    "rel_path",
    "ext_mtime",
    "synced_at",
    "normalized_name",
    "casefold_name",
)


def _row(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


class WorkspaceStore:
    def __init__(self, db_path: Path | str, busy_timeout_ms: int = 5000) -> None:
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout_ms = busy_timeout_ms
        self._init_schema()

    # -- connections --------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=self.busy_timeout_ms / 1000.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA)
            self._migrate(conn)
            conn.execute(
                "INSERT INTO workspace_meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )
        finally:
            conn.close()

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Apply idempotent additive migrations (v1 -> v2 -> v3) preserving all rows, IDs, revisions & bindings."""

        for table, column, ddl in _COLUMN_MIGRATIONS:
            try:
                existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            except sqlite3.Error:  # pragma: no cover - corrupt database
                continue
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")

        rows = conn.execute(
            "SELECT file_id, name FROM workspace_file WHERE normalized_name IS NULL OR casefold_name IS NULL"
        ).fetchall()
        for row in rows:
            nfc, cf = normalize_logical_name(row["name"] or "")
            conn.execute(
                "UPDATE workspace_file SET normalized_name=?, casefold_name=? WHERE file_id=?",
                (nfc, cf, row["file_id"]),
            )
        try:
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_file_casefold_name "
                "ON workspace_file(workspace_id, IFNULL(parent_id, ''), casefold_name) "
                "WHERE deleted_at IS NULL AND origin != 'external'"
            )
        except sqlite3.IntegrityError:
            pass

    def schema_version(self) -> int:
        with self.read() as conn:
            row = conn.execute("SELECT value FROM workspace_meta WHERE key='schema_version'").fetchone()
        return int(row["value"]) if row else 0

    @staticmethod
    def _fts5_available(conn: sqlite3.Connection) -> bool:
        try:
            conn.execute("SELECT count(*) FROM workspace_chunk_fts")
            return True
        except sqlite3.Error:
            return False

    # -- workspaces ---------------------------------------------------------------
    _WORKSPACE_DEFAULTS = {
        "storage_provider": "server_managed",
        "root_id": None,
        "root_path": None,
        "display_path": None,
        "lifecycle_state": "open",
        "read_only": 0,
        "zero_copy": 0,
        "client_handle_id": None,
        "opened_at": None,
        "closed_at": None,
    }

    def create_workspace(self, record: Dict[str, Any]) -> None:
        payload = {**self._WORKSPACE_DEFAULTS, **record}
        columns = (
            "workspace_id, tenant_id, owner_id, service_id, name, description, status, revision, "
            "created_at, updated_at, storage_provider, root_id, root_path, display_path, "
            "lifecycle_state, read_only, zero_copy, client_handle_id, opened_at, closed_at"
        )
        with self.write() as conn:
            conn.execute(
                f"INSERT INTO workspace({columns}) VALUES("
                f"{', '.join(':' + c.strip() for c in columns.split(','))})",
                payload,
            )

    def get_workspace(self, workspace_id: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            return _row(conn.execute("SELECT * FROM workspace WHERE workspace_id=?", (workspace_id,)).fetchone())

    def list_workspaces(self, tenant_id: str, owner_id: str, service_id: Optional[str], include_deleted: bool = False) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM workspace WHERE tenant_id=? AND owner_id=?"
        params: List[Any] = [tenant_id, owner_id]
        if service_id is not None:
            sql += " AND service_id=?"
            params.append(service_id)
        if not include_deleted:
            sql += " AND status != 'deleted'"
        sql += " ORDER BY updated_at DESC"
        with self.read() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def list_all_workspaces(self) -> List[Dict[str, Any]]:
        with self.read() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM workspace").fetchall()]

    def count_workspaces(self, tenant_id: str, owner_id: str) -> int:
        with self.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM workspace WHERE tenant_id=? AND owner_id=? AND status != 'deleted'",
                (tenant_id, owner_id),
            ).fetchone()
        return int(row["c"])

    # -- Amendment 01: folder roots and watcher state ------------------------------
    def list_watchable_workspaces(self, limit: int = 25) -> List[Dict[str, Any]]:
        """Open, non-deleted folder-backed workspaces (the watcher's work list)."""

        with self.read() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT w.* FROM workspace w LEFT JOIN workspace_watch_state s "
                    "ON s.workspace_id=w.workspace_id WHERE w.status != 'deleted' AND w.lifecycle_state='open' "
                    "AND w.root_path IS NOT NULL AND w.root_path != '' AND w.read_only = 0 "
                    "ORDER BY s.last_scan_at ASC, w.workspace_id ASC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            ]

    def get_file_by_rel_path(self, workspace_id: str, rel_path: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            return _row(
                conn.execute(
                    "SELECT * FROM workspace_file WHERE workspace_id=? AND rel_path=? AND deleted_at IS NULL",
                    (workspace_id, rel_path),
                ).fetchone()
            )

    def external_files_by_rel_paths(self, workspace_id: str, rel_paths: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """FIX-11: the current rows of a few paths (one short query per scan commit batch)."""

        found: Dict[str, Dict[str, Any]] = {}
        paths = [rel for rel in dict.fromkeys(rel_paths) if rel]
        with self.read() as conn:
            for start in range(0, len(paths), 500):
                part = paths[start:start + 500]
                marks = ",".join("?" for _ in part)
                for r in conn.execute(
                    f"SELECT * FROM workspace_file WHERE workspace_id=? AND deleted_at IS NULL AND origin='external' "
                    f"AND rel_path IN ({marks})",
                    (workspace_id, *part),
                ).fetchall():
                    found[r["rel_path"]] = dict(r)
        return found

    def list_external_files(self, workspace_id: str) -> List[Dict[str, Any]]:
        with self.read() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM workspace_file WHERE workspace_id=? AND deleted_at IS NULL "
                    "AND origin='external' ORDER BY rel_path ASC",
                    (workspace_id,),
                ).fetchall()
            ]

    def get_watch_state(self, workspace_id: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            return _row(
                conn.execute("SELECT * FROM workspace_watch_state WHERE workspace_id=?", (workspace_id,)).fetchone()
            )

    def upsert_watch_state(self, workspace_id: str, fields: Dict[str, Any]) -> None:
        current = self.get_watch_state(workspace_id) or {}
        payload = {
            "workspace_id": workspace_id,
            "last_scan_at": fields.get("last_scan_at", current.get("last_scan_at")),
            "last_change_at": fields.get("last_change_at", current.get("last_change_at")),
            "changes_total": int(fields.get("changes_total", current.get("changes_total") or 0)),
            "last_error": fields.get("last_error", current.get("last_error")),
            "watching": int(fields.get("watching", current.get("watching") or 0)),
            "updated_at": fields.get("updated_at", current.get("updated_at")),
            "last_scan_summary": fields.get("last_scan_summary", current.get("last_scan_summary")),
        }
        with self.write() as conn:
            conn.execute(
                """INSERT INTO workspace_watch_state(workspace_id, last_scan_at, last_change_at,
                        changes_total, last_error, watching, updated_at, last_scan_summary)
                   VALUES(:workspace_id, :last_scan_at, :last_change_at, :changes_total, :last_error,
                        :watching, :updated_at, :last_scan_summary)
                   ON CONFLICT(workspace_id) DO UPDATE SET
                        last_scan_at=excluded.last_scan_at, last_change_at=excluded.last_change_at,
                        changes_total=excluded.changes_total, last_error=excluded.last_error,
                        watching=excluded.watching, updated_at=excluded.updated_at,
                        last_scan_summary=excluded.last_scan_summary""",
                payload,
            )

    def update_workspace(self, workspace_id: str, fields: Dict[str, Any]) -> None:
        if not fields:
            return
        columns = ", ".join(f"{key}=:{key}" for key in fields)
        with self.write() as conn:
            conn.execute(f"UPDATE workspace SET {columns} WHERE workspace_id=:workspace_id", {**fields, "workspace_id": workspace_id})

    # -- browser capture (local_browser provider) ---------------------------------
    def put_capture(self, workspace_id: str, file_id: str, revision: int, text: str, at: str) -> None:
        with self.write() as conn:
            conn.execute(
                """INSERT INTO workspace_file_capture(file_id, workspace_id, revision, text, created_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(file_id, revision) DO UPDATE SET text=excluded.text""",
                (file_id, workspace_id, int(revision), text, at),
            )

    def get_capture(self, file_id: str, revision: int) -> Optional[str]:
        with self.read() as conn:
            row = conn.execute(
                "SELECT text FROM workspace_file_capture WHERE file_id=? AND revision=?", (file_id, int(revision))
            ).fetchone()
        return row["text"] if row else None

    def get_capture_latest(self, file_id: str) -> Optional[str]:
        with self.read() as conn:
            row = conn.execute(
                "SELECT text FROM workspace_file_capture WHERE file_id=? ORDER BY revision DESC LIMIT 1", (file_id,)
            ).fetchone()
        return row["text"] if row else None

    def mark_workspace_deleted(self, workspace_id: str, at: str) -> None:
        with self.write() as conn:
            conn.execute("UPDATE workspace SET status='deleted', updated_at=? WHERE workspace_id=?", (at, workspace_id))

    # -- files --------------------------------------------------------------------
    def insert_file(self, record: Dict[str, Any]) -> None:
        payload = {column: record.get(column) for column in _FILE_COLUMNS}
        if payload.get("origin") is None:
            payload["origin"] = "blob"
        for column in ("size_bytes", "revision"):
            if payload.get(column) is None:
                payload[column] = 0 if column == "size_bytes" else 1
        nfc, cf = normalize_logical_name(str(payload.get("name") or ""))
        if payload.get("normalized_name") is None:
            payload["normalized_name"] = nfc
        if payload.get("casefold_name") is None:
            payload["casefold_name"] = cf
        with self.write() as conn:
            conn.execute(
                f"INSERT INTO workspace_file({', '.join(_FILE_COLUMNS)}) VALUES("
                f"{', '.join(':' + column for column in _FILE_COLUMNS)})",
                payload,
            )

    def get_file(self, workspace_id: str, file_id: str, include_deleted: bool = False) -> Optional[Dict[str, Any]]:
        sql = "SELECT * FROM workspace_file WHERE workspace_id=? AND file_id=?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        with self.read() as conn:
            return _row(conn.execute(sql, (workspace_id, file_id)).fetchone())

    def find_file_by_name(self, workspace_id: str, parent_id: Optional[str], name: str) -> Optional[Dict[str, Any]]:
        _nfc, cf = normalize_logical_name(name)
        with self.read() as conn:
            return _row(
                conn.execute(
                    "SELECT * FROM workspace_file WHERE workspace_id=? AND IFNULL(parent_id,'')=IFNULL(?,'') "
                    "AND (casefold_name=? OR (casefold_name IS NULL AND name=?)) AND deleted_at IS NULL",
                    (workspace_id, parent_id, cf, name),
                ).fetchone()
            )

    def project_memory_records(self, workspace_id: str, root_name: str, categories: Sequence[str]) -> Dict[str, Any]:
        """One read snapshot for revision-aware project memory cache admission.

        The manager must authorize workspace access before this internal lookup,
        just as it does for find_file_by_name. No file contents are read here.
        """
        with self.read() as conn:
            # Keep the root/settings/folder/category reads in one SQLite snapshot.
            conn.execute('BEGIN')
            root=conn.execute("SELECT file_id FROM workspace_file WHERE workspace_id=? AND IFNULL(parent_id,'')='' AND name=? AND deleted_at IS NULL",
                              (workspace_id,root_name)).fetchone()
            if root is None:return {}
            children=[dict(row) for row in conn.execute("SELECT * FROM workspace_file WHERE workspace_id=? AND parent_id=? AND deleted_at IS NULL",
                                                       (workspace_id,root['file_id']))]
            settings=next((row for row in children if row['name']=='settings.json'),None)
            folder=next((row for row in children if row['name']=='memory'),None)
            records={f'{root_name}/settings.json':settings}
            entries={}
            if folder:
                entries={row['name']:dict(row) for row in conn.execute("SELECT * FROM workspace_file WHERE workspace_id=? AND parent_id=? AND deleted_at IS NULL",
                                                                     (workspace_id,folder['file_id']))}
            for category in categories:
                records[f'{root_name}/memory/{category}.md']=entries.get(f'{category}.md')
            return records

    def list_files(
        self,
        workspace_id: str,
        parent_id: Optional[str] = None,
        recursive: bool = False,
        include_deleted: bool = False,
    ) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM workspace_file WHERE workspace_id=?"
        params: List[Any] = [workspace_id]
        if not recursive:
            sql += " AND IFNULL(parent_id,'')=IFNULL(?,'')"
            params.append(parent_id)
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        sql += " ORDER BY kind DESC, name COLLATE NOCASE ASC"
        with self.read() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def list_subtree(self, workspace_id: str, folder_id: str) -> List[Dict[str, Any]]:
        """CLOSE-03 A1: live descendants of one folder (the folder itself included), one indexed recursive query.

        Used for the ``.agcore`` control plane so catalogue and run start never enumerate the whole Workspace.
        Deleted folders are not descended into."""
        sql = (
            "WITH RECURSIVE sub(file_id) AS ("
            " SELECT file_id FROM workspace_file WHERE workspace_id=? AND file_id=? AND deleted_at IS NULL"
            " UNION ALL"
            " SELECT f.file_id FROM workspace_file f JOIN sub ON f.parent_id=sub.file_id"
            " WHERE f.workspace_id=? AND f.deleted_at IS NULL)"
            " SELECT * FROM workspace_file WHERE workspace_id=? AND file_id IN (SELECT file_id FROM sub)"
            " ORDER BY kind DESC, name COLLATE NOCASE ASC"
        )
        with self.read() as conn:
            return [dict(r) for r in conn.execute(sql, (workspace_id, folder_id, workspace_id, workspace_id)).fetchall()]

    def find_root_entry_exact(self, workspace_id: str, name: str) -> Optional[Dict[str, Any]]:
        """CLOSE-03 A1: a live top-level entry whose stored name is exactly ``name`` (no case folding)."""
        with self.read() as conn:
            return _row(conn.execute(
                "SELECT * FROM workspace_file WHERE workspace_id=? AND parent_id IS NULL AND name=? AND deleted_at IS NULL",
                (workspace_id, name),
            ).fetchone())

    def update_file(self, workspace_id: str, file_id: str, fields: Dict[str, Any]) -> None:
        if not fields:
            return
        updates = dict(fields)
        if "name" in updates and updates["name"] is not None:
            nfc, cf = normalize_logical_name(str(updates["name"]))
            updates.setdefault("normalized_name", nfc)
            updates.setdefault("casefold_name", cf)
        columns = ", ".join(f"{key}=:{key}" for key in updates)
        with self.write() as conn:
            conn.execute(
                f"UPDATE workspace_file SET {columns} WHERE workspace_id=:workspace_id AND file_id=:file_id",
                {**updates, "workspace_id": workspace_id, "file_id": file_id},
            )

    def hard_delete_file(self, file_id: str) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM workspace_file_revision WHERE file_id=?", (file_id,))
            conn.execute("DELETE FROM workspace_file WHERE file_id=?", (file_id,))

    def soft_delete_file(self, workspace_id: str, file_id: str, at: str) -> None:
        with self.write() as conn:
            conn.execute(
                "UPDATE workspace_file SET deleted_at=?, updated_at=?, index_status=NULL WHERE workspace_id=? AND file_id=?",
                (at, at, workspace_id, file_id),
            )

    def list_file_ids_under(self, workspace_id: str, folder_id: str) -> List[str]:
        """All descendant file ids (folders included) of a folder, breadth first."""

        with self.read() as conn:
            rows = conn.execute(
                "SELECT file_id, parent_id, kind FROM workspace_file WHERE workspace_id=? AND deleted_at IS NULL",
                (workspace_id,),
            ).fetchall()
        children: Dict[Optional[str], List[Dict[str, Any]]] = {}
        for row in rows:
            children.setdefault(row["parent_id"], []).append(dict(row))
        collected: List[str] = []
        frontier = [folder_id]
        seen = {folder_id}
        while frontier:
            current = frontier.pop()
            for child in children.get(current, []):
                if child["file_id"] in seen:
                    continue
                seen.add(child["file_id"])
                collected.append(child["file_id"])
                if child["kind"] == "folder":
                    frontier.append(child["file_id"])
        return collected

    def count_files(self, workspace_id: str, kind: Optional[str] = None) -> int:
        sql = "SELECT COUNT(*) AS c FROM workspace_file WHERE workspace_id=? AND deleted_at IS NULL"
        params: List[Any] = [workspace_id]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        with self.read() as conn:
            return int(conn.execute(sql, params).fetchone()["c"])

    def count_unreadable_files(self, workspace_id: str) -> int:
        """Count active files whose original bytes were unavailable or failed indexing."""
        with self.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM workspace_file "
                "WHERE workspace_id=? AND deleted_at IS NULL AND kind='file' "
                "AND (index_error='content_not_captured' OR index_status='failed')",
                (workspace_id,),
            ).fetchone()
        return int(row["c"])

    def workspace_bytes(self, workspace_id: str) -> int:
        with self.read() as conn:
            row = conn.execute(
                "SELECT IFNULL(SUM(size_bytes), 0) AS total FROM workspace_file "
                "WHERE workspace_id=? AND deleted_at IS NULL AND kind='file'",
                (workspace_id,),
            ).fetchone()
        return int(row["total"])

    def mark_index_status(
        self,
        workspace_id: str,
        file_id: str,
        status: Optional[str],
        *,
        error: Optional[str] = None,
        at: Optional[str] = None,
        expected_revision: Optional[int] = None,
        active_job_id: Optional[str] = None,
    ) -> bool:
        with self.write() as conn:
            cursor = conn.execute(
                "UPDATE workspace_file SET index_status=?, index_error=?, "
                "index_updated_at=COALESCE(?, index_updated_at) WHERE workspace_id=? AND file_id=? "
                "AND deleted_at IS NULL AND (? IS NULL OR revision=?) "
                "AND (? IS NULL OR EXISTS (SELECT 1 FROM workspace_index_job WHERE job_id=? AND state='INDEXING'))",
                (status, error, at, workspace_id, file_id, expected_revision, expected_revision,
                 active_job_id, active_job_id),
            )
            return cursor.rowcount > 0

    # -- revisions ----------------------------------------------------------------
    def add_revision(self, record: Dict[str, Any], *, replaces: Optional[Dict[str, Any]] = None,
                     file_fields: Optional[Dict[str, Any]] = None) -> None:
        with self.write() as conn:
            if replaces is not None and file_fields is not None:
                columns = ', '.join(f'{key}=:{key}' for key in file_fields)
                updated = conn.execute(
                    f'UPDATE workspace_file SET {columns} WHERE workspace_id=:workspace_id AND file_id=:file_id '
                    'AND deleted_at IS NULL AND revision=:prior_revision AND content_hash=:prior_hash '
                    'AND name=:prior_name AND parent_id IS :prior_parent',
                    {**file_fields, 'workspace_id': record['workspace_id'], 'file_id': record['file_id'],
                     'prior_revision': replaces['revision'], 'prior_hash': replaces['content_hash'],
                     'prior_name': replaces['name'], 'prior_parent': replaces['parent_id']},
                )
                if updated.rowcount != 1:
                    raise sqlite3.IntegrityError('canonical revision changed')
            conn.execute(
                """INSERT INTO workspace_file_revision(file_id, workspace_id, revision, content_hash, size_bytes,
                        blob_key, parser_version, created_at)
                   VALUES(:file_id, :workspace_id, :revision, :content_hash, :size_bytes, :blob_key,
                        :parser_version, :created_at)""",
                record,
            )

    def get_revision(self, file_id: str, revision: int) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            return _row(
                conn.execute(
                    "SELECT * FROM workspace_file_revision WHERE file_id=? AND revision=?", (file_id, revision)
                ).fetchone()
            )

    def list_revisions(self, file_id: str) -> List[Dict[str, Any]]:
        with self.read() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM workspace_file_revision WHERE file_id=? ORDER BY revision DESC", (file_id,)
                ).fetchall()
            ]

    def delete_revisions_except(self, file_id: str, keep_revision: int) -> List[Dict[str, Any]]:
        with self.write() as conn:
            rows = conn.execute(
                "SELECT * FROM workspace_file_revision WHERE file_id=? AND revision != ?", (file_id, keep_revision)
            ).fetchall()
            conn.execute("DELETE FROM workspace_file_revision WHERE file_id=? AND revision != ?", (file_id, keep_revision))
        return [dict(r) for r in rows]

    def delete_revision(self, file_id: str, revision: int) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM workspace_file_revision WHERE file_id=? AND revision=?", (file_id, revision))

    def delete_revisions(self, file_id: str) -> List[Dict[str, Any]]:
        with self.write() as conn:
            rows = conn.execute("SELECT * FROM workspace_file_revision WHERE file_id=?", (file_id,)).fetchall()
            conn.execute("DELETE FROM workspace_file_revision WHERE file_id=?", (file_id,))
        return [dict(r) for r in rows]

    # -- events -------------------------------------------------------------------
    def append_event(self, workspace_id: str, file_id: Optional[str], event_type: str, revision: int, at: str, payload: Optional[Dict[str, Any]] = None) -> int:
        with self.write() as conn:
            cursor = conn.execute(
                "INSERT INTO workspace_event(workspace_id, file_id, type, revision, at, payload) VALUES(?,?,?,?,?,?)",
                (workspace_id, file_id, event_type, revision, at, json.dumps(payload or {}, ensure_ascii=False)),
            )
            return int(cursor.lastrowid or 0)

    def list_events(self, workspace_id: str, since: int = 0, limit: int = 100) -> List[Dict[str, Any]]:
        with self.read() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM workspace_event WHERE workspace_id=? AND event_id>? ORDER BY event_id ASC LIMIT ?",
                    (workspace_id, since, max(1, min(limit, 500))),
                ).fetchall()
            ]

    # -- conversation / artifact references ---------------------------------------
    def add_conversation_ref(self, workspace_id: str, conversation_id: str, at: str) -> None:
        with self.write() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO workspace_conversation_ref(workspace_id, conversation_id, created_at) VALUES(?,?,?)",
                (workspace_id, conversation_id, at),
            )

    def find_conversation_workspace(
        self, tenant_id: str, owner_id: str, service_id: str, conversation_id: str,
    ) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            return self._select_conversation_workspace(conn, (tenant_id, owner_id, service_id, conversation_id))

    @staticmethod
    def _select_conversation_workspace(
        conn: sqlite3.Connection, key: tuple[str, str, str, str],
    ) -> Optional[Dict[str, Any]]:
        return _row(conn.execute(
            "SELECT conversation_id, workspace_id FROM conversation_workspace_binding "
            "WHERE tenant_id=? AND owner_id=? AND service_id=? AND conversation_id=?", key,
        ).fetchone())

    @classmethod
    def find_existing_conversation_workspace(
        cls, db_path: Path, tenant_id: str, owner_id: str, service_id: str, conversation_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Read persisted bindings while the Workspace engine is disabled."""
        if not db_path.is_file():
            return None
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_workspace_binding'"
            ).fetchone()
            if table is None:  # existing databases from releases before managed bindings
                return None
            return cls._select_conversation_workspace(conn, (tenant_id, owner_id, service_id, conversation_id))

    def bind_conversation_workspace(
        self, tenant_id: str, owner_id: str, service_id: str, conversation_id: str,
        workspace_id: Optional[str],
    ) -> Dict[str, Any]:
        key = (tenant_id, owner_id, service_id, conversation_id)
        with self.write() as conn:
            conn.execute(
                "INSERT INTO conversation_workspace_binding VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (tenant_id, owner_id, service_id, conversation_id) DO NOTHING",
                (*key, workspace_id),
            )
            binding = self._select_conversation_workspace(conn, key)
            if binding is None:
                raise RuntimeError("conversation workspace binding was not persisted")
            return binding

    def list_conversation_refs(self, workspace_id: str) -> List[Dict[str, Any]]:
        with self.read() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM workspace_conversation_ref WHERE workspace_id=? ORDER BY created_at DESC",
                    (workspace_id,),
                ).fetchall()
            ]

    def add_artifact_ref(self, record: Dict[str, Any]) -> None:
        with self.write() as conn:
            conn.execute(
                """INSERT INTO workspace_artifact_ref(artifact_ref_id, workspace_id, artifact_id, kind, file_id,
                        metadata, created_at)
                   VALUES(:artifact_ref_id, :workspace_id, :artifact_id, :kind, :file_id, :metadata, :created_at)""",
                record,
            )

    def list_artifact_refs(self, workspace_id: str, kind: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM workspace_artifact_ref WHERE workspace_id=?"
        params: List[Any] = [workspace_id]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        sql += " ORDER BY created_at DESC"
        with self.read() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def get_artifact_ref(self, workspace_id: str, artifact_ref_id: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            return _row(
                conn.execute(
                    "SELECT * FROM workspace_artifact_ref WHERE workspace_id=? AND artifact_ref_id=?",
                    (workspace_id, artifact_ref_id),
                ).fetchone()
            )

    def delete_artifact_ref(self, workspace_id: str, artifact_ref_id: str) -> bool:
        with self.write() as conn:
            cursor = conn.execute(
                "DELETE FROM workspace_artifact_ref WHERE workspace_id=? AND artifact_ref_id=?",
                (workspace_id, artifact_ref_id),
            )
            return cursor.rowcount > 0

    # -- index jobs ---------------------------------------------------------------
    def create_index_job(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """Insert a PENDING job unless an equivalent pending/running job exists."""

        record = {
            "attempts": 0,
            "max_attempts": 3,
            "error_code": None,
            "error_detail": None,
            "content_hash": None,
            "force": 0,
            "started_at": None,
            "finished_at": None,
            **record,
        }
        with self.write() as conn:
            existing = conn.execute(
                "SELECT * FROM workspace_index_job WHERE file_id=? AND file_revision=? "
                "AND state IN ('PENDING','INDEXING') LIMIT 1",
                (record["file_id"], record["file_revision"]),
            ).fetchone()
            if existing is not None:
                return dict(existing)
            conn.execute(
                """INSERT INTO workspace_index_job(job_id, workspace_id, file_id, file_revision, state, attempts,
                        max_attempts, error_code, error_detail, content_hash, force, created_at, started_at, finished_at)
                   VALUES(:job_id, :workspace_id, :file_id, :file_revision, :state, :attempts, :max_attempts,
                        :error_code, :error_detail, :content_hash, :force, :created_at, :started_at, :finished_at)""",
                record,
            )
            return dict(conn.execute("SELECT * FROM workspace_index_job WHERE job_id=?", (record["job_id"],)).fetchone())

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            return _row(conn.execute("SELECT * FROM workspace_index_job WHERE job_id=?", (job_id,)).fetchone())

    def list_jobs(
        self, workspace_id: str, state: Optional[str] = None, file_id: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM workspace_index_job WHERE workspace_id=?"
        params: List[Any] = [workspace_id]
        if state:
            sql += " AND state=?"
            params.append(state)
        if file_id:
            sql += " AND file_id=?"
            params.append(file_id)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        with self.read() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def count_jobs(self, state: str, workspace_id: Optional[str] = None) -> int:
        sql = "SELECT COUNT(*) AS c FROM workspace_index_job WHERE state=?"
        params: List[Any] = [state]
        if workspace_id:
            sql += " AND workspace_id=?"
            params.append(workspace_id)
        with self.read() as conn:
            return int(conn.execute(sql, params).fetchone()["c"])

    def claim_next_job(self, at: str, prefer: Optional[Sequence[str]] = None,
                       prefer_files: Optional[Sequence[str]] = None) -> Optional[Dict[str, Any]]:
        """Move the next PENDING job to INDEXING (atomic within one transaction).

        CLOSE-02 U03-a: with ``prefer`` (the workspace in use) only its jobs are claimed and the other
        workspaces wait; ``prefer_files`` (files a turn named) go first. Without either: oldest first."""

        where = "j.state='PENDING' AND w.lifecycle_state='open' AND w.status != 'deleted'"
        params: List[Any] = []
        if prefer:
            where += f" AND j.workspace_id IN ({','.join('?' * len(prefer))})"
            params.extend(prefer)
        order = "j.created_at ASC, j.job_id ASC"
        if prefer_files:
            order = f"CASE WHEN j.file_id IN ({','.join('?' * len(prefer_files))}) THEN 0 ELSE 1 END, " + order
        with self.write() as conn:
            row = conn.execute(
                "SELECT j.* FROM workspace_index_job j JOIN workspace w ON w.workspace_id=j.workspace_id "
                f"WHERE {where} ORDER BY {order} LIMIT 1",
                (*params, *(prefer_files or ())),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE workspace_index_job SET state='INDEXING', started_at=?, attempts=attempts+1 WHERE job_id=?",
                (at, row["job_id"]),
            )
            return dict(conn.execute("SELECT * FROM workspace_index_job WHERE job_id=?", (row["job_id"],)).fetchone())

    def count_keyword_only(self, workspace_id: str) -> int:
        """CLOSE-02 U01-b: files that are searchable by keyword but have no vectors because embedding
        failed or waits (the cause is in index_error); never shown as a plain, fully ready file."""

        with self.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM workspace_file WHERE workspace_id=? AND kind='file' AND index_status IN ('READY','PARTIAL') "
                "AND (index_error LIKE 'embedding%' OR index_error LIKE 'gateway%' OR index_error='index_reindex_required')",
                (workspace_id,),
            ).fetchone()
        return int(row[0] or 0)

    def finish_job(
        self,
        job_id: str,
        state: str,
        *,
        at: str,
        error_code: Optional[str] = None,
        error_detail: Optional[str] = None,
    ) -> bool:
        with self.write() as conn:
            cursor = conn.execute(
                "UPDATE workspace_index_job SET state=?, finished_at=?, error_code=?, error_detail=? "
                "WHERE job_id=? AND state='INDEXING'",
                (state, at, error_code, error_detail, job_id),
            )
            return cursor.rowcount > 0

    def finish_index(
        self, job_id: str, state: str, *, at: str, error_code: Optional[str], error_detail: Optional[str]
    ) -> bool:
        """Publish terminal job and file index state for the same live revision in one transaction."""
        with self.write() as conn:
            job = conn.execute(
                "SELECT workspace_id,file_id,file_revision FROM workspace_index_job WHERE job_id=? AND state='INDEXING'",
                (job_id,),
            ).fetchone()
            if job is None:
                return False
            updated = conn.execute(
                "UPDATE workspace_file SET index_status=?,index_error=?,index_updated_at=? "
                "WHERE workspace_id=? AND file_id=? AND revision=? AND deleted_at IS NULL",
                (state, error_code, at, job["workspace_id"], job["file_id"], job["file_revision"]),
            ).rowcount
            conn.execute(
                "UPDATE workspace_index_job SET state=?,finished_at=?,error_code=?,error_detail=? WHERE job_id=?",
                (state if updated else "CANCELLED", at, error_code if updated else "stale_revision",
                 error_detail if updated else None, job_id),
            )
            return bool(updated)

    def requeue_job(self, job_id: str, at: str, error_code: Optional[str] = None) -> bool:
        with self.write() as conn:
            cursor = conn.execute(
                "UPDATE workspace_index_job SET state='PENDING', started_at=NULL, finished_at=NULL, "
                "error_code=?, error_detail=NULL WHERE job_id=? AND state='INDEXING'",
                (error_code, job_id),
            )
            return cursor.rowcount > 0

    def cancel_jobs_for_file(self, file_id: str, at: str, reason: str = "file_changed") -> int:
        with self.write() as conn:
            cursor = conn.execute(
                "UPDATE workspace_index_job SET state='CANCELLED', finished_at=?, error_code=? "
                "WHERE file_id=? AND state IN ('PENDING','INDEXING')",
                (at, reason, file_id),
            )
            return cursor.rowcount

    def cancel_job(self, job_id: str, at: str, reason: str = "cancelled") -> bool:
        with self.write() as conn:
            cursor = conn.execute(
                "UPDATE workspace_index_job SET state='CANCELLED', finished_at=?, error_code=? "
                "WHERE job_id=? AND state IN ('PENDING','INDEXING')",
                (at, reason, job_id),
            )
            return cursor.rowcount > 0

    def stale_indexing_jobs(self, at: str) -> int:
        """Restart recovery: jobs left in INDEXING (process died) go back to PENDING."""

        with self.write() as conn:
            cursor = conn.execute(
                "UPDATE workspace_index_job SET state='PENDING', started_at=NULL WHERE state='INDEXING'"
            )
            return cursor.rowcount

    def files_awaiting_index(self, workspace_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        sql = (
            "SELECT f.* FROM workspace_file f JOIN workspace w ON w.workspace_id=f.workspace_id "
            "WHERE f.kind='file' AND f.deleted_at IS NULL AND w.lifecycle_state='open' AND w.status != 'deleted' "
            "AND f.index_status IN ('PENDING','STALE','INDEXING') "
            "AND NOT EXISTS (SELECT 1 FROM workspace_index_job j WHERE j.file_id=f.file_id AND j.state IN ('PENDING','INDEXING'))"
        )
        params: List[Any] = []
        if workspace_id:
            sql += " AND f.workspace_id=?"
            params.append(workspace_id)
        sql += " ORDER BY f.updated_at ASC LIMIT ?"
        params.append(max(1, limit))
        with self.read() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def mark_uncaptured_browser_files(self) -> int:
        """WP-06 repair: browser-folder files that never had content are 'not captured', not FAILED.

        Before WO-PRERELEASE-01 such a file was queued for indexing and failed with
        storage_unavailable. Idempotent; touches only local_browser rows without any capture.
        """
        with self.write() as conn:
            cur = conn.execute(
                "UPDATE workspace_file SET index_status='SKIPPED', index_error='content_not_captured' "
                "WHERE kind='file' AND index_status='FAILED' AND index_error='storage_unavailable' "
                "AND workspace_id IN (SELECT workspace_id FROM workspace WHERE storage_provider='local_browser') "
                "AND NOT EXISTS (SELECT 1 FROM workspace_file_capture c WHERE c.file_id=workspace_file.file_id)"
            )
            return int(cur.rowcount or 0)

    def files_with_revision_mismatch(self, workspace_id: str) -> List[Dict[str, Any]]:
        with self.read() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT f.file_id, f.revision, c.file_revision FROM workspace_file f "
                    "JOIN workspace_chunk c ON c.file_id = f.file_id "
                    "WHERE f.workspace_id=? AND f.deleted_at IS NULL AND c.file_revision != f.revision "
                    "GROUP BY f.file_id",
                    (workspace_id,),
                ).fetchall()
            ]

    def status_counts(self, workspace_id: str) -> Dict[str, int]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT IFNULL(index_status,'none') AS state, COUNT(*) AS c FROM workspace_file "
                "WHERE workspace_id=? AND kind='file' AND deleted_at IS NULL GROUP BY index_status",
                (workspace_id,),
            ).fetchall()
        return {row["state"]: int(row["c"]) for row in rows}

    def jobs_for_workspace_states(self, workspace_id: str) -> Dict[str, int]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS c FROM workspace_index_job WHERE workspace_id=? GROUP BY state",
                (workspace_id,),
            ).fetchall()
        return {row["state"]: int(row["c"]) for row in rows}

    # -- chunks / FTS / vectors ---------------------------------------------------
    def replace_chunks(self, file_id: str, revision: int, chunks: Sequence[Dict[str, Any]]) -> None:
        with self.write() as conn:
            old = conn.execute("SELECT chunk_id FROM workspace_chunk WHERE file_id=?", (file_id,)).fetchall()
            for row in old:
                conn.execute("DELETE FROM workspace_chunk_fts WHERE chunk_id=?", (row["chunk_id"],))
            conn.execute("DELETE FROM workspace_chunk_vector WHERE chunk_id IN "
                         "(SELECT chunk_id FROM workspace_chunk WHERE file_id=?)", (file_id,))
            conn.execute("DELETE FROM workspace_chunk WHERE file_id=?", (file_id,))
            for chunk in chunks:
                conn.execute(
                    """INSERT INTO workspace_chunk(chunk_id, citation_id, workspace_id, file_id, file_revision, chunk_index, content,
                            content_hash, token_count, page_number, section, offset_start, offset_end, parser_version,
                            chunking_version, created_at)
                       VALUES(:chunk_id, :citation_id, :workspace_id, :file_id, :file_revision, :chunk_index, :content,
                            :content_hash, :token_count, :page_number, :section, :offset_start, :offset_end,
                            :parser_version, :chunking_version, :created_at)""",
                    chunk,
                )
                conn.execute(
                    "INSERT INTO workspace_chunk_fts(chunk_id, workspace_id, file_id, body) VALUES(?,?,?,?)",
                    (chunk["chunk_id"], chunk["workspace_id"], chunk["file_id"], chunk.get("fts_body") or ""),
                )

    def replace_chunks_if_current(
        self,
        workspace_id: str,
        file_id: str,
        revision: int,
        chunks: Sequence[Dict[str, Any]],
        *,
        active_job_id: Optional[str] = None,
    ) -> bool:
        """Atomically replace a file's chunks only if `revision` is still the current one.

        The revision/deleted check and the write happen in one IMMEDIATE transaction, so a
        slower worker for an older revision can never overwrite a newer index.
        """

        with self.write() as conn:
            row = conn.execute(
                "SELECT revision, deleted_at FROM workspace_file WHERE workspace_id=? AND file_id=? "
                "AND (? IS NULL OR EXISTS (SELECT 1 FROM workspace_index_job WHERE job_id=? AND state='INDEXING'))",
                (workspace_id, file_id, active_job_id, active_job_id),
            ).fetchone()
            if row is None or row["deleted_at"] is not None or int(row["revision"]) != int(revision):
                return False
            conn.execute("DELETE FROM workspace_chunk_fts WHERE file_id=?", (file_id,))
            conn.execute(
                "DELETE FROM workspace_chunk_vector WHERE chunk_id IN (SELECT chunk_id FROM workspace_chunk WHERE file_id=?)",
                (file_id,),
            )
            conn.execute("DELETE FROM workspace_chunk WHERE file_id=?", (file_id,))
            if chunks:
                conn.executemany(
                    """INSERT INTO workspace_chunk(chunk_id, citation_id, workspace_id, file_id, file_revision, chunk_index, content,
                            content_hash, token_count, page_number, section, offset_start, offset_end, parser_version,
                            chunking_version, created_at)
                       VALUES(:chunk_id, :citation_id, :workspace_id, :file_id, :file_revision, :chunk_index, :content,
                            :content_hash, :token_count, :page_number, :section, :offset_start, :offset_end,
                            :parser_version, :chunking_version, :created_at)""",
                    chunks,
                )
                conn.executemany(
                    "INSERT INTO workspace_chunk_fts(chunk_id, workspace_id, file_id, body) VALUES(?,?,?,?)",
                    [
                        (chunk["chunk_id"], chunk["workspace_id"], chunk["file_id"], chunk.get("fts_body") or "")
                        for chunk in chunks
                    ],
                )
            return True

    def upsert_vectors_if_current(
        self, file_id: str, revision: int, rows: Sequence[Tuple[str, str, str, int, bytes]]
    ) -> int:
        """Upsert vectors only for chunks that still belong to this file revision."""

        if not rows:
            return 0
        with self.write() as conn:
            valid_ids = {
                r["chunk_id"]
                for r in conn.execute(
                    "SELECT chunk_id FROM workspace_chunk WHERE file_id=? AND file_revision=?",
                    (file_id, revision),
                ).fetchall()
            }
            valid_rows = [row for row in rows if row[0] in valid_ids]
            if not valid_rows:
                return 0
            conn.executemany(
                "INSERT INTO workspace_chunk_vector(chunk_id, workspace_id, index_key, dim, vector) "
                "VALUES(?,?,?,?,?) ON CONFLICT(chunk_id, index_key) DO UPDATE SET vector=excluded.vector, dim=excluded.dim",
                valid_rows,
            )
            return len(valid_rows)

    def delete_chunks(self, file_id: str) -> None:
        with self.write() as conn:
            old = conn.execute("SELECT chunk_id FROM workspace_chunk WHERE file_id=?", (file_id,)).fetchall()
            for row in old:
                conn.execute("DELETE FROM workspace_chunk_fts WHERE chunk_id=?", (row["chunk_id"],))
            conn.execute("DELETE FROM workspace_chunk_vector WHERE chunk_id IN "
                         "(SELECT chunk_id FROM workspace_chunk WHERE file_id=?)", (file_id,))
            conn.execute("DELETE FROM workspace_chunk WHERE file_id=?", (file_id,))

    def delete_chunks_revision(self, file_id: str, revision: int) -> None:
        with self.write() as conn:
            old = conn.execute(
                "SELECT chunk_id FROM workspace_chunk WHERE file_id=? AND file_revision=?", (file_id, revision)
            ).fetchall()
            for row in old:
                conn.execute("DELETE FROM workspace_chunk_fts WHERE chunk_id=?", (row["chunk_id"],))
            conn.execute("DELETE FROM workspace_chunk_vector WHERE chunk_id IN "
                         "(SELECT chunk_id FROM workspace_chunk WHERE file_id=? AND file_revision=?)",
                         (file_id, revision))
            conn.execute("DELETE FROM workspace_chunk WHERE file_id=? AND file_revision=?", (file_id, revision))

    def count_chunks(self, workspace_id: str) -> int:
        with self.read() as conn:
            return int(
                conn.execute("SELECT COUNT(*) AS c FROM workspace_chunk WHERE workspace_id=?", (workspace_id,)).fetchone()["c"]
            )

    def count_chunks_for_file(self, file_id: str, revision: Optional[int] = None) -> int:
        sql = "SELECT COUNT(*) AS c FROM workspace_chunk WHERE file_id=?"
        params: List[Any] = [file_id]
        if revision is not None:
            sql += " AND file_revision=?"
            params.append(revision)
        with self.read() as conn:
            return int(conn.execute(sql, params).fetchone()["c"])

    def upsert_citation(self, record: Dict[str, Any]) -> None:
        with self.write() as conn:
            conn.execute(
                """INSERT INTO workspace_citation(citation_id, workspace_id, file_id, file_revision, chunk_id,
                        file_name, page_number, section, source_excerpt, created_at)
                   VALUES(:citation_id, :workspace_id, :file_id, :file_revision, :chunk_id, :file_name,
                        :page_number, :section, :source_excerpt, :created_at)
                   ON CONFLICT(citation_id) DO UPDATE SET
                        file_name=excluded.file_name, page_number=excluded.page_number,
                        section=excluded.section, source_excerpt=excluded.source_excerpt""",
                record,
            )

    def get_citation(self, workspace_id: str, citation_id: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            return _row(
                conn.execute(
                    "SELECT * FROM workspace_citation WHERE workspace_id=? AND citation_id=?",
                    (workspace_id, citation_id),
                ).fetchone()
            )

    def purge_citations(self, workspace_id: str) -> int:
        with self.write() as conn:
            return conn.execute("DELETE FROM workspace_citation WHERE workspace_id=?", (workspace_id,)).rowcount

    def get_chunk_by_citation(self, workspace_id: str, citation_id: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            return _row(
                conn.execute(
                    "SELECT * FROM workspace_chunk WHERE workspace_id=? AND citation_id=?",
                    (workspace_id, citation_id),
                ).fetchone()
            )

    def get_chunk(self, chunk_id: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            return _row(conn.execute("SELECT * FROM workspace_chunk WHERE chunk_id=?", (chunk_id,)).fetchone())

    def chunks_for_file(
        self, file_id: str, *, revision: Optional[int] = None, limit: int = -1
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM workspace_chunk WHERE file_id=?"
        args: tuple = (file_id,)
        if revision is not None:
            query += " AND file_revision=?"
            args += (revision,)
        with self.read() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    query + " ORDER BY chunk_index ASC LIMIT ?", (*args, limit)
                ).fetchall()
            ]

    def chunks_by_ids(self, chunk_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        if not chunk_ids:
            return {}
        marks = ",".join("?" for _ in chunk_ids)
        with self.read() as conn:
            rows = conn.execute(f"SELECT * FROM workspace_chunk WHERE chunk_id IN ({marks})", tuple(chunk_ids)).fetchall()
        return {row["chunk_id"]: dict(row) for row in rows}

    def chunk_window(
        self, file_id: str, revision: int, start: int, limit: int
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Chunks ``start .. start+limit-1`` (0-based chunk_index) of one revision, plus the total."""
        with self.read() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM workspace_chunk WHERE file_id=? AND file_revision=?", (file_id, revision)
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT * FROM workspace_chunk WHERE file_id=? AND file_revision=? AND chunk_index>=? "
                "ORDER BY chunk_index ASC LIMIT ?",
                (file_id, revision, start, limit),
            ).fetchall()
        return [dict(r) for r in rows], int(total)

    def search_keyword(
        self,
        workspace_id: str,
        match_query: str,
        limit: int,
        file_ids: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        if not match_query.strip():
            return []
        # R34: rank inside FTS5 first (workspace filter on the FTS row), then join only the top rows.
        # Joining every match before ordering cost O(matches) B-tree lookups. Rows of deleted files
        # can be filtered out after the limit, so the inner limit over-fetches and widens if short.
        file_filter, file_params = "", []
        if file_ids:
            file_filter = f" AND file_id IN ({','.join('?' for _ in file_ids)})"
            file_params = list(file_ids)
        want = max(1, limit)
        fetch = max(want * 4, 64)
        with self.read() as conn:
            try:
                while True:
                    rows = conn.execute(
                        "SELECT c.chunk_id, c.workspace_id, c.file_id, c.file_revision, c.chunk_index, c.content, "
                        "c.token_count, c.page_number, c.section, f.rank AS rank FROM ("
                        "SELECT chunk_id, rank FROM workspace_chunk_fts "
                        f"WHERE workspace_chunk_fts MATCH ? AND workspace_id = ?{file_filter} ORDER BY rank LIMIT ?) f "
                        "JOIN workspace_chunk c ON c.chunk_id = f.chunk_id "
                        "WHERE c.workspace_id = ? AND c.file_id IN "
                        "(SELECT file_id FROM workspace_file WHERE workspace_id=? AND deleted_at IS NULL) "
                        "ORDER BY f.rank ASC LIMIT ?",
                        [match_query, workspace_id, *file_params, fetch, workspace_id, workspace_id, want],
                    ).fetchall()
                    if len(rows) >= want or fetch >= 65536:
                        break
                    inner = conn.execute(
                        "SELECT count(*) FROM (SELECT 1 FROM workspace_chunk_fts WHERE workspace_chunk_fts MATCH ? "
                        f"AND workspace_id = ?{file_filter} LIMIT ?)",
                        [match_query, workspace_id, *file_params, fetch]).fetchone()[0]
                    if inner < fetch:  # every match was already considered
                        break
                    fetch *= 8
                return [dict(r) for r in rows]
            except sqlite3.OperationalError:
                # Malformed FTS expression must not break search; fall back to LIKE scanning.
                return self._like_search(workspace_id, match_query, limit, file_ids)

    def _like_search(self, workspace_id: str, match_query: str, limit: int, file_ids: Optional[Sequence[str]]) -> List[Dict[str, Any]]:
        tokens = [t for t in match_query.replace('"', " ").split() if t and t not in {"OR", "AND"}][:8]
        if not tokens:
            return []
        where = " AND ".join("(c.content LIKE ?)" for _ in tokens)
        params: List[Any] = [workspace_id] + [f"%{t}%" for t in tokens]
        sql = (
            "SELECT c.chunk_id, c.workspace_id, c.file_id, c.file_revision, c.chunk_index, c.content, "
            "c.token_count, c.page_number, c.section, 0.0 AS rank FROM workspace_chunk c "
            f"WHERE c.workspace_id=? AND {where} "
            "AND c.file_id IN (SELECT file_id FROM workspace_file WHERE workspace_id=? AND deleted_at IS NULL)"
        )
        params.append(workspace_id)
        if file_ids:
            placeholders = ",".join("?" for _ in file_ids)
            sql += f" AND c.file_id IN ({placeholders})"
            params.extend(list(file_ids))
        sql += " ORDER BY c.chunk_index ASC LIMIT ?"
        params.append(max(1, limit))
        with self.read() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def upsert_vector(self, chunk_id: str, workspace_id: str, index_key: str, dim: int, vector: bytes) -> None:
        with self.write() as conn:
            conn.execute(
                "INSERT INTO workspace_chunk_vector(chunk_id, workspace_id, index_key, dim, vector) "
                "VALUES(?,?,?,?,?) ON CONFLICT(chunk_id, index_key) DO UPDATE SET vector=excluded.vector, dim=excluded.dim",
                (chunk_id, workspace_id, index_key, dim, vector),
            )

    def upsert_vectors(self, rows: Sequence[Tuple[str, str, str, int, bytes]]) -> None:
        if not rows:
            return
        with self.write() as conn:
            conn.executemany(
                "INSERT INTO workspace_chunk_vector(chunk_id, workspace_id, index_key, dim, vector) "
                "VALUES(?,?,?,?,?) ON CONFLICT(chunk_id, index_key) DO UPDATE SET vector=excluded.vector, dim=excluded.dim",
                rows,
            )

    def delete_vectors_for_file(self, file_id: str) -> None:
        with self.write() as conn:
            conn.execute(
                "DELETE FROM workspace_chunk_vector WHERE chunk_id IN (SELECT chunk_id FROM workspace_chunk WHERE file_id=?)",
                (file_id,),
            )

    def load_vectors(self, workspace_id: str, index_key: str) -> List[Dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                """SELECT v.chunk_id, v.dim, v.vector, c.file_id, c.file_revision, c.chunk_index, c.content,
                          c.token_count, c.page_number, c.section
                   FROM workspace_chunk_vector v JOIN workspace_chunk c ON c.chunk_id = v.chunk_id
                   WHERE v.workspace_id=? AND v.index_key=? AND c.workspace_id=?
                     AND c.file_id IN (SELECT file_id FROM workspace_file WHERE workspace_id=? AND deleted_at IS NULL)""",
                (workspace_id, index_key, workspace_id, workspace_id),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- WO-R34 WP-04: vector matrix cache support ---------------------------------
    def vector_token(self, workspace_id: str, index_key: str) -> Tuple[int, int]:
        """Cheap change token for one vector index: (row count, max rowid)."""

        with self.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(MAX(rowid), 0) AS m FROM workspace_chunk_vector WHERE workspace_id=? AND index_key=?",
                (workspace_id, index_key),
            ).fetchone()
        return int(row["c"]), int(row["m"])

    def load_vector_blobs(self, workspace_id: str, index_key: str) -> List[Dict[str, Any]]:
        """Vectors without chunk text (the text is fetched only for the final candidates)."""

        with self.read() as conn:
            rows = conn.execute(
                """SELECT v.chunk_id, v.dim, v.vector, c.file_id FROM workspace_chunk_vector v
                   JOIN workspace_chunk c ON c.chunk_id = v.chunk_id
                   WHERE v.workspace_id=? AND v.index_key=? AND c.workspace_id=?""",
                (workspace_id, index_key, workspace_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def vectors_for_hashes(self, workspace_id: str, index_key: str, hashes: Sequence[str]) -> Dict[str, Tuple[int, bytes]]:
        """Embeddings of identical chunk text in this workspace (WO-R34: no re-embedding)."""

        found: Dict[str, Tuple[int, bytes]] = {}
        wanted = sorted({h for h in hashes if h})
        with self.read() as conn:
            for start in range(0, len(wanted), 500):
                part = wanted[start:start + 500]
                marks = ",".join("?" for _ in part)
                for row in conn.execute(
                    f"""SELECT content_hash, dim, vector FROM workspace_embedding_cache
                        WHERE workspace_id=? AND index_key=? AND content_hash IN ({marks})""",
                    (workspace_id, index_key, *part),
                ):
                    found[row["content_hash"]] = (int(row["dim"]), bytes(row["vector"]))
        return found

    def remember_embeddings(self, workspace_id: str, index_key: str, rows: Sequence[Tuple[str, int, bytes]]) -> None:
        if not rows:
            return
        with self.write() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO workspace_embedding_cache(workspace_id, index_key, content_hash, dim, vector) VALUES(?,?,?,?,?)",
                [(workspace_id, index_key, h, dim, blob) for h, dim, blob in rows],
            )
            # bound: keep only text that some current chunk still has, once the cache is 2x the chunks
            total = conn.execute("SELECT COUNT(*) FROM workspace_embedding_cache WHERE workspace_id=?", (workspace_id,)).fetchone()[0]
            chunks = conn.execute("SELECT COUNT(*) FROM workspace_chunk WHERE workspace_id=?", (workspace_id,)).fetchone()[0]
            if total > max(1000, 2 * chunks):
                conn.execute(
                    """DELETE FROM workspace_embedding_cache WHERE workspace_id=? AND content_hash NOT IN
                       (SELECT content_hash FROM workspace_chunk WHERE workspace_id=?)""",
                    (workspace_id, workspace_id),
                )

    def chunk_indexes(self, chunk_ids: Sequence[str]) -> Dict[str, int]:
        """``chunk_id → chunk_index`` for the given chunks only (primary-key lookups, no content)."""

        out: Dict[str, int] = {}
        ids = list(dict.fromkeys(chunk_ids))
        with self.read() as conn:
            for start in range(0, len(ids), 500):
                part = ids[start:start + 500]
                marks = ",".join("?" for _ in part)
                for chunk_id, index in conn.execute(
                        f"SELECT chunk_id, chunk_index FROM workspace_chunk WHERE chunk_id IN ({marks})", part):
                    out[chunk_id] = int(index)
        return out

    def vector_rows_by_ids(self, workspace_id: str, index_key: str, chunk_ids: Sequence[str]) -> List[Dict[str, Any]]:
        if not chunk_ids:
            return []
        out: List[Dict[str, Any]] = []
        with self.read() as conn:
            for start in range(0, len(chunk_ids), 500):
                part = list(chunk_ids[start:start + 500])
                marks = ",".join("?" for _ in part)
                out.extend(dict(r) for r in conn.execute(
                    f"""SELECT v.chunk_id, v.dim, v.vector, c.file_id, c.file_revision, c.chunk_index, c.content,
                              c.token_count, c.page_number, c.section
                        FROM workspace_chunk_vector v JOIN workspace_chunk c ON c.chunk_id = v.chunk_id
                        WHERE v.chunk_id IN ({marks}) AND v.index_key=? AND +v.workspace_id=?""",
                    # R34: the primary key (chunk_id, index_key) is the access path; "+" keeps the
                    # planner off idx_vector_workspace, which scanned every vector of the workspace.
                    (*part, index_key, workspace_id),
                ).fetchall())
        return out

    # -- index identity (WO-B01-S03 U3.2) -------------------------------------------
    def register_index_identity(self, index_key: str, sha: str, canonical: str) -> None:
        """Record the full fingerprint behind ``index_key``; a different fingerprint under the same key
        is a collision and fails closed (never decided on the truncated key)."""

        from app.workspace.index_identity import IndexIdentityCollision

        with self.write() as conn:
            row = conn.execute("SELECT fingerprint_sha256 FROM workspace_index_identity WHERE index_key=?",
                               (index_key,)).fetchone()
            if row is None:
                conn.execute("INSERT INTO workspace_index_identity(index_key, fingerprint_sha256, canonical, created_at) "
                             "VALUES(?,?,?,datetime('now'))", (index_key, sha, canonical))
            elif row["fingerprint_sha256"] != sha:
                raise IndexIdentityCollision(index_key)

    def index_identity(self, index_key: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM workspace_index_identity WHERE index_key=?", (index_key,)).fetchone()
        return dict(row) if row else None

    def chunks_missing_vectors(self, workspace_id: Optional[str], index_key: str, limit: int,
                               exclude_workspaces: Optional[Any] = None) -> List[Dict[str, Any]]:
        """Current-revision chunks that have no vector under ``index_key`` (re-embedding work)."""

        sql = ("SELECT c.chunk_id, c.workspace_id, c.file_id, c.file_revision, c.content, c.content_hash "
               "FROM workspace_chunk c JOIN workspace_file f ON f.file_id=c.file_id AND f.revision=c.file_revision "
               "WHERE f.deleted_at IS NULL AND NOT EXISTS (SELECT 1 FROM workspace_chunk_vector v WHERE v.chunk_id=c.chunk_id AND v.index_key=?)")
        args: List[Any] = [index_key]
        if workspace_id is not None:
            sql += " AND c.workspace_id=?"
            args.append(workspace_id)
        excluded = sorted(exclude_workspaces or ())
        if excluded:
            sql += " AND c.workspace_id NOT IN (%s)" % ",".join("?" * len(excluded))
            args.extend(excluded)
        sql += " ORDER BY c.workspace_id, c.file_id, c.chunk_index LIMIT ?"
        args.append(max(1, int(limit)))
        with self.read() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def workspaces_with_vectors(self) -> List[str]:
        with self.read() as conn:
            return [r[0] for r in conn.execute("SELECT DISTINCT workspace_id FROM workspace_chunk_vector").fetchall()]

    def vector_keys(self, workspace_id: str) -> Dict[str, int]:
        with self.read() as conn:
            rows = conn.execute("SELECT index_key, COUNT(*) AS c FROM workspace_chunk_vector WHERE workspace_id=? "
                                "GROUP BY index_key", (workspace_id,)).fetchall()
        return {r["index_key"]: int(r["c"]) for r in rows}

    def purge_index_vectors(self, workspace_id: str, index_key: str) -> Tuple[int, int]:
        """Hard-delete one (non-active) index key's vectors and cached embeddings in a workspace."""

        with self.write() as conn:
            vec = conn.execute("DELETE FROM workspace_chunk_vector WHERE workspace_id=? AND index_key=?",
                               (workspace_id, index_key)).rowcount
            cache = conn.execute("DELETE FROM workspace_embedding_cache WHERE workspace_id=? AND index_key=?",
                                 (workspace_id, index_key)).rowcount
        return int(vec), int(cache)

    def count_vectors(self, workspace_id: str, index_key: str) -> int:
        with self.read() as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM workspace_chunk_vector WHERE workspace_id=? AND index_key=?",
                    (workspace_id, index_key),
                ).fetchone()["c"]
            )

    # -- workspace purge ----------------------------------------------------------
    def purge_workspace_files(self, workspace_id: str) -> int:
        """Hard-delete every file/chunk/index row of a workspace (used on workspace delete)."""

        with self.write() as conn:
            chunk_ids = [r["chunk_id"] for r in conn.execute(
                "SELECT chunk_id FROM workspace_chunk WHERE workspace_id=?", (workspace_id,)
            ).fetchall()]
            for chunk_id in chunk_ids:
                conn.execute("DELETE FROM workspace_chunk_fts WHERE chunk_id=?", (chunk_id,))
            conn.execute("DELETE FROM workspace_chunk_vector WHERE workspace_id=?", (workspace_id,))
            conn.execute("DELETE FROM workspace_embedding_cache WHERE workspace_id=?", (workspace_id,))
            conn.execute("DELETE FROM workspace_chunk WHERE workspace_id=?", (workspace_id,))
            conn.execute("DELETE FROM workspace_index_job WHERE workspace_id=?", (workspace_id,))
            conn.execute("DELETE FROM workspace_file_revision WHERE workspace_id=?", (workspace_id,))
            conn.execute("DELETE FROM workspace_artifact_ref WHERE workspace_id=?", (workspace_id,))
            conn.execute("DELETE FROM workspace_citation WHERE workspace_id=?", (workspace_id,))
            conn.execute("DELETE FROM workspace_conversation_ref WHERE workspace_id=?", (workspace_id,))
            conn.execute("DELETE FROM workspace_file_capture WHERE workspace_id=?", (workspace_id,))
            cursor = conn.execute("DELETE FROM workspace_file WHERE workspace_id=?", (workspace_id,))
            return cursor.rowcount

    def fts_healthy(self) -> bool:
        with self.read() as conn:
            return self._fts5_available(conn)
