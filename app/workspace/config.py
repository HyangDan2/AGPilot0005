"""R2-W workspace configuration (independent from the R1.3 runtime settings)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Tuple

from app.workspace.rootfs import AllowedRoot, parse_allowed_roots

_ENV_PREFIX = "AGCORE_WORKSPACE_"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DATA_DIR = _REPO_ROOT / "data"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(_ENV_PREFIX + name, default)


def _env_int(name: str, default: int) -> int:
    raw = _env(name, "")
    try:
        return int(raw) if raw.strip() else default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = _env(name, "")
    try:
        return float(raw) if raw.strip() else default
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name, "")
    if not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _default_state_dir() -> Path:
    configured = os.environ.get("AGCORE_STATE_DIR", "").strip()
    if configured:
        root = Path(configured).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        return root
    for candidate in (Path("/var/lib/hd2lab-agcore"), _DEFAULT_DATA_DIR):
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            if os.access(candidate, os.W_OK):
                return candidate
        except OSError:
            continue
    return _DEFAULT_DATA_DIR


def _scan_defaults():
    from app.workspace.scan_policy import DEFAULT_EXCLUDES

    return DEFAULT_EXCLUDES


@dataclass
class WorkspaceSettings:
    """Workspace engine settings. All values are env-overridable (`AGCORE_WORKSPACE_*`)."""

    enabled: bool = field(default_factory=lambda: _env_bool("ENABLED", False))
    db_path: str = field(default_factory=lambda: _env("DB_PATH", ""))
    storage_root: str = field(default_factory=lambda: _env("STORAGE_ROOT", ""))

    # Limits
    max_file_bytes: int = field(default_factory=lambda: _env_int("MAX_FILE_BYTES", 50 * 1024 * 1024))
    max_workspace_bytes: int = field(default_factory=lambda: _env_int("MAX_WORKSPACE_BYTES", 512 * 1024 * 1024))
    max_files_per_workspace: int = field(default_factory=lambda: _env_int("MAX_FILES_PER_WORKSPACE", 5000))
    max_workspaces_per_owner: int = field(default_factory=lambda: _env_int("MAX_WORKSPACES_PER_OWNER", 50))
    max_folders_per_workspace: int = field(default_factory=lambda: _env_int("MAX_FOLDERS_PER_WORKSPACE", 1000))
    upload_chunk_bytes: int = field(default_factory=lambda: _env_int("UPLOAD_CHUNK_BYTES", 1024 * 1024))
    sqlite_busy_timeout_ms: int = field(default_factory=lambda: _env_int("SQLITE_BUSY_TIMEOUT_MS", 5000))

    # Isolation
    service_isolation: bool = field(default_factory=lambda: _env_bool("SERVICE_ISOLATION", True))

    # Blocked upload types (no archive auto-extraction / no execution in scope)
    blocked_extensions: tuple = field(
        default_factory=lambda: tuple(
            e.strip().lower()
            for e in _env(
                "BLOCKED_EXTENSIONS",
                ".exe,.dll,.so,.dylib,.bat,.cmd,.com,.msi,.scr,.ps1,.sh,.jar,.app,.apk,.class",
            ).split(",")
            if e.strip()
        )
    )

    # Chunking
    chunk_target_tokens: int = field(default_factory=lambda: _env_int("CHUNK_TARGET_TOKENS", 768))
    chunk_max_tokens: int = field(default_factory=lambda: _env_int("CHUNK_MAX_TOKENS", 1024))
    chunk_overlap_tokens: int = field(default_factory=lambda: _env_int("CHUNK_OVERLAP_TOKENS", 96))

    # Indexing queue
    index_max_pending: int = field(default_factory=lambda: _env_int("INDEX_MAX_PENDING", 200))
    index_max_concurrency: int = field(default_factory=lambda: _env_int("INDEX_MAX_CONCURRENCY", 4))
    index_max_attempts: int = field(default_factory=lambda: _env_int("INDEX_MAX_ATTEMPTS", 3))
    index_job_timeout_seconds: float = field(default_factory=lambda: _env_float("INDEX_JOB_TIMEOUT_SECONDS", 300.0))
    index_max_chunks_per_file: int = field(default_factory=lambda: _env_int("INDEX_MAX_CHUNKS_PER_FILE", 5000))

    # Document parser (AGTools / AGPilot0006) — reuse, never reimplement
    agtools_enabled: bool = field(
        default_factory=lambda: _env_bool("AGTOOLS_ENABLED", os.environ.get("AGCORE_AGTOOLS_ENABLED", "true").lower() in {"1", "true", "yes"})
    )
    agtools_url: str = field(
        default_factory=lambda: _env("AGTOOLS_URL", os.environ.get("AGCORE_AGTOOLS_URL", "http://127.0.0.1:8006/api/v1"))
    )
    agtools_token: str = field(
        default_factory=lambda: _env("AGTOOLS_TOKEN", os.environ.get("AGCORE_AGTOOLS_TOKEN", ""))
    )
    agtools_timeout_seconds: float = field(
        default_factory=lambda: _env_float("AGTOOLS_TIMEOUT_SECONDS", float(os.environ.get("AGCORE_AGTOOLS_TIMEOUT_SECONDS", "20") or 20))
    )
    parser_poll_interval_seconds: float = field(default_factory=lambda: _env_float("PARSER_POLL_INTERVAL_SECONDS", 0.15))
    parser_max_wait_seconds: float = field(default_factory=lambda: _env_float("PARSER_MAX_WAIT_SECONDS", 240.0))
    parser_chunk_fetch_concurrency: int = field(default_factory=lambda: _env_int("PARSER_CHUNK_FETCH_CONCURRENCY", 8))

    # Embeddings
    embedding_provider: str = field(default_factory=lambda: _env("EMBEDDING_PROVIDER", "auto"))
    embedding_model: str = field(default_factory=lambda: _env("EMBEDDING_MODEL", "local-hash-v1"))
    embedding_dimension: int = field(default_factory=lambda: _env_int("EMBEDDING_DIMENSION", 512))
    embedding_batch_size: int = field(default_factory=lambda: _env_int("EMBEDDING_BATCH_SIZE", 32))
    embedding_max_input_tokens: int = field(default_factory=lambda: _env_int("EMBEDDING_MAX_INPUT_TOKENS", 8000))
    embedding_timeout_seconds: float = field(default_factory=lambda: _env_float("EMBEDDING_TIMEOUT_SECONDS", 15.0))
    embedding_url: str = field(default_factory=lambda: _env("EMBEDDING_URL", ""))
    embedding_api_key: str = field(default_factory=lambda: _env("EMBEDDING_API_KEY", ""))
    embedding_remote_model: str = field(default_factory=lambda: _env("EMBEDDING_REMOTE_MODEL", "text-embedding-3-small"))
    embedding_auto_index: bool = field(default_factory=lambda: _env_bool("EMBEDDING_AUTO_INDEX", True))
    # R21 FIX-01: the AI Gateway is a first-class embedding path (`/internal/{route}/embeddings`).
    # The model is never written here; it comes from the Gateway capability snapshot.
    embedding_gateway_url: str = field(
        default_factory=lambda: _env("EMBEDDING_GATEWAY_URL", os.environ.get("AGCORE_GATEWAY_URL", ""))
    )
    embedding_gateway_route: str = field(
        default_factory=lambda: _env("EMBEDDING_GATEWAY_ROUTE", os.environ.get("AGCORE_GATEWAY_ROUTE", ""))
    )
    embedding_gateway_token: str = field(
        default_factory=lambda: _env("EMBEDDING_GATEWAY_TOKEN", os.environ.get("AGCORE_GATEWAY_TOKEN", ""))
    )
    embedding_capability_file: str = field(default_factory=lambda: _env("EMBEDDING_CAPABILITY_FILE", ""))
    # WO-R34 D2: the Gateway is reached over its unix socket like the chat client; the model identity
    # and dimension come from the route's embedding profile (GET /internal/{route}/embedding-profile).
    embedding_gateway_socket: str = field(default_factory=lambda: _env("EMBEDDING_GATEWAY_SOCKET", ""))
    embedding_gateway_token_file: str = field(default_factory=lambda: _env("EMBEDDING_GATEWAY_TOKEN_FILE", ""))
    # WO-R34 D2: query-side template for instruction-tuned embedding models ("…{query}"); the Gateway
    # embedding profile's own ``query_template`` takes precedence. Documents are embedded as-is.
    embedding_query_template: str = field(default_factory=lambda: _env("EMBEDDING_QUERY_TEMPLATE", ""))

    # Retrieval / context
    search_default_top_k: int = field(default_factory=lambda: _env_int("SEARCH_DEFAULT_TOP_K", 8))
    search_max_top_k: int = field(default_factory=lambda: _env_int("SEARCH_MAX_TOP_K", 50))
    search_rrf_k: int = field(default_factory=lambda: _env_int("SEARCH_RRF_K", 60))
    search_min_score: float = field(default_factory=lambda: _env_float("SEARCH_MIN_SCORE", 0.0))
    # WO-R34 WP-04: retrieval-stage evidence floor. A result counts as evidence when enough of the
    # query's terms occur in it, or (semantic embedder only) its cosine similarity is high enough.
    # No result above either floor → ``no_answer``. Calibrated on the benchmark *dev* split.
    search_evidence_min_coverage: float = field(default_factory=lambda: _env_float("SEARCH_EVIDENCE_MIN_COVERAGE", 0.5))
    search_evidence_min_similarity: float = field(default_factory=lambda: _env_float("SEARCH_EVIDENCE_MIN_SIMILARITY", 0.55))
    adaptive_evidence_enabled: bool = field(default_factory=lambda: _env_bool("ADAPTIVE_EVIDENCE_ENABLED", False))
    evidence_distillation_enabled: bool = field(default_factory=lambda: _env_bool("EVIDENCE_DISTILLATION_ENABLED", False))
    adaptive_distillation_enabled: bool = field(default_factory=lambda: _env_bool("ADAPTIVE_DISTILLATION_ENABLED", False))
    vector_cache_max_bytes: int = field(default_factory=lambda: _env_int("VECTOR_CACHE_MAX_BYTES", 256 * 1024 * 1024))
    context_budget_tokens: int = field(
        default_factory=lambda: _env_int(
            "CONTEXT_BUDGET_TOKENS", int(os.environ.get("AGCORE_CONTEXT_BUDGET_TOKENS", "4096") or 4096)
        )
    )
    context_max_excerpt_tokens: int = field(default_factory=lambda: _env_int("CONTEXT_MAX_EXCERPT_TOKENS", 600))

    # Number of content revisions kept on disk per file (older blobs are pruned)
    revision_keep: int = field(default_factory=lambda: _env_int("REVISION_KEEP", 3))

    # ------------------------------------------------------------------ Amendment 01
    # Allowed roots for server-side folder workspaces: `id:/abs/path:owner|tenant|global[:ro]`.
    # Empty value → one personal default root under the state directory ({owner} expanded).
    allowed_roots: Tuple[AllowedRoot, ...] = field(
        default_factory=lambda: parse_allowed_roots(_env("ALLOWED_ROOTS", ""), default_root=_default_state_dir())
    )
    # Folder scan (watcher) settings
    watch_enabled: bool = field(default_factory=lambda: _env_bool("WATCH_ENABLED", True))
    watch_interval_seconds: float = field(default_factory=lambda: _env_float("WATCH_INTERVAL_SECONDS", 2.0))
    watch_max_workspaces_per_pass: int = field(default_factory=lambda: _env_int("WATCH_MAX_WORKSPACES_PER_PASS", 25))
    scan_excludes: Tuple[str, ...] = field(
        default_factory=lambda: tuple(
            name.strip()
            for name in _env("SCAN_EXCLUDES", ",".join(_scan_defaults())).split(",")
            if name.strip()
        )
    )
    scan_max_entries: int = field(default_factory=lambda: _env_int("SCAN_MAX_ENTRIES", 20000))
    scan_max_depth: int = field(default_factory=lambda: _env_int("SCAN_MAX_DEPTH", 24))
    # FIX-11: metadata rows committed per short workspace-lock section, and bounded background admission
    # scans (one per workspace at a time; the pool caps concurrent scans across workspaces).
    scan_commit_batch: int = field(default_factory=lambda: _env_int("SCAN_COMMIT_BATCH", 50))
    admission_scan_workers: int = field(default_factory=lambda: _env_int("ADMISSION_SCAN_WORKERS", 2))
    # Disconnecting a workspace must never delete the user's folder unless the operator opts in
    # *and* the request carries an explicit confirmation.
    allow_source_delete: bool = field(default_factory=lambda: _env_bool("ALLOW_SOURCE_DELETE", False))
    # Root admin surface (create folders under an allowed root) is separate from opening.
    allow_new_workspace_folder: bool = field(default_factory=lambda: _env_bool("ALLOW_NEW_WORKSPACE_FOLDER", True))

    # Event log retention
    max_events_per_workspace: int = field(default_factory=lambda: _env_int("MAX_EVENTS_PER_WORKSPACE", 5000))

    def state_dir(self) -> Path:
        return _default_state_dir()

    def resolved_db_path(self) -> Path:
        if self.db_path:
            return Path(self.db_path).expanduser()
        return self.state_dir() / "workspace.db"

    def resolved_storage_root(self) -> Path:
        if self.storage_root:
            return Path(self.storage_root).expanduser()
        return self.state_dir() / "workspace-storage"

    @classmethod
    def for_testing(cls, tmp_path, **overrides) -> "WorkspaceSettings":
        base = tmp_path if isinstance(tmp_path, Path) else Path(tmp_path)
        values = dict(
            enabled=True,
            db_path=str(base / "workspace.db"),
            storage_root=str(base / "storage"),
            max_file_bytes=1024 * 1024,
            max_workspace_bytes=4 * 1024 * 1024,
            max_files_per_workspace=50,
            max_workspaces_per_owner=10,
            embedding_provider="local",
            agtools_enabled=False,
            parser_poll_interval_seconds=0.01,
            parser_max_wait_seconds=5.0,
            allowed_roots=(
                AllowedRoot(
                    root_id="test",
                    path=str(base / "allowed"),
                    scope="global",
                    writable=True,
                    is_default=True,
                ),
            ),
            watch_interval_seconds=0.05,
        )
        values.update(overrides)
        return cls(**values)


_SETTINGS: Optional[WorkspaceSettings] = None


def get_settings() -> WorkspaceSettings:
    global _SETTINGS
    if _SETTINGS is None:
        _SETTINGS = WorkspaceSettings()
    return _SETTINGS


def reset_settings_cache() -> None:
    """Testing helper: drop the cached settings so env changes are visible."""

    global _SETTINGS
    _SETTINGS = None
