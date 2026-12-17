"""Workspace manager: identity, file lifecycle, access policy and storage orchestration."""
from __future__ import annotations

import base64
import binascii
import json
import contextlib
import contextvars
import hashlib
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from app.workspace import folder as folderfs
from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import (
    AccessLevel,
    AccessResult,
    AllowedRootInfo,
    ArtifactReference,
    ArtifactReferenceInput,
    ClientWriteDirective,
    ContentOrigin,
    FileContent,
    FileIdentity,
    FileKind,
    IndexState,
    IndexStorageInfo,
    InvalidRelativePath,
    RevisionStatus,
    RootStatus,
    ScopeView,
    WorkspaceError,
    WorkspaceErrorCode,
    WorkspaceIdentity,
    WorkspaceLifecycleState,
    WorkspaceRootInfo,
    WorkspaceStatus,
    WorkspaceStorageProvider,
    WorkspaceSyncResult,
    WorkspaceWatchStatus,
    WorkspaceWriteRequest,
    WorkspaceWriteResult,
    validate_relative_path,
)
from app.workspace.rootfs import AllowedRootPolicy, RootPolicyError
from app.workspace.storage import StorageError, WorkspaceStorage
from app.workspace.store import WorkspaceStore
from app.workspace.sync import FolderSyncService, ScanCancelled

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_RESERVED_NAMES = {"", ".", ".."}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# REV.01 A1: one catalogue / run-initialization pass validates the Workspace record (tenant/owner/service and
# lifecycle row) once per (manager, workspace, caller identity). The snapshot exists only inside
# ``validation_snapshot()`` (the pass), is never shared across requests, users or Workspaces, and is dropped when
# the pass ends or fails. Per-file access, delegation, pins and bytes are still checked on every read.
_VALIDATION_SNAPSHOT: "contextvars.ContextVar[Optional[Dict[Tuple[Any, ...], Dict[str, Any]]]]" = contextvars.ContextVar(
    "agcore_workspace_validation_snapshot", default=None)


@contextlib.contextmanager
def validation_snapshot():
    if _VALIDATION_SNAPSHOT.get() is not None:
        yield  # nested pass: the outer pass owns the snapshot
        return
    token = _VALIDATION_SNAPSHOT.set({})
    try:
        yield
    finally:
        _VALIDATION_SNAPSHOT.reset(token)


class WorkspaceFailure(Exception):
    """Domain failure carrying a contract error code and HTTP status."""

    def __init__(self, code: WorkspaceErrorCode, message: str = "", **context: Any) -> None:
        self.error = WorkspaceError(code=code, message=message or code.value, context=context)
        super().__init__(self.error.message)

    @property
    def status_code(self) -> int:
        return self.error.http_status


_CROSS_OS_INVALID_CHARS = re.compile(r'[<>:"/\\|?*]')
_WINDOWS_RESERVED_STEMS = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})


def validate_name(name: str, *, field: str = "name", max_length: int = 255) -> str:
    import unicodedata

    raw = name or ""
    if raw != raw.rstrip(" ."):
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, f"trailing space or dot rejected in {field}")
    cleaned = unicodedata.normalize("NFC", raw.strip())
    if cleaned in _RESERVED_NAMES:
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, f"invalid {field}")
    if len(cleaned) > max_length:
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, f"{field} too long")
    if _CONTROL_CHARS.search(cleaned) or _CROSS_OS_INVALID_CHARS.search(cleaned):
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, f"invalid characters in {field}")
    if cleaned.startswith(".") and cleaned in {".", ".."}:
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, f"invalid {field}")
    stem = cleaned.split(".", 1)[0].casefold()
    if stem in _WINDOWS_RESERVED_STEMS:
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, f"reserved device name in {field}")
    return cleaned


def validate_display_name(name: str, *, field: str = "workspace name", max_length: int = 120) -> str:
    """Workspace display name: surrounding whitespace is trimmed, then :func:`validate_name` applies.

    A display name is a label, not a path component, so leading/trailing spaces typed by a user
    are removed (pre-S01 behaviour, HF02 R-02) instead of rejected. Control characters are refused
    before trimming so a trailing tab/newline cannot be silently dropped. Every filesystem rule of
    :func:`validate_name` (NFC, length, empty, cross-OS characters, trailing dot, reserved names)
    still applies to the trimmed value. Names that become directories use :func:`validate_name`.
    """

    raw = name or ""
    if _CONTROL_CHARS.search(raw):
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, f"invalid characters in {field}")
    return validate_name(raw.strip(), field=field, max_length=max_length)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def _collect(chunks: Iterable[bytes], limit: int) -> bytes:
    """Join an upload stream, refusing anything over the per-file limit."""

    total = 0
    blocks: List[bytes] = []
    for chunk in chunks:
        if not chunk:
            continue
        total += len(chunk)
        if limit and total > limit:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_TOO_LARGE, limit_bytes=limit)
        blocks.append(chunk)
    if not blocks:
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "empty file")
    return b"".join(blocks)


def _write_payload(request: WorkspaceWriteRequest) -> bytes:
    if request.content is not None and request.content_base64 is not None:
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "provide content or content_base64, not both")
    if request.content is not None:
        return request.content.encode("utf-8")
    if request.content_base64 is not None:
        try:
            return base64.b64decode(request.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "content_base64 is not valid base64") from exc
    raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "content required")


class WorkspaceManager:
    """Implements the shared provider interface plus the file/index facing operations."""

    def __init__(
        self,
        store: WorkspaceStore,
        storage: WorkspaceStorage,
        settings: WorkspaceSettings,
        *,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        self.store = store
        self.storage = storage
        self.settings = settings
        self.clock = clock
        self._file_listeners: List[Callable[[str, Optional[Dict[str, Any]]], None]] = []
        self._policy: Optional[AllowedRootPolicy] = None
        self._sync_service: Optional[FolderSyncService] = None
        # FIX-11: background admission (enabled with the runtime workers; CLI/test builds keep the
        # synchronous initial scan, which the dedicated FIX-11 tests switch on explicitly).
        self._admission_pool: Optional[ThreadPoolExecutor] = None
        self._admission_guard = threading.Lock()
        self._admission_running: Dict[str, bool] = {}
        self._admission_rerun: Dict[str, bool] = {}

    # ------------------------------------------------------------------ helpers
    def add_file_listener(self, listener: Callable[[str, Optional[Dict[str, Any]]], None]) -> None:
        """Register a change sink (the indexer) without a hard dependency on it."""

        self._file_listeners.append(listener)

    def _notify_file(self, workspace_id: str, file_id: str) -> None:
        record = self.store.get_file(workspace_id, file_id)
        for listener in list(self._file_listeners):
            try:
                listener(workspace_id, record)
            except Exception:
                continue

    @staticmethod
    def _scope_ids(scope: ScopeView) -> tuple[str, str, str]:
        tenant = (getattr(scope, "tenant_id", "") or "").strip()
        owner = (getattr(scope, "owner_id", "") or "").strip()
        service = (getattr(scope, "service_id", "") or "").strip()
        if not tenant or not owner or tenant == "unauthenticated":
            raise WorkspaceFailure(WorkspaceErrorCode.FORBIDDEN, "unauthenticated scope")
        return tenant, owner, service

    def _workspace_record(self, workspace_id: str, scope: ScopeView) -> Dict[str, Any]:
        tenant, owner, service = self._scope_ids(scope)
        snapshot = _VALIDATION_SNAPSHOT.get()
        key = (id(self), workspace_id, tenant, owner, service)
        if snapshot is not None and key in snapshot:
            return dict(snapshot[key])
        record = self.store.get_workspace(workspace_id)
        if record is None or record["status"] == WorkspaceStatus.DELETED.value:
            raise WorkspaceFailure(WorkspaceErrorCode.WORKSPACE_NOT_FOUND, workspace_id=workspace_id)
        if record["tenant_id"] != tenant or record["owner_id"] != owner:
            # Cross-tenant/owner reads must look like a missing workspace.
            raise WorkspaceFailure(WorkspaceErrorCode.WORKSPACE_NOT_FOUND, workspace_id=workspace_id)
        if self.settings.service_isolation and record["service_id"] != service:
            raise WorkspaceFailure(WorkspaceErrorCode.WORKSPACE_NOT_FOUND, workspace_id=workspace_id)
        if snapshot is not None:
            snapshot[key] = dict(record)  # only a record that passed the checks; failures are never kept
        return record

    def workspace_identity(self, record: Dict[str, Any]) -> WorkspaceIdentity:
        return WorkspaceIdentity(
            workspace_id=record["workspace_id"],
            tenant_id=record["tenant_id"],
            owner_id=record["owner_id"],
            service_id=record["service_id"],
            name=record["name"],
            description=record["description"] or "",
            status=WorkspaceStatus(record["status"]),
            revision=int(record["revision"]),
            created_at=record["created_at"],
            updated_at=record["updated_at"],
            lifecycle_state=WorkspaceLifecycleState(record.get("lifecycle_state") or "open"),
            root=self._root_info(record),
            closed_at=record.get("closed_at"),
        )

    def _root_info(self, record: Dict[str, Any]) -> WorkspaceRootInfo:
        provider = WorkspaceStorageProvider(record.get("storage_provider") or WorkspaceStorageProvider.SERVER_MANAGED.value)
        root_path = record.get("root_path") or ""
        status = RootStatus.AVAILABLE
        if record.get("lifecycle_state") == WorkspaceLifecycleState.DELETED.value:
            status = RootStatus.MISSING
        elif provider is not WorkspaceStorageProvider.LOCAL_BROWSER and root_path:
            candidate = Path(root_path)
            if not candidate.exists() or not candidate.is_dir():
                status = RootStatus.MISSING
        return WorkspaceRootInfo(
            storage_provider=provider,
            root_id=record.get("root_id"),
            display_path=record.get("display_path") or root_path or "",
            allowed_root_id=record.get("root_id") if provider is not WorkspaceStorageProvider.SERVER_MANAGED else None,
            read_only=bool(record.get("read_only")),
            zero_copy=bool(record.get("zero_copy")) or provider is not WorkspaceStorageProvider.SERVER_MANAGED,
            server_side_path_access=provider is not WorkspaceStorageProvider.LOCAL_BROWSER,
            client_handle_id=record.get("client_handle_id"),
            opened_at=record.get("opened_at"),
            status=status,
        )

    def _display_path(self, workspace_id: str, record: Dict[str, Any]) -> str:
        parts = [record["name"]]
        parent_id = record["parent_id"]
        guard = 0
        while parent_id and guard < 64:
            parent = self.store.get_file(workspace_id, parent_id, include_deleted=True)
            if parent is None:
                break
            parts.append(parent["name"])
            parent_id = parent["parent_id"]
            guard += 1
        return "/" + "/".join(reversed(parts))

    def file_identity(self, record: Dict[str, Any], provider: Optional[WorkspaceStorageProvider] = None,
                      *, path: Optional[str] = None) -> FileIdentity:
        workspace_id = record["workspace_id"]
        status = record.get("index_status")
        origin = record.get("origin") or ContentOrigin.BLOB.value
        if provider is None:
            workspace = self.store.get_workspace(workspace_id)
            provider = WorkspaceStorageProvider(
                (workspace or {}).get("storage_provider") or WorkspaceStorageProvider.SERVER_MANAGED.value
            )
        return FileIdentity(
            file_id=record["file_id"],
            workspace_id=workspace_id,
            parent_id=record["parent_id"],
            kind=FileKind(record["kind"]),
            name=record["name"],
            path=path if path is not None else self._display_path(workspace_id, record),
            mime_type=record.get("mime_type"),
            size_bytes=int(record.get("size_bytes") or 0),
            content_hash=record.get("content_hash"),
            revision=int(record.get("revision") or 0),
            index_status=IndexState(status) if status else None,
            created_at=record["created_at"],
            updated_at=record["updated_at"],
            storage_provider=provider,
            content_origin=ContentOrigin(origin),
            relative_path=record.get("rel_path"),
            synced_at=record.get("synced_at"),
            capabilities=self._capabilities(record),
        )

    def _capabilities(self, record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if record.get("kind") != FileKind.FILE.value:
            return None
        from app.workspace.capabilities import file_capabilities
        from app.workspace.ingest import _is_textual

        return file_capabilities(
            record["name"], record.get("mime_type"), record.get("index_status"), record.get("index_error"),
            textual=_is_textual(record["name"], record.get("mime_type")),
            embeddings_enabled=(self.settings.embedding_provider or "auto").strip().lower() not in ("none", "off", "disabled"),
        )

    def _emit(
        self,
        workspace_id: str,
        file_id: Optional[str],
        event_type: str,
        revision: int = 0,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        try:
            self.store.append_event(workspace_id, file_id, event_type, revision, self.clock(), payload)
        except Exception:  # pragma: no cover - event log must never break the operation
            pass

    # ------------------------------------------------------------------ workspace CRUD
    def create_workspace(self, scope: ScopeView, name: str, description: str = "") -> WorkspaceIdentity:
        tenant, owner, service = self._scope_ids(scope)
        clean_name = validate_display_name(name, field="workspace name", max_length=120)
        if self.store.count_workspaces(tenant, owner) >= self.settings.max_workspaces_per_owner:
            raise WorkspaceFailure(WorkspaceErrorCode.QUOTA_EXCEEDED, "workspace limit reached")
        stamp = self.clock()
        record = {
            "workspace_id": _new_id("ws"),
            "tenant_id": tenant,
            "owner_id": owner,
            "service_id": service,
            "name": clean_name,
            "description": (description or "").strip()[:2000],
            "status": WorkspaceStatus.ACTIVE.value,
            "revision": 1,
            "created_at": stamp,
            "updated_at": stamp,
            "storage_provider": WorkspaceStorageProvider.SERVER_MANAGED.value,
            "root_id": None,
            "root_path": None,
            "display_path": "",
            "lifecycle_state": WorkspaceLifecycleState.OPEN.value,
            "read_only": 0,
            "zero_copy": 0,
            "client_handle_id": None,
            "opened_at": stamp,
            "closed_at": None,
        }
        self.store.create_workspace(record)
        self.storage.workspace_dir(tenant, record["workspace_id"]).mkdir(parents=True, exist_ok=True)
        self._emit(record["workspace_id"], None, "workspace.created", 1)
        return self.workspace_identity(record)

    def list_workspaces(self, scope: ScopeView) -> List[WorkspaceIdentity]:
        tenant, owner, _service = self._scope_ids(scope)
        service = None
        if self.settings.service_isolation:
            service = (getattr(scope, "service_id", "") or "").strip()
        return [self.workspace_identity(r) for r in self.store.list_workspaces(tenant, owner, service)]

    def get_workspace(self, workspace_id: str, scope: ScopeView) -> WorkspaceIdentity:
        return self.workspace_identity(self._workspace_record(workspace_id, scope))

    def check_workspace_access(self, workspace_id: str, scope: ScopeView) -> AccessResult:
        try:
            self._workspace_record(workspace_id, scope)
        except WorkspaceFailure as failure:
            return AccessResult(workspace_id=workspace_id, level=AccessLevel.NONE, reason=failure.error.code.value)
        return AccessResult(workspace_id=workspace_id, level=AccessLevel.ADMIN, reason="owner")

    def update_workspace(
        self,
        workspace_id: str,
        scope: ScopeView,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        expected_revision: Optional[int] = None,
    ) -> WorkspaceIdentity:
        record = self._workspace_record(workspace_id, scope)
        if expected_revision is not None and int(record["revision"]) != int(expected_revision):
            raise WorkspaceFailure(
                WorkspaceErrorCode.REVISION_CONFLICT,
                expected_revision=expected_revision,
                current_revision=record["revision"],
            )
        fields: Dict[str, Any] = {"updated_at": self.clock(), "revision": int(record["revision"]) + 1}
        if name is not None:
            fields["name"] = validate_display_name(name, field="workspace name", max_length=120)
        if description is not None:
            fields["description"] = (description or "").strip()[:2000]
        self.store.update_workspace(workspace_id, fields)
        self._emit(workspace_id, None, "workspace.updated", int(fields["revision"]))
        return self.get_workspace(workspace_id, scope)

    def delete_workspace(self, workspace_id: str, scope: ScopeView) -> Dict[str, Any]:
        """Delete a workspace. For an external root this only releases the binding (§A1.6)."""

        return self.disconnect_workspace(workspace_id, scope, delete_source_files=False)

    # ------------------------------------------------------------------ Amendment 01
    # Allowed roots, folder lifecycle, zero-copy sync and the common write contract.
    @property
    def allowed_root_policy(self) -> AllowedRootPolicy:
        if self._policy is None:
            protected = [self.settings.resolved_db_path(), self.settings.resolved_storage_root()]
            self._policy = AllowedRootPolicy(self.settings.allowed_roots, protected_paths=protected)
        return self._policy

    @property
    def sync_service(self) -> FolderSyncService:
        if self._sync_service is None:
            self._sync_service = FolderSyncService(self, self.settings)
        return self._sync_service

    def allowed_roots(self, scope: ScopeView) -> List[AllowedRootInfo]:
        tenant, owner, _service = self._scope_ids(scope)
        return self.allowed_root_policy.describe(tenant, owner)

    @staticmethod
    def _root_failure(exc: RootPolicyError) -> WorkspaceFailure:
        try:
            code = WorkspaceErrorCode(exc.code)
        except ValueError:
            code = WorkspaceErrorCode.INVALID_PATH
        return WorkspaceFailure(code, str(exc))

    @staticmethod
    def _folder_failure(exc: Exception) -> WorkspaceFailure:
        code = getattr(exc, "code", "invalid_path")
        try:
            mapped = WorkspaceErrorCode(code)
        except ValueError:
            mapped = WorkspaceErrorCode.INVALID_REQUEST
        return WorkspaceFailure(mapped, str(exc))

    @staticmethod
    def _is_folder_backed(record: Dict[str, Any]) -> bool:
        return bool(record.get("root_path")) and WorkspaceStorageProvider(
            record.get("storage_provider") or WorkspaceStorageProvider.SERVER_MANAGED.value
        ) in {
            WorkspaceStorageProvider.SERVER_MANAGED,
            WorkspaceStorageProvider.SERVER_MOUNTED_FOLDER,
        }

    @staticmethod
    def _is_local_browser(record: Dict[str, Any]) -> bool:
        return (
            WorkspaceStorageProvider(record.get("storage_provider") or WorkspaceStorageProvider.SERVER_MANAGED.value)
            is WorkspaceStorageProvider.LOCAL_BROWSER
        )

    def _require_open(self, record: Dict[str, Any], *, for_write: bool = False) -> None:
        if record.get("lifecycle_state") == WorkspaceLifecycleState.CLOSED.value:
            raise WorkspaceFailure(WorkspaceErrorCode.WORKSPACE_CLOSED, workspace_id=record.get("workspace_id"))
        if self._is_folder_backed(record):
            self._root_path(record, for_write=for_write)

    def ensure_open(self, workspace_id: str, scope: ScopeView) -> WorkspaceIdentity:
        """Access check plus lifecycle gate, for read surfaces outside the file API."""

        record = self._workspace_record(workspace_id, scope)
        self._require_open(record)
        return self.workspace_identity(record)

    def _require_writable(self, record: Dict[str, Any]) -> None:
        self._require_open(record, for_write=True)
        if int(record.get("read_only") or 0):
            # HF03 Live Delta D02: refused before anything is written. The marker keeps the refusal a known
            # outcome (not "side effect unconfirmed") so the model is told the real limit.
            raise WorkspaceFailure(
                WorkspaceErrorCode.READ_ONLY_WORKSPACE,
                "This Workspace is read-only (a browser-connected local folder is a read-only snapshot); nothing "
                "was written. Files cannot be created or changed here with any write tool.",
                workspace_id=record.get("workspace_id"), effect="not_applied", stage="preflight",
                storage_provider=record.get("storage_provider"),
            )

    def _root_path(self, record: Dict[str, Any], *, for_write: bool = False) -> Path:
        root_path = record.get("root_path") or ""
        if not root_path:
            raise WorkspaceFailure(WorkspaceErrorCode.ROOT_UNAVAILABLE, workspace_id=record.get("workspace_id"))
        try:
            return self.allowed_root_policy.resolve(
                record["tenant_id"],
                record["owner_id"],
                root_path,
                root_id=record.get("root_id"),
                for_write=for_write,
            ).path
        except RootPolicyError as exc:
            raise self._root_failure(exc) from exc

    # -- open / new / local browser ------------------------------------------------
    def open_folder(
        self,
        scope: ScopeView,
        path: str,
        *,
        name: Optional[str] = None,
        read_only: bool = False,
        root_id: Optional[str] = None,
    ) -> WorkspaceIdentity:
        tenant, owner, service = self._scope_ids(scope)
        try:
            resolved = self.allowed_root_policy.resolve(
                tenant, owner, path, root_id=root_id, must_exist=True, for_write=not read_only
            )
        except RootPolicyError as exc:
            raise self._root_failure(exc) from exc

        # Idempotent open: the same folder for the same owner returns the live workspace.
        for existing in self.store.list_workspaces(tenant, owner, None if not self.settings.service_isolation else service):
            if existing.get("root_path") == str(resolved.path) and existing.get("lifecycle_state") != "deleted":
                return self.workspace_identity(existing)

        if self.store.count_workspaces(tenant, owner) >= self.settings.max_workspaces_per_owner:
            raise WorkspaceFailure(WorkspaceErrorCode.QUOTA_EXCEEDED, "workspace limit reached")
        # FIX-11 §7.3: a root that cannot actually be listed is never admitted as connected.
        self._probe_root(Path(resolved.path))

        clean_name = validate_display_name(
            name or Path(resolved.path).name or resolved.root.root_id,
            field="workspace name",
            max_length=120,
        )
        stamp = self.clock()
        record = {
            "workspace_id": _new_id("ws"),
            "tenant_id": tenant,
            "owner_id": owner,
            "service_id": service,
            "name": clean_name,
            "description": "",
            "status": WorkspaceStatus.ACTIVE.value,
            "revision": 1,
            "created_at": stamp,
            "updated_at": stamp,
            "storage_provider": WorkspaceStorageProvider.SERVER_MOUNTED_FOLDER.value,
            "root_id": resolved.root.root_id,
            "root_path": str(resolved.path),
            "display_path": resolved.display_path,
            "lifecycle_state": WorkspaceLifecycleState.OPEN.value,
            "read_only": 1 if (read_only or not resolved.writable) else 0,
            "zero_copy": 1,
            "client_handle_id": None,
            "opened_at": stamp,
            "closed_at": None,
        }
        self.store.create_workspace(record)
        self._emit(record["workspace_id"], None, "workspace.opened", 1, {"provider": record["storage_provider"], "path": str(resolved.path)})
        if not self.schedule_scan(record, initial=True):
            self._initial_sync(record)
        return self.get_workspace(record["workspace_id"], scope)

    def new_workspace(
        self,
        scope: ScopeView,
        name: str,
        *,
        description: str = "",
        parent_path: Optional[str] = None,
        root_id: Optional[str] = None,
    ) -> WorkspaceIdentity:
        tenant, owner, service = self._scope_ids(scope)
        if not self.settings.allow_new_workspace_folder:
            raise WorkspaceFailure(WorkspaceErrorCode.FORBIDDEN, "new folder workspace disabled")
        clean_name = validate_name(name, field="workspace name", max_length=120)
        policy = self.allowed_root_policy
        if parent_path:
            try:
                resolved = policy.resolve(
                    tenant, owner, parent_path, root_id=root_id, must_exist=False, for_write=True
                )
            except RootPolicyError as exc:
                raise self._root_failure(exc) from exc
            base = resolved.path
        else:
            roots = policy.visible_roots(tenant, owner)
            if not roots:
                raise WorkspaceFailure(WorkspaceErrorCode.PATH_OUTSIDE_ALLOWED_ROOT, "no allowed root configured")
            if root_id is None:
                selected_root = next((item for item in roots if item.root.is_default), roots[0])
            else:
                selected_root = next((item for item in roots if item.root.root_id == root_id), None)
                if selected_root is None:
                    raise WorkspaceFailure(WorkspaceErrorCode.PATH_OUTSIDE_ALLOWED_ROOT, "unknown allowed root")
            try:
                resolved = policy.resolve(
                    tenant, owner, str(selected_root.path),
                    root_id=selected_root.root.root_id, must_exist=False, for_write=True,
                )
            except RootPolicyError as exc:
                raise self._root_failure(exc) from exc
            base = resolved.path
        try:
            policy.assert_inside(base, clean_name)
        except RootPolicyError as exc:
            raise self._root_failure(exc) from exc
        target = Path(base) / clean_name
        if target.exists():
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_EXISTS, name=clean_name)
        try:
            base.mkdir(parents=True, exist_ok=True)
            target.mkdir(mode=0o755, exist_ok=True)
        except OSError as exc:
            raise WorkspaceFailure(WorkspaceErrorCode.ROOT_UNAVAILABLE, str(exc)[:200]) from exc
        if not target.is_dir():
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_EXISTS, name=clean_name)

        if self.store.count_workspaces(tenant, owner) >= self.settings.max_workspaces_per_owner:
            raise WorkspaceFailure(WorkspaceErrorCode.QUOTA_EXCEEDED, "workspace limit reached")
        stamp = self.clock()
        record = {
            "workspace_id": _new_id("ws"),
            "tenant_id": tenant,
            "owner_id": owner,
            "service_id": service,
            "name": clean_name,
            "description": (description or "").strip()[:2000],
            "status": WorkspaceStatus.ACTIVE.value,
            "revision": 1,
            "created_at": stamp,
            "updated_at": stamp,
            "storage_provider": WorkspaceStorageProvider.SERVER_MANAGED.value,
            "root_id": resolved.root.root_id,
            "root_path": str(target),
            "display_path": str(target),
            "lifecycle_state": WorkspaceLifecycleState.OPEN.value,
            "read_only": 0,
            "zero_copy": 1,
            "client_handle_id": None,
            "opened_at": stamp,
            "closed_at": None,
        }
        self.store.create_workspace(record)
        self._emit(record["workspace_id"], None, "workspace.created", 1, {"provider": record["storage_provider"], "path": str(target)})
        self._initial_sync(record)
        return self.get_workspace(record["workspace_id"], scope)

    def create_local_browser_workspace(
        self,
        scope: ScopeView,
        name: str,
        *,
        client_handle_id: str,
        entries: Sequence[Any] = (),
        display_path: str = "",
        description: str = "",
        read_only: bool = True,
    ) -> WorkspaceIdentity:
        """Register a browser-picked folder. The server never learns a server-side path (§A1.8)."""

        tenant, owner, service = self._scope_ids(scope)
        clean_name = validate_display_name(name, field="workspace name", max_length=120)
        handle = (client_handle_id or "").strip()
        if not handle or len(handle) > 128 or _CONTROL_CHARS.search(handle):
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "invalid client_handle_id")
        if self.store.count_workspaces(tenant, owner) >= self.settings.max_workspaces_per_owner:
            raise WorkspaceFailure(WorkspaceErrorCode.QUOTA_EXCEEDED, "workspace limit reached")
        stamp = self.clock()
        record = {
            "workspace_id": _new_id("ws"),
            "tenant_id": tenant,
            "owner_id": owner,
            "service_id": service,
            "name": clean_name,
            "description": (description or "").strip()[:2000],
            "status": WorkspaceStatus.ACTIVE.value,
            "revision": 1,
            "created_at": stamp,
            "updated_at": stamp,
            "storage_provider": WorkspaceStorageProvider.LOCAL_BROWSER.value,
            "root_id": None,
            "root_path": None,
            "display_path": (display_path or clean_name)[:512],
            "lifecycle_state": WorkspaceLifecycleState.OPEN.value,
            "read_only": 1 if read_only else 0,
            "zero_copy": 1,
            "client_handle_id": handle,
            "opened_at": stamp,
            "closed_at": None,
        }
        self.store.create_workspace(record)
        self._emit(record["workspace_id"], None, "workspace.opened", 1, {"provider": record["storage_provider"]})
        # WP-06: the same scan exclusions as a server folder (.git, caches, .gitignore rules), so a
        # source-code folder registers its sources instead of VCS internals.
        from app.workspace.scan_policy import policy_for_entries

        def _field(entry: Any, key: str) -> Any:
            return entry.get(key) if isinstance(entry, dict) else getattr(entry, key, None)

        policy = policy_for_entries(
            ((str(_field(entry, "path") or ""), _field(entry, "text")) for entry in entries),
            self.settings.scan_excludes,
        )
        for entry in entries:
            kind = _field(entry, "kind")
            kind = getattr(kind, "value", kind) or FileKind.FILE.value
            if policy.excluded(str(_field(entry, "path") or ""), is_dir=kind == FileKind.FOLDER.value):
                continue
            self._register_browser_entry(record, entry)
        return self.get_workspace(record["workspace_id"], scope)

    def _register_browser_entry(self, workspace: Dict[str, Any], entry: Any) -> Optional[str]:
        rel_raw = getattr(entry, "path", None) if not isinstance(entry, dict) else entry.get("path")
        try:
            rel = validate_relative_path(str(rel_raw or ""))
        except InvalidRelativePath:
            return None
        kind = (getattr(entry, "kind", None) if not isinstance(entry, dict) else entry.get("kind")) or FileKind.FILE
        if hasattr(kind, "value"):
            kind = kind.value
        if len(rel) > 1024:
            return None
        parent_id = self._ensure_folder_rows(workspace["workspace_id"], rel.rsplit("/", 1)[0] if "/" in rel else "")
        if kind == FileKind.FOLDER.value:
            if self.store.find_file_by_name(workspace["workspace_id"], parent_id, rel.rsplit("/", 1)[-1]) is None:
                return self._insert_browser_row(workspace, rel, parent_id, FileKind.FOLDER, 0, None)
            return None
        text = getattr(entry, "text", None) if not isinstance(entry, dict) else entry.get("text")
        size = int((getattr(entry, "size_bytes", 0) if not isinstance(entry, dict) else entry.get("size_bytes")) or 0)
        digest = (getattr(entry, "content_hash", None) if not isinstance(entry, dict) else entry.get("content_hash")) or None
        payload = text.encode("utf-8") if isinstance(text, str) else b""
        if not digest and payload:
            digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        if not size:
            size = len(payload)
        # WP-06: a file whose content the browser did not send (binary, over the size budget) can
        # still be listed, but the server has nothing to index. It is SKIPPED with a reason, not
        # queued for an index job that can only fail with storage_unavailable.
        file_id = self._insert_browser_row(
            workspace, rel, parent_id, FileKind.FILE, size, digest,
            not_captured=not payload and not digest,
        )
        if payload:
            self.store.put_capture(workspace["workspace_id"], file_id, 1, payload.decode("utf-8", errors="replace"), self.clock())
        return file_id

    def _insert_browser_row(
        self,
        workspace: Dict[str, Any],
        rel: str,
        parent_id: Optional[str],
        kind: FileKind,
        size: int,
        digest: Optional[str],
        *,
        not_captured: bool = False,
    ) -> str:
        stamp = self.clock()
        file_id = _new_id("wf")
        name = rel.rsplit("/", 1)[-1]
        self.store.insert_file(
            {
                "file_id": file_id,
                "workspace_id": workspace["workspace_id"],
                "parent_id": parent_id,
                "kind": kind.value,
                "name": name,
                "mime_type": mimetypes.guess_type(name)[0] if kind is FileKind.FILE else None,
                "size_bytes": size,
                "content_hash": digest,
                "revision": 1,
                "index_status": (
                    IndexState.SKIPPED.value if kind is FileKind.FILE and not_captured
                    else IndexState.PENDING.value if kind is FileKind.FILE and digest else None
                ),
                "index_error": "content_not_captured" if kind is FileKind.FILE and not_captured else None,
                "index_updated_at": stamp,
                "created_at": stamp,
                "updated_at": stamp,
                "deleted_at": None,
                "origin": "external",
                "rel_path": rel,
                "ext_mtime": None,
                "synced_at": stamp,
            }
        )
        if kind is FileKind.FILE and digest:
            self.store.add_revision(
                {
                    "file_id": file_id,
                    "workspace_id": workspace["workspace_id"],
                    "revision": 1,
                    "content_hash": digest,
                    "size_bytes": size,
                    "blob_key": "browser",
                    "parser_version": None,
                    "created_at": stamp,
                }
            )
        self._emit(workspace["workspace_id"], file_id, "file.created", 1, {"provider": "local_browser", "path": rel})
        if kind is FileKind.FILE and not not_captured:
            self._notify_file(workspace["workspace_id"], file_id)
        return file_id

    def _ensure_folder_rows(self, workspace_id: str, rel_dir: str) -> Optional[str]:
        """Create folder rows for `rel_dir` and return the deepest folder id (external layout)."""

        if not rel_dir:
            return None
        parent_id: Optional[str] = None
        prefix = ""
        for part in rel_dir.split("/"):
            prefix = f"{prefix}/{part}" if prefix else part
            row = self.store.get_file_by_rel_path(workspace_id, prefix)
            if row is not None and row["kind"] == FileKind.FOLDER.value:
                parent_id = row["file_id"]
                continue
            existing = self.store.find_file_by_name(workspace_id, parent_id, part)
            if existing is not None and existing["kind"] == FileKind.FOLDER.value:
                parent_id = existing["file_id"]
                continue
            stamp = self.clock()
            file_id = _new_id("wf")
            file_id = self._insert_folder(
                {
                    "file_id": file_id,
                    "workspace_id": workspace_id,
                    "parent_id": parent_id,
                    "kind": FileKind.FOLDER.value,
                    "name": part,
                    "mime_type": None,
                    "size_bytes": 0,
                    "content_hash": None,
                    "revision": 1,
                    "index_status": None,
                    "index_error": None,
                    "index_updated_at": None,
                    "created_at": stamp,
                    "updated_at": stamp,
                    "deleted_at": None,
                    "origin": "external",
                    "rel_path": prefix,
                    "ext_mtime": None,
                    "synced_at": stamp,
                },
                existing=(parent_id, part),
            )
            parent_id = file_id
        return parent_id

    def _insert_folder(self, record: Dict[str, Any], *, existing: Tuple[Optional[str], str]) -> str:
        """Insert a folder row; if a concurrent request created the same folder first, reuse it.

        WO-INT-03 (QP-16 under load): folder creation was check-then-insert, so two writes into
        the same new folder raced and the loser surfaced the UNIQUE violation as HTTP 500.
        """
        try:
            self.store.insert_file(record)
            return record["file_id"]
        except sqlite3.IntegrityError:
            parent_id, name = existing
            winner = self.store.find_file_by_name(record["workspace_id"], parent_id, name)
            if winner is None or winner["kind"] != FileKind.FOLDER.value:
                raise
            return winner["file_id"]

    # ------------------------------------------------------------------ FIX-11 admission
    def _probe_root(self, root: Path) -> None:
        try:
            with os.scandir(root) as iterator:
                next(iterator, None)
        except OSError as exc:
            raise self._folder_failure(folderfs.FolderError("root_unavailable", "folder is not readable")) from exc

    @property
    def background_admission(self) -> bool:
        return self._admission_pool is not None

    def enable_background_admission(self) -> None:
        with self._admission_guard:
            if self._admission_pool is None:
                workers = max(1, int(getattr(self.settings, "admission_scan_workers", 2) or 2))
                self._admission_pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ws-admission")

    def shutdown_background(self, wait: bool = True) -> None:
        with self._admission_guard:
            pool, self._admission_pool = self._admission_pool, None
        if pool is not None:
            for workspace_id in list(self._admission_running):
                self.sync_service.cancel(workspace_id, "shutdown")
            pool.shutdown(wait=wait, cancel_futures=True)

    def schedule_scan(self, record: Dict[str, Any], *, initial: bool = False) -> bool:
        """Queue a background scan of one folder workspace; False when background admission is off.

        One scan per workspace at a time: a request while one runs asks for one rerun afterwards
        (never a second concurrent job on the same path)."""

        if not self._is_folder_backed(record):
            return False
        workspace_id = record["workspace_id"]
        with self._admission_guard:
            pool = self._admission_pool
            if pool is None:
                return False
            if self._admission_running.get(workspace_id):
                self._admission_rerun[workspace_id] = True
                return True
            self._admission_running[workspace_id] = True
        self.sync_service.mark_queued(workspace_id)
        pool.submit(self._run_admission_scan, workspace_id, initial)
        return True

    def _run_admission_scan(self, workspace_id: str, initial: bool) -> None:
        try:
            while True:
                record = self.store.get_workspace(workspace_id)
                if record is None or record.get("lifecycle_state") != WorkspaceLifecycleState.OPEN.value:
                    return
                try:
                    if initial:
                        self._initial_sync(record)
                    else:
                        self.sync_workspace_record(record, full=False)
                except ScanCancelled:
                    return
                except Exception:  # noqa: BLE001 - recorded in scan/watch state and events
                    return
                with self._admission_guard:
                    if not self._admission_rerun.pop(workspace_id, False):
                        return
                initial = False
        finally:
            with self._admission_guard:
                self._admission_running.pop(workspace_id, None)
                self._admission_rerun.pop(workspace_id, None)

    def scan_status(self, workspace_id: str) -> Dict[str, Any]:
        status = self.sync_service.scan_status(workspace_id)
        if status["state"] == "idle" and not self._is_folder_backed(self.store.get_workspace(workspace_id) or {}):
            status["state"] = "ready"  # no folder to scan: metadata is written directly
            status["scan_applicable"] = False
            return status
        status["scan_applicable"] = True
        if status["state"] == "idle":
            state = self.store.get_watch_state(workspace_id) or {}
            # After a restart the in-memory state is gone. CLOSE-03 ADDENDUM 02 R03: the last completed scan's
            # persisted summary is restored; without one (legacy / unreadable) the counts stay UNKNOWN.
            summary = None
            raw = state.get("last_scan_summary")
            if raw:
                try:
                    import json as _json

                    parsed = _json.loads(raw)
                    if isinstance(parsed, dict) and parsed.get("version") == 1:
                        summary = parsed
                except ValueError:
                    summary = None
            error = state.get("last_error")
            from app.workspace.sync import PARTIAL_SCAN_CODES

            only_partial = bool(error) and all(code.strip() in PARTIAL_SCAN_CODES for code in str(error).split(";"))
            if summary is not None and state.get("last_scan_at") and (not error or only_partial):
                status["state"] = "ready"
                status.update({"discovered": summary.get("discovered"), "partial": bool(summary.get("partial")),
                               "excluded": summary.get("excluded"), "excluded_reasons": summary.get("excluded_reasons") or {},
                               "discovery_complete": summary.get("discovery_complete"),
                               "finished_at": summary.get("finished_at"), "restored": True})
                status["error"] = None
            else:
                status["state"] = "ready" if state.get("last_scan_at") and not error else (
                    "error" if error else "pending")
                status["error"] = error
                status["summary_unknown"] = True
        return status

    def reconcile_admissions(self) -> int:
        """Restart reconciliation: open folder workspaces whose initial scan never completed are
        scanned again in the background (index jobs are requeued by `recover`)."""

        scheduled = 0
        for workspace in self.store.list_all_workspaces():
            if workspace.get("status") == "deleted" or workspace.get("lifecycle_state") != "open":
                continue
            if not self._is_folder_backed(workspace):
                continue
            state = self.store.get_watch_state(workspace["workspace_id"]) or {}
            if state.get("last_scan_at"):
                continue
            if self.schedule_scan(workspace, initial=True):
                scheduled += 1
        return scheduled

    def register_external_path(self, workspace_id: str, scope: ScopeView, rel: str) -> Optional[str]:
        """On-demand read before the scan reached a file (same root/path/exclusion gate)."""

        record = self._workspace_record(workspace_id, scope)
        self._require_open(record)
        if not self._is_folder_backed(record):
            return None
        try:
            return self.sync_service.register_path(record, rel)
        except folderfs.FolderError as exc:
            raise self._folder_failure(exc) from exc

    def _initial_sync(self, record: Dict[str, Any]) -> None:
        """First scan after open/new. A failure closes the workspace instead of leaving it half-open."""

        try:
            result = self.sync_service.sync(record, full=True)
        except ScanCancelled:
            raise
        except Exception as exc:  # folder unreadable or race
            stamp = self.clock()
            self.store.update_workspace(
                record["workspace_id"],
                {
                    "lifecycle_state": WorkspaceLifecycleState.CLOSED.value,
                    "closed_at": stamp,
                    "updated_at": stamp,
                    "revision": int(record["revision"]) + 1,
                },
            )
            self.store.upsert_watch_state(
                record["workspace_id"],
                {"last_scan_at": stamp, "last_error": str(exc)[:300], "watching": 0, "updated_at": stamp},
            )
            self._emit(record["workspace_id"], None, "workspace.open_failed", 1, {"error": str(exc)[:300]})
            raise self._folder_failure(exc) from exc
        self._record_sync(record["workspace_id"], result)

    def _record_sync(self, workspace_id: str, result: WorkspaceSyncResult, *, error: Optional[str] = None) -> None:
        current = self.store.get_watch_state(workspace_id) or {}
        delta = result.created + result.modified + result.moved + result.deleted
        stamp = self.clock()
        # CLOSE-03 ADDENDUM 02 R03: this pass's own summary (never another generation's in-memory state)
        import json as _json
        from app.workspace.sync import PARTIAL_SCAN_CODES, exclusion_fields

        partial = any(e.get("code") in PARTIAL_SCAN_CODES for e in result.errors)
        from app.workspace.sync import excluded_paths

        paths, truncated = excluded_paths(result.errors)
        summary = {"discovered": int(result.scanned), **exclusion_fields(result.errors), "partial": partial,
                   "finished_at": result.finished_at or stamp, "version": 1,
                   # REV.01 R06: which paths this pass excluded (bounded), so a lookup can state an exact reason
                   "excluded_paths": paths, "excluded_paths_truncated": truncated}
        self.store.upsert_watch_state(
            workspace_id,
            {
                "last_scan_summary": _json.dumps(summary),
                "last_scan_at": result.finished_at or stamp,
                "last_change_at": stamp if delta else current.get("last_change_at"),
                "changes_total": int(current.get("changes_total") or 0) + delta,
                "last_error": error,
                "watching": 1,
                "updated_at": stamp,
            },
        )

    # -- close / reopen / disconnect ------------------------------------------------
    def close_workspace(self, workspace_id: str, scope: ScopeView, reason: str = "") -> WorkspaceIdentity:
        record = self._workspace_record(workspace_id, scope)
        if record.get("lifecycle_state") == WorkspaceLifecycleState.CLOSED.value:
            return self.workspace_identity(record)
        stamp = self.clock()
        # FIX-11: an in-flight background scan is superseded and, because its commit sections re-check
        # the lifecycle under this same lock, can never commit after the close.
        self.sync_service.cancel(workspace_id, "workspace_closed")
        with self.sync_service.workspace_lock(workspace_id):
            for file_row in self.store.list_files(workspace_id, recursive=True, include_deleted=False):
                self.store.cancel_jobs_for_file(file_row["file_id"], stamp, reason="workspace_closed")
            self.store.update_workspace(
                workspace_id,
                {
                    "lifecycle_state": WorkspaceLifecycleState.CLOSED.value,
                    "closed_at": stamp,
                    "updated_at": stamp,
                    "revision": int(record["revision"]) + 1,
                },
            )
        self.store.upsert_watch_state(workspace_id, {"watching": 0, "updated_at": stamp})
        self._emit(workspace_id, None, "workspace.closed", int(record["revision"]) + 1, {"reason": (reason or "")[:200]})
        return self.get_workspace(workspace_id, scope)

    def reopen_workspace(self, workspace_id: str, scope: ScopeView) -> WorkspaceIdentity:
        record = self._workspace_record(workspace_id, scope)
        tenant, owner, _service = self._scope_ids(scope)
        provider = WorkspaceStorageProvider(record.get("storage_provider") or "server_managed")
        if provider is WorkspaceStorageProvider.SERVER_MOUNTED_FOLDER or (
            provider is WorkspaceStorageProvider.SERVER_MANAGED and bool(record.get("root_path"))
        ):
            root_path = record.get("root_path") or ""
            if not root_path:
                raise WorkspaceFailure(WorkspaceErrorCode.PROVIDER_MISMATCH, workspace_id=workspace_id)
            try:
                self.allowed_root_policy.resolve(
                    tenant, owner, root_path, root_id=record.get("root_id"), must_exist=True
                )
            except RootPolicyError as exc:
                raise self._root_failure(exc) from exc
        stamp = self.clock()
        self.store.update_workspace(
            workspace_id,
            {
                "lifecycle_state": WorkspaceLifecycleState.OPEN.value,
                "closed_at": None,
                "opened_at": stamp,
                "updated_at": stamp,
                "revision": int(record["revision"]) + 1,
            },
        )
        self._emit(workspace_id, None, "workspace.reopened", int(record["revision"]) + 1)
        refreshed = self.store.get_workspace(workspace_id) or record
        if self._is_folder_backed(refreshed) and not self.schedule_scan(refreshed):
            self.sync_workspace_record(refreshed, full=False)
        return self.get_workspace(workspace_id, scope)

    def disconnect_workspace(
        self,
        workspace_id: str,
        scope: ScopeView,
        *,
        delete_source_files: bool = False,
        confirm: bool = False,
    ) -> Dict[str, Any]:
        """Release the workspace. The real folder is never touched unless explicitly allowed."""

        record = self._workspace_record(workspace_id, scope)
        provider = WorkspaceStorageProvider(record.get("storage_provider") or WorkspaceStorageProvider.SERVER_MANAGED.value)
        source_files_deleted = 0
        if delete_source_files:
            # WO-B01-S01 §4: External (server_mounted_folder) disconnect MUST NEVER alter or delete host files.
            if provider is WorkspaceStorageProvider.SERVER_MOUNTED_FOLDER:
                raise WorkspaceFailure(
                    WorkspaceErrorCode.SOURCE_DELETE_NOT_PERMITTED,
                    "external workspace disconnect never deletes host source files",
                    workspace_id=workspace_id,
                )
            if not self.settings.allow_source_delete or not confirm:
                raise WorkspaceFailure(
                    WorkspaceErrorCode.SOURCE_DELETE_NOT_PERMITTED,
                    "source file deletion is disabled; disconnect only",
                    workspace_id=workspace_id,
                )
            if self._is_folder_backed(record):
                source_files_deleted = self._delete_source_tree(record)
        stamp = self.clock()
        self.sync_service.cancel(workspace_id, "workspace_disconnected")  # FIX-11: no late scan commit
        with self.sync_service.workspace_lock(workspace_id):
            for file_row in self.store.list_files(workspace_id, recursive=True, include_deleted=False):
                self.store.cancel_jobs_for_file(file_row["file_id"], stamp, reason="workspace_disconnected")
            purged = self.store.purge_workspace_files(workspace_id)
            self.store.mark_workspace_deleted(workspace_id, stamp)
        self.store.update_workspace(
            workspace_id,
            {
                "lifecycle_state": WorkspaceLifecycleState.DELETED.value,
                "updated_at": stamp,
            },
        )
        self.store.upsert_watch_state(workspace_id, {"watching": 0, "updated_at": stamp})
        removed_blobs = self.storage.delete_workspace(record["tenant_id"], workspace_id)
        self._emit(
            workspace_id,
            None,
            "workspace.disconnected",
            int(record["revision"]),
            {"source_files_deleted": source_files_deleted},
        )
        return {
            "workspace_id": workspace_id,
            "status": "deleted",
            "lifecycle_state": WorkspaceLifecycleState.DELETED.value,
            "purged_files": purged,
            "removed_blobs": removed_blobs,
            "source_files_deleted": source_files_deleted,
        }

    def delete_preview(self, workspace_id: str, scope: ScopeView) -> Dict[str, Any]:
        """WO-PRERELEASE-01 WP-05: what deleting this workspace removes and keeps (read-only)."""

        record = self._workspace_record(workspace_id, scope)
        rows = self.store.list_files(workspace_id, recursive=True, include_deleted=False)
        files = [row for row in rows if row["kind"] == FileKind.FILE.value]
        provider = record.get("storage_provider") or WorkspaceStorageProvider.SERVER_MANAGED.value
        folder_backed = self._is_folder_backed(record)
        browser = self._is_local_browser(record)
        pending = sum(1 for row in files if (row.get("index_status") or "") in ("PENDING", "INDEXING"))
        if browser:
            originals = "브라우저에서 고른 폴더와 파일은 그대로 남습니다. 서버에는 목록과 읽어 둔 텍스트·색인만 있으며 함께 지워집니다."
            stored_files_deleted = False
        elif folder_backed:
            originals = "원본 폴더와 파일은 삭제하지 않습니다. 연결 정보, 파일 목록, 검색 색인만 지웁니다."
            stored_files_deleted = False
        else:
            originals = "서버에 저장된 이 워크스페이스의 파일이 모두 삭제됩니다. 필요하면 먼저 내려받으세요."
            stored_files_deleted = True
        return {
            "workspace_id": workspace_id,
            "name": record["name"],
            "storage_provider": provider,
            "zero_copy": bool(record.get("zero_copy")),
            "display_path": record.get("display_path") or "",
            "files": len(files),
            "bytes": sum(int(row.get("size_bytes") or 0) for row in files),
            "conversations": len(self.store.list_conversation_refs(workspace_id)),
            "pending_index_jobs": pending,
            "stored_files_deleted": stored_files_deleted,
            "deleted": ["연결 정보", "파일 목록·메타데이터", "검색 색인(키워드·벡터)"]
            + (["서버에 저장된 파일"] if stored_files_deleted else []),
            "kept": (["원본 폴더와 파일"] if not stored_files_deleted else [])
            + ["대화 세션(브라우저에 보관, 읽기 전용으로 남음)", "Canvas 문서"],
            "originals": originals,
        }

    def _delete_source_tree(self, record: Dict[str, Any]) -> int:
        """Delete only the files this workspace tracks, then empty folders (never a blind rmtree)."""

        root = self._root_path(record, for_write=True)
        removed = 0
        rows = sorted(
            self.store.list_files(record["workspace_id"], recursive=True, include_deleted=False),
            key=lambda row: str(row.get("rel_path") or "").count("/"),
            reverse=True,
        )
        for row in rows:
            rel = row.get("rel_path")
            if not rel:
                continue
            try:
                if row["kind"] == FileKind.FILE.value:
                    removed += folderfs.remove_relative(root, rel)
                else:
                    folderfs.try_remove_empty_directory(root, rel)
            except Exception:
                continue
        return removed

    # -- watcher-facing sync --------------------------------------------------------
    def sync_workspace(self, workspace_id: str, scope: ScopeView, full: bool = False) -> WorkspaceSyncResult:
        record = self._workspace_record(workspace_id, scope)
        self._require_open(record)
        return self.sync_workspace_record(record, full=full)

    def sync_workspace_record(self, record: Dict[str, Any], *, full: bool = False) -> WorkspaceSyncResult:
        workspace_id = record["workspace_id"]
        if not self._is_folder_backed(record):
            raise WorkspaceFailure(WorkspaceErrorCode.PROVIDER_MISMATCH, workspace_id=workspace_id)
        try:
            result = self.sync_service.sync(record, full=full)
        except (WorkspaceFailure, folderfs.FolderError) as exc:
            self.store.upsert_watch_state(
                workspace_id, {"last_scan_at": self.clock(), "last_error": str(exc)[:300], "updated_at": self.clock()}
            )
            if isinstance(exc, WorkspaceFailure):
                raise
            raise self._folder_failure(exc) from exc
        self._record_sync(workspace_id, result, error=("; ".join(item.get("code", "") for item in result.errors[:3]) or None))
        return result

    def watch_status(self, workspace_id: str, scope: ScopeView) -> WorkspaceWatchStatus:
        record = self._workspace_record(workspace_id, scope)
        state = self.store.get_watch_state(workspace_id) or {}
        provider = WorkspaceStorageProvider(record.get("storage_provider") or "server_managed")
        watching = (
            record.get("lifecycle_state") == WorkspaceLifecycleState.OPEN.value
            and not int(record.get("read_only") or 0)
            and provider is not WorkspaceStorageProvider.LOCAL_BROWSER
            and bool(self.settings.watch_enabled)
        )
        return WorkspaceWatchStatus(
            workspace_id=workspace_id,
            watching=watching,
            storage_provider=provider,
            interval_seconds=float(self.settings.watch_interval_seconds) if watching else 0.0,
            last_scan_at=state.get("last_scan_at"),
            last_change_at=state.get("last_change_at"),
            changes_total=int(state.get("changes_total") or 0),
            last_error=state.get("last_error"),
        )

    def workspace_root_info(self, workspace_id: str, scope: ScopeView) -> Dict[str, Any]:
        record = self._workspace_record(workspace_id, scope)
        root = self._root_info(record)
        index_info = IndexStorageInfo()
        db_path = Path(self.settings.resolved_db_path()).expanduser()
        if record.get("root_path"):
            root_path = Path(record["root_path"]).resolve()
            try:
                inside = str(db_path.resolve()).startswith(str(root_path) + os.sep) or db_path.resolve() == root_path
            except OSError:  # pragma: no cover
                inside = False
            index_info = IndexStorageInfo(separate_from_workspace_root=not inside, inside_workspace_root=inside)
        return {"workspace_id": workspace_id, "root": root.model_dump(mode="json"), "index_storage": index_info.model_dump(mode="json")}

    # ------------------------------------------------------------------ files
    def _file_record(self, workspace_id: str, file_id: str, scope: ScopeView, include_deleted: bool = False) -> Dict[str, Any]:
        self._workspace_record(workspace_id, scope)
        record = self.store.get_file(workspace_id, file_id, include_deleted=include_deleted)
        if record is None:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, file_id=file_id)
        return record

    def _folder_exists(self, workspace_id: str, folder_id: Optional[str]) -> None:
        if folder_id is None:
            return
        folder = self.store.get_file(workspace_id, folder_id)
        if folder is None or folder["kind"] != FileKind.FOLDER.value:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, folder_id=folder_id)

    def _rel_dir(self, workspace_id: str, parent_id: Optional[str]) -> str:
        parts: List[str] = []
        cursor = parent_id
        guard = 0
        while cursor and guard < 64:
            row = self.store.get_file(workspace_id, cursor, include_deleted=True)
            if row is None:
                break
            parts.append(row["name"])
            cursor = row.get("parent_id")
            guard += 1
        return "/".join(reversed(parts))

    def list_files(
        self,
        workspace_id: str,
        scope: ScopeView,
        parent_id: Optional[str] = None,
        recursive: bool = False,
        include_deleted: bool = False,
    ) -> List[FileIdentity]:
        record = self._workspace_record(workspace_id, scope)
        provider = WorkspaceStorageProvider(record.get("storage_provider") or "server_managed")
        rows = self.store.list_files(workspace_id, parent_id, recursive, include_deleted)
        from app.workspace.pins import permits_file

        # CLOSE-03 A1: display paths from the rows already fetched (one query), not one parent query per level per row.
        paths = self._paths_from_rows(workspace_id, rows)
        return [identity for row in rows
                if permits_file((identity := self.file_identity(row, provider, path=paths.get(row["file_id"]))).file_id)]

    list_workspace_files = list_files

    def list_subtree(self, workspace_id: str, scope: ScopeView, folder_id: str) -> List[FileIdentity]:
        """CLOSE-03 A1: the live descendants of one folder (folder included), with the same access check and pins
        as :meth:`list_files`, without enumerating the rest of the Workspace."""
        record = self._workspace_record(workspace_id, scope)
        provider = WorkspaceStorageProvider(record.get("storage_provider") or "server_managed")
        rows = self.store.list_subtree(workspace_id, folder_id)
        from app.workspace.pins import permits_file

        paths = self._paths_from_rows(workspace_id, rows)
        return [identity for row in rows
                if permits_file((identity := self.file_identity(row, provider, path=paths.get(row["file_id"]))).file_id)]

    def _paths_from_rows(self, workspace_id: str, rows: List[Dict[str, Any]]) -> Dict[str, str]:
        """Display path per row, resolved inside the fetched set; a parent outside it falls back to the store."""
        by_id = {row["file_id"]: row for row in rows}
        memo: Dict[str, str] = {}

        def resolve(row: Dict[str, Any], depth: int = 0) -> str:
            known = memo.get(row["file_id"])
            if known is not None:
                return known
            parent_id = row.get("parent_id")
            if not parent_id:
                value = "/" + row["name"]
            elif parent_id in by_id and depth < 64:
                value = resolve(by_id[parent_id], depth + 1).rstrip("/") + "/" + row["name"]
            else:
                value = self._display_path(workspace_id, row)
            memo[row["file_id"]] = value
            return value

        for row in rows:
            resolve(row)
        return memo

    def list_workspace_files(
        self,
        workspace_id: str,
        scope: ScopeView,
        parent_id: Optional[str] = None,
        recursive: bool = False,
    ) -> List[FileIdentity]:
        """Alias matching Canvas RuntimeWorkspaceProvider read contract (CP-01)."""
        return self.list_files(workspace_id, scope, parent_id=parent_id, recursive=recursive)

    def get_file_metadata(self, workspace_id: str, file_id: str, scope: ScopeView) -> FileIdentity:
        from app.workspace.pins import permits_file

        if not permits_file(file_id):
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, "File is outside the delegated scope.")
        record = self._file_record(workspace_id, file_id, scope)
        workspace = self.store.get_workspace(workspace_id) or {}
        return self.file_identity(
            record, WorkspaceStorageProvider(workspace.get("storage_provider") or "server_managed")
        )

    def create_folder(self, workspace_id: str, scope: ScopeView, name: str, parent_id: Optional[str] = None) -> FileIdentity:
        workspace = self._workspace_record(workspace_id, scope)
        self._require_writable(workspace)
        clean = validate_name(name, field="folder name")
        self._folder_exists(workspace_id, parent_id)
        if self.store.find_file_by_name(workspace_id, parent_id, clean) is not None:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_EXISTS, name=clean)
        if self.store.count_files(workspace_id, kind=FileKind.FOLDER.value) >= self.settings.max_folders_per_workspace:
            raise WorkspaceFailure(WorkspaceErrorCode.QUOTA_EXCEEDED, "folder limit reached")
        stamp = self.clock()
        record = {
            "file_id": _new_id("wf"),
            "workspace_id": workspace_id,
            "parent_id": parent_id,
            "kind": FileKind.FOLDER.value,
            "name": clean,
            "mime_type": None,
            "size_bytes": 0,
            "content_hash": None,
            "revision": 1,
            "index_status": None,
            "index_error": None,
            "index_updated_at": None,
            "created_at": stamp,
            "updated_at": stamp,
            "deleted_at": None,
        }
        try:
            self.store.insert_file(record)
        except sqlite3.IntegrityError as exc:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_EXISTS, name=clean) from exc
        self._emit(workspace_id, record["file_id"], "file.created", 1)
        return self.file_identity(record)

    def create_directory(
        self, workspace_id: str, scope: ScopeView, path: str
    ) -> FileIdentity:
        """Create every missing folder of a relative `path` and return the deepest folder.

        Amendment 02 addition: the agent `workspace_create_directory` tool needs nested folders.
        For folder-backed workspaces the real directories are created too; a read-only or closed
        workspace fails before anything is touched.
        """

        from app.workspace import folder as folderfs
        from app.workspace.contracts import validate_relative_path, InvalidRelativePath

        workspace = self._workspace_record(workspace_id, scope)
        self._require_writable(workspace)
        try:
            rel = validate_relative_path(path)
        except InvalidRelativePath as exc:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, str(exc)) from exc
        provider = WorkspaceStorageProvider(workspace.get("storage_provider") or "server_managed")
        with self.sync_service.workspace_lock(workspace_id):
            existing = self.store.get_file_by_rel_path(workspace_id, rel) if self._is_folder_backed(workspace) else None
            if existing is not None:
                if existing["kind"] != FileKind.FOLDER.value:
                    raise WorkspaceFailure(WorkspaceErrorCode.FILE_EXISTS, name=rel, file_id=existing["file_id"])
                return self.file_identity(existing, provider)
            if self._is_folder_backed(workspace):
                folderfs.ensure_directory(self._root_path(workspace), rel)
                folder_id = self._ensure_folder_rows(workspace_id, rel)
                row = self.store.get_file(workspace_id, folder_id or "")
                if row is None:
                    raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, rel)
                self._emit(workspace_id, row["file_id"], "folder.created", 1, {"path": rel})
                return self.file_identity(row, provider)
            parent_id: Optional[str] = None
            for part in rel.split("/"):
                found = self.store.find_file_by_name(workspace_id, parent_id, part)
                if found is not None:
                    if found["kind"] != FileKind.FOLDER.value:
                        raise WorkspaceFailure(WorkspaceErrorCode.FILE_EXISTS, name=part, file_id=found["file_id"])
                    parent_id = found["file_id"]
                    continue
                try:
                    parent_id = self.create_folder(workspace_id, scope, part, parent_id).file_id
                except WorkspaceFailure as exc:
                    # A concurrent request created the folder between the lookup and the insert.
                    winner = self.store.find_file_by_name(workspace_id, parent_id, part)
                    if exc.error.code is not WorkspaceErrorCode.FILE_EXISTS or winner is None or winner["kind"] != FileKind.FOLDER.value:
                        raise
                    parent_id = winner["file_id"]
            return self.get_file_metadata(workspace_id, parent_id, scope)

    def _extension_blocked(self, name: str) -> bool:
        lowered = name.lower()
        return any(lowered.endswith(ext) for ext in self.settings.blocked_extensions)

    def upload_file(
        self,
        workspace_id: str,
        scope: ScopeView,
        filename: str,
        chunks: Iterable[bytes],
        *,
        parent_id: Optional[str] = None,
        overwrite: bool = False,
        expected_revision: Optional[int] = None,
        mime_type: Optional[str] = None,
    ) -> FileIdentity:
        workspace = self._workspace_record(workspace_id, scope)
        self._require_writable(workspace)
        clean = validate_name(filename, field="file name")
        if self._extension_blocked(clean):
            raise WorkspaceFailure(WorkspaceErrorCode.UNSUPPORTED_MEDIA_TYPE, name=clean)
        self._folder_exists(workspace_id, parent_id)

        # WP-10 / QP-14: the revision lookup, the blob write and the metadata row are one
        # critical section per workspace.  Two concurrent overwrites used to read the same
        # ``existing.revision``, both compute ``revision + 1`` and the loser died on the
        # ``(file_id, revision)`` unique constraint with an unhandled ``IntegrityError``
        # (HTTP 500).  Serialising them makes the loser see the new revision and answer a
        # typed ``409 revision_conflict``.
        with self.sync_service.workspace_lock(workspace_id):
            return self._upload_file_locked(
                workspace_id,
                workspace,
                scope,
                clean,
                chunks,
                parent_id=parent_id,
                overwrite=overwrite,
                expected_revision=expected_revision,
                mime_type=mime_type,
            )

    def _upload_file_locked(
        self,
        workspace_id: str,
        workspace: Dict[str, Any],
        scope: ScopeView,
        clean: str,
        chunks: Iterable[bytes],
        *,
        parent_id: Optional[str],
        overwrite: bool,
        expected_revision: Optional[int],
        mime_type: Optional[str],
        expected_file_id: Optional[str] = None,
        expected_content_hash: Optional[str] = None,
    ) -> FileIdentity:
        existing = self.store.find_file_by_name(workspace_id, parent_id, clean)
        if expected_file_id is not None and (
            existing is None or existing['file_id'] != expected_file_id
            or existing.get('content_hash') != expected_content_hash
        ):
            raise WorkspaceFailure(WorkspaceErrorCode.CONTENT_CONFLICT, reason='canonical_identity_changed')
        if existing is not None and existing["kind"] == FileKind.FOLDER.value:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_EXISTS, name=clean)
        if existing is not None and not overwrite:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_EXISTS, name=clean, file_id=existing["file_id"])
        if existing is not None and expected_revision is not None and int(existing["revision"]) != int(expected_revision):
            raise WorkspaceFailure(
                WorkspaceErrorCode.REVISION_CONFLICT,
                expected_revision=expected_revision,
                current_revision=existing["revision"],
            )
        if existing is None:
            if self.store.count_files(workspace_id, kind=FileKind.FILE.value) >= self.settings.max_files_per_workspace:
                raise WorkspaceFailure(WorkspaceErrorCode.QUOTA_EXCEEDED, "file limit reached")

        if self._is_folder_backed(workspace):
            # Upload into a folder workspace writes the real file (zero-copy), never a blob.
            rel_dir = self._rel_dir(workspace_id, parent_id)
            rel = f"{rel_dir}/{clean}" if rel_dir else clean
            data = _collect(chunks, self.settings.max_file_bytes)
            row = self._write_external_bytes(workspace, rel, data, mime_type=mime_type)
            return self.file_identity(
                row, WorkspaceStorageProvider(workspace.get("storage_provider") or "server_managed")
            )

        tenant = workspace["tenant_id"]
        usage = self.storage.workspace_usage(tenant, workspace_id)
        reclaim = int(existing["size_bytes"]) if existing is not None else 0
        allowance = self.settings.max_workspace_bytes - (usage - reclaim)
        if allowance <= 0:
            raise WorkspaceFailure(
                WorkspaceErrorCode.QUOTA_EXCEEDED,
                usage_bytes=usage,
                limit_bytes=self.settings.max_workspace_bytes,
            )
        file_id = existing["file_id"] if existing is not None else _new_id("wf")
        revision = int(existing["revision"]) + 1 if existing is not None else 1
        limit = min(self.settings.max_file_bytes, allowance)
        try:
            size, content_hash = self.storage.write_stream(
                tenant, workspace_id, file_id, revision, chunks, max_bytes=limit, create_only=True,
            )
        except StorageError as exc:
            if exc.code == "file_too_large":
                if limit < self.settings.max_file_bytes:
                    raise WorkspaceFailure(
                        WorkspaceErrorCode.QUOTA_EXCEEDED,
                        usage_bytes=usage,
                        limit_bytes=self.settings.max_workspace_bytes,
                    ) from exc
                raise WorkspaceFailure(WorkspaceErrorCode.FILE_TOO_LARGE, limit_bytes=self.settings.max_file_bytes) from exc
            raise WorkspaceFailure(WorkspaceErrorCode(str(exc.code)) if exc.code in WorkspaceErrorCode._value2member_map_ else WorkspaceErrorCode.INVALID_REQUEST, str(exc)) from exc

        stamp = self.clock()
        resolved_mime = mime_type or mimetypes.guess_type(clean)[0] or "application/octet-stream"
        revision_record = {
            "file_id": file_id,
            "workspace_id": workspace_id,
            "revision": revision,
            "content_hash": content_hash,
            "size_bytes": size,
            "blob_key": f"r{revision}",
            "parser_version": None,
            "created_at": stamp,
        }
        if existing is None:
            try:
                self.store.insert_file(
                    {
                        "file_id": file_id,
                        "workspace_id": workspace_id,
                        "parent_id": parent_id,
                        "kind": FileKind.FILE.value,
                        "name": clean,
                        "mime_type": resolved_mime,
                        "size_bytes": size,
                        "content_hash": content_hash,
                        "revision": revision,
                        "index_status": IndexState.PENDING.value,
                        "index_error": None,
                        "index_updated_at": stamp,
                        "created_at": stamp,
                        "updated_at": stamp,
                        "deleted_at": None,
                    }
                )
            except sqlite3.IntegrityError as exc:
                # A concurrent writer claimed this name first (QP-16): typed conflict.
                self.storage.delete_file(tenant, workspace_id, file_id)
                raise WorkspaceFailure(
                    WorkspaceErrorCode.FILE_EXISTS, name=clean, reason="concurrent_write"
                ) from exc
            try:
                self.store.add_revision(revision_record)
            except sqlite3.IntegrityError as exc:
                # metadata must never outlive a failed revision row
                self.store.hard_delete_file(file_id)
                self.storage.delete_file(tenant, workspace_id, file_id)
                # A concurrent writer created the same (workspace, parent, name) first
                # (QP-16): the loser sees a typed conflict, never a bare 500.
                raise WorkspaceFailure(
                    WorkspaceErrorCode.FILE_EXISTS, name=clean, reason="concurrent_write"
                ) from exc
            except Exception:
                # metadata must never outlive a failed revision row
                self.store.hard_delete_file(file_id)
                raise
            self._emit(workspace_id, file_id, "file.created", revision)
        else:
            try:
                self.store.add_revision(revision_record, replaces=existing, file_fields={
                    "name": clean,
                    "mime_type": resolved_mime,
                    "size_bytes": size,
                    "content_hash": content_hash,
                    "revision": revision,
                    "index_status": IndexState.PENDING.value,
                    "index_error": None,
                    "index_updated_at": stamp,
                    "updated_at": stamp,
                })
            except sqlite3.IntegrityError as exc:
                self.storage.delete_blob(tenant, workspace_id, file_id, revision)
                raise WorkspaceFailure(WorkspaceErrorCode.REVISION_CONFLICT, expected_revision=expected_revision,
                                       reason='concurrent_write') from exc
            self.store.cancel_jobs_for_file(file_id, stamp, reason="file_changed")
            self.store.delete_chunks(file_id)
            self._emit(workspace_id, file_id, "file.updated", revision)
        self._prune_revisions(tenant, workspace_id, file_id)
        self._notify_file(workspace_id, file_id)
        return self.get_file_metadata(workspace_id, file_id, scope)

    def _add_revision_or_conflict(
        self,
        workspace_id: str,
        file_id: str,
        record: Dict[str, Any],
        *,
        expected_revision: Optional[int] = None,
    ) -> None:
        """Insert a revision row, answering a lost race as a typed conflict (QP-14).

        The workspace lock already serialises writers inside this process; this is the last
        line of defence for a multi-worker deployment, where the unique constraint
        ``(file_id, revision)`` is what actually detects the loser.  Data is never damaged by
        the race - the constraint protects it - but the client must learn it can retry.
        """
        try:
            self.store.add_revision(record)
        except sqlite3.IntegrityError as exc:
            current = self.store.get_file(workspace_id, file_id) or {}
            raise WorkspaceFailure(
                WorkspaceErrorCode.REVISION_CONFLICT,
                expected_revision=expected_revision,
                current_revision=current.get("revision"),
                reason="concurrent_write",
            ) from exc

    def _prune_revisions(
        self, tenant_id: str, workspace_id: str, file_id: str, *, origin: str = "blob"
    ) -> None:
        if origin == ContentOrigin.EXTERNAL.value:
            # External content is not retained per revision: the file is the single source.
            keep = 1
        else:
            keep = max(1, int(self.settings.revision_keep))
        revisions = self.store.list_revisions(file_id)
        for row in revisions[keep:]:
            if origin != ContentOrigin.EXTERNAL.value:
                self.storage.delete_blob(tenant_id, workspace_id, file_id, int(row["revision"]))
            self.store.delete_revision(file_id, int(row["revision"]))

    def commit_verified_bytes(self, workspace_id: str, file_id: str, scope: ScopeView, data: bytes,
                              *, expected_revision: int, expected_hash: str, expected_path: str) -> FileIdentity:
        workspace = self._workspace_record(workspace_id, scope)
        self._require_writable(workspace)
        if self._is_folder_backed(workspace) or workspace.get('storage_provider') == 'local_browser':
            raise WorkspaceFailure(WorkspaceErrorCode.CONTENT_CONFLICT, reason='atomic_verified_commit_unavailable')
        with self.sync_service.workspace_lock(workspace_id):
            record = self._file_record(workspace_id, file_id, scope)
            identity = self.get_file_metadata(workspace_id, file_id, scope)
            if (identity.relative_path or identity.path or '').lstrip('/') != expected_path:
                raise WorkspaceFailure(WorkspaceErrorCode.CONTENT_CONFLICT, reason='canonical_path_changed')
            return self._upload_file_locked(
                workspace_id, workspace, scope, record['name'], [data], parent_id=record['parent_id'],
                overwrite=True, expected_revision=expected_revision, mime_type=record['mime_type'],
                expected_file_id=file_id, expected_content_hash=expected_hash,
            )

    # Alias used by the provider interface.
    def create_file(
        self,
        workspace_id: str,
        scope: ScopeView,
        name: str,
        content: bytes,
        parent_id: Optional[str] = None,
        expected_revision: Optional[int] = None,
        overwrite: bool = False,
    ) -> FileIdentity:
        return self.upload_file(
            workspace_id,
            scope,
            name,
            [content],
            parent_id=parent_id,
            overwrite=overwrite,
            expected_revision=expected_revision,
        )

    def read_file(
        self,
        workspace_id: str,
        file_id: str,
        scope: ScopeView,
        revision: Optional[int] = None,
        *,
        max_bytes: int = 64 * 1024 * 1024,
    ) -> FileContent:
        record = self._file_record(workspace_id, file_id, scope)
        if record["kind"] != FileKind.FILE.value:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "folder has no content")
        workspace = self._workspace_record(workspace_id, scope)
        self._require_open(workspace)
        current_revision = int(record["revision"])
        # WO-B01-S02 U2.2: a run reads only the revision it fixed at reference resolution.
        from app.workspace.pins import check_bytes, check_read

        pin = check_read(file_id, revision, current_revision)
        target = current_revision if revision is None else int(revision)
        if target < 1:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, revision=target)
        row = self.store.get_revision(file_id, target)
        if row is None:
            self._raise_not_captured(workspace, record)
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, file_id=file_id, revision=target)
        # HF03 Live Delta D04 (F-LIVE-05): a folder file that grew over the per-file limit keeps its last
        # registered revision (the scan cannot hash it) while its size is current. Its bytes are no longer
        # that revision: refuse from metadata, before any read, as read_file_bytes does.
        limit = int(self.settings.max_file_bytes or 0)
        if (target == current_revision and limit and int(record.get("size_bytes") or 0) > limit
                and (record.get("origin") or ContentOrigin.BLOB.value) == ContentOrigin.EXTERNAL.value):
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_TOO_LARGE, file_id=file_id, limit_bytes=limit,
                                   size_bytes=int(record.get("size_bytes") or 0))
        data = self._read_content(workspace, record, target, max_bytes=max_bytes)
        check_bytes(file_id, pin, target, data)
        # U2.6 PRE-GATE FIX-03: UTF-8 / UTF-16 (BOM) / CP949, binary refused - the attachment contract
        from app.workspace.textutil import decode_text

        text: Optional[str] = decode_text(data)[0] if data else ""
        status = RevisionStatus.CURRENT if target == current_revision else RevisionStatus.SUPERSEDED
        return FileContent(
            metadata=self.file_identity(
                record, WorkspaceStorageProvider(workspace.get("storage_provider") or "server_managed")
            ),
            revision=target,
            revision_status=status,
            content_hash=row["content_hash"],
            bytes=data,
            text=text,
        )

    def read_file_bytes(
        self,
        workspace_id: str,
        file_id: str,
        scope: ScopeView,
        revision: Optional[int] = None,
        *,
        max_bytes: int,
        _validated_record: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bytes, int, str]:
        """CLOSE-03 ADDENDUM 02 R01: the bytes of one revision for a tool upstream, with the same access,
        lifecycle, pin and size checks as ``read_file`` and no text decoding. The actual bytes must hash to the
        revision's recorded content hash (an external edit not yet synced is a conflict, never sent).
        ``_validated_record`` (REV.01 A1, internal): the row the same caller just obtained through
        ``_file_record`` for this scope in this call; it is used instead of a second identical lookup."""

        record = _validated_record
        if (record is None or record.get("file_id") != file_id
                or record.get("workspace_id", workspace_id) != workspace_id):
            record = self._file_record(workspace_id, file_id, scope)
        if record["kind"] != FileKind.FILE.value:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "folder has no content")
        workspace = self._workspace_record(workspace_id, scope)
        self._require_open(workspace)
        current_revision = int(record["revision"])
        from app.workspace.pins import check_bytes, check_read

        pin = check_read(file_id, revision, current_revision)
        target = current_revision if revision is None else int(revision)
        if target < 1:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, revision=target)
        row = self.store.get_revision(file_id, target)
        if row is None:
            self._raise_not_captured(workspace, record)
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, file_id=file_id, revision=target)
        if max_bytes and int(row.get("size_bytes") or record.get("size_bytes") or 0) > max_bytes:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_TOO_LARGE, limit_bytes=max_bytes)  # metadata, before any read
        data = self._read_content(workspace, record, target, max_bytes=max_bytes)  # cumulative cap while reading
        check_bytes(file_id, pin, target, data)
        expected = row.get("content_hash")
        actual = "sha256:" + hashlib.sha256(data).hexdigest()
        if not expected or actual != expected:
            raise WorkspaceFailure(WorkspaceErrorCode.CONTENT_CONFLICT, file_id=file_id, revision=target,
                                   reason="content_changed_since_sync" if expected else "content_hash_unknown")
        return data, target, expected

    def _raise_not_captured(self, workspace: Dict[str, Any], record: Dict[str, Any]) -> None:
        """HF03 Live Delta D02: a local browser file the browser listed without sending its content
        (binary, or over the browser size budget) has no revision. It exists; the server cannot read it:
        the local_browser client_read contract, final and scope-limited, never "not found"."""

        if self._is_local_browser(workspace) and record.get("index_error") == "content_not_captured":
            raise WorkspaceFailure(
                WorkspaceErrorCode.PROVIDER_MISMATCH,
                "This file exists in the browser-connected folder, but the browser did not send its content "
                "(binary or over the browser size limit); it cannot be read on the server. "
                "Do not say it does not exist.",
                file_id=record["file_id"], client_read_required=True, reason="content_not_captured",
                registered=True, scope_limited=True, effect="not_applied", retryable=False,
            )

    def _read_content(
        self, workspace: Dict[str, Any], record: Dict[str, Any], revision: int, *, max_bytes: int = 0
    ) -> bytes:
        """Bytes of one revision: blob copy, real file in the root, or browser capture."""

        if (record.get("origin") or ContentOrigin.BLOB.value) == ContentOrigin.EXTERNAL.value:
            if self._is_local_browser(workspace):
                captured = self.store.get_capture(record["file_id"], revision) or self.store.get_capture_latest(
                    record["file_id"]
                )
                if captured is None:
                    raise WorkspaceFailure(
                        WorkspaceErrorCode.PROVIDER_MISMATCH,
                        "local_browser workspace requires client_read; server-side read is unsupported",
                        file_id=record["file_id"],
                        revision=revision,
                        client_read_required=True,
                    )
                return captured.encode("utf-8")
            root = self._root_path(workspace)
            rel = record.get("rel_path")
            if not rel:
                raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, file_id=record["file_id"])
            try:
                data, _digest = folderfs.read_relative(root, rel, max_bytes=max_bytes)
            except folderfs.FolderError as exc:
                raise self._folder_failure(exc) from exc
            return data
        tenant = workspace["tenant_id"]
        try:
            if not max_bytes:
                return self.storage.read_bytes(tenant, workspace["workspace_id"], record["file_id"], revision)
            # REV.01 R01: bounded streaming read; stop at the first chunk past the cap (never load, then check)
            chunks: List[bytes] = []
            total = 0
            for block in self.storage.iter_content(tenant, workspace["workspace_id"], record["file_id"], revision):
                total += len(block)
                if total > max_bytes:
                    raise WorkspaceFailure(WorkspaceErrorCode.FILE_TOO_LARGE, limit_bytes=max_bytes)
                chunks.append(block)
            return b"".join(chunks)
        except StorageError as exc:
            raise WorkspaceFailure(
                WorkspaceErrorCode.FILE_NOT_FOUND, file_id=record["file_id"], revision=revision
            ) from exc

    def read_revision_bytes(
        self, workspace: Dict[str, Any], record: Dict[str, Any], revision: int
    ) -> Tuple[bytes, str]:
        """Content and its actual hash for the indexer; the hash guards against a stale read."""

        origin = record.get("origin") or ContentOrigin.BLOB.value
        if origin == ContentOrigin.EXTERNAL.value and not self._is_local_browser(workspace):
            rel = record.get("rel_path")
            if not rel:
                raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, file_id=record["file_id"])
            try:
                return folderfs.read_relative(self._root_path(workspace), rel, max_bytes=self.settings.max_file_bytes)
            except folderfs.FolderError as exc:
                raise self._folder_failure(exc) from exc
        data = self._read_content(workspace, record, revision)
        digest = hashlib.sha256(data).hexdigest()
        return data, "sha256:" + digest

    def iter_file(self, workspace_id: str, file_id: str, scope: ScopeView, revision: Optional[int] = None):
        record = self._file_record(workspace_id, file_id, scope)
        if record["kind"] != FileKind.FILE.value:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "folder has no content")
        workspace = self._workspace_record(workspace_id, scope)
        self._require_open(workspace)
        target = int(record["revision"]) if revision is None else int(revision)
        if self.store.get_revision(file_id, target) is None:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, file_id=file_id, revision=target)
        if (record.get("origin") or ContentOrigin.BLOB.value) == ContentOrigin.EXTERNAL.value:
            if self._is_local_browser(workspace):
                return iter([self._read_content(workspace, record, target)])
            rel = record.get("rel_path") or ""
            try:
                return folderfs.iter_relative(self._root_path(workspace), rel)
            except folderfs.FolderError as exc:
                raise self._folder_failure(exc) from exc
        tenant = workspace["tenant_id"]
        return self.storage.iter_content(tenant, workspace_id, file_id, target)

    def rename_file(self, workspace_id: str, file_id: str, scope: ScopeView, new_name: str, expected_revision: Optional[int] = None) -> FileIdentity:
        with self.sync_service.workspace_lock(workspace_id):
            return self._rename_file_locked(workspace_id, file_id, scope, new_name, expected_revision)

    def _rename_file_locked(self, workspace_id, file_id, scope, new_name, expected_revision) -> FileIdentity:
        workspace = self._workspace_record(workspace_id, scope)
        self._require_writable(workspace)
        record = self._file_record(workspace_id, file_id, scope)
        if expected_revision is not None and int(record["revision"]) != int(expected_revision):
            raise WorkspaceFailure(
                WorkspaceErrorCode.REVISION_CONFLICT,
                expected_revision=expected_revision,
                current_revision=record["revision"],
            )
        clean = validate_name(new_name, field="name")
        if self._extension_blocked(clean):
            raise WorkspaceFailure(WorkspaceErrorCode.UNSUPPORTED_MEDIA_TYPE, name=clean)
        clash = self.store.find_file_by_name(workspace_id, record["parent_id"], clean)
        if clash is not None and clash["file_id"] != file_id:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_EXISTS, name=clean)
        fields: Dict[str, Any] = {"name": clean, "updated_at": self.clock()}
        if record["kind"] == FileKind.FILE.value:
            fields["mime_type"] = mimetypes.guess_type(clean)[0] or record.get("mime_type")
        self.store.update_file(workspace_id, file_id, fields)
        if self._is_folder_backed(workspace):
            self._rename_on_disk(workspace, record, clean)
        self._emit(workspace_id, file_id, "file.renamed", int(record["revision"]), {"name": clean})
        return self.get_file_metadata(workspace_id, file_id, scope)

    def move_file(self, workspace_id: str, file_id: str, scope: ScopeView, parent_id: Optional[str], expected_revision: Optional[int] = None) -> FileIdentity:
        with self.sync_service.workspace_lock(workspace_id):
            return self._move_file_locked(workspace_id, file_id, scope, parent_id, expected_revision)

    def _move_file_locked(self, workspace_id, file_id, scope, parent_id, expected_revision) -> FileIdentity:
        workspace = self._workspace_record(workspace_id, scope)
        self._require_writable(workspace)
        record = self._file_record(workspace_id, file_id, scope)
        if expected_revision is not None and int(record["revision"]) != int(expected_revision):
            raise WorkspaceFailure(
                WorkspaceErrorCode.REVISION_CONFLICT,
                expected_revision=expected_revision,
                current_revision=record["revision"],
            )
        self._folder_exists(workspace_id, parent_id)
        if parent_id == file_id:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, "cannot move into itself")
        if record["kind"] == FileKind.FOLDER.value and parent_id is not None:
            if parent_id in set(self.store.list_file_ids_under(workspace_id, file_id)):
                raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, "cannot move folder into its descendant")
        clash = self.store.find_file_by_name(workspace_id, parent_id, record["name"])
        if clash is not None and clash["file_id"] != file_id:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_EXISTS, name=record["name"])
        self.store.update_file(
            workspace_id, file_id, {"parent_id": parent_id, "updated_at": self.clock()}
        )
        if self._is_folder_backed(workspace):
            rel_dir = self._rel_dir(workspace_id, parent_id)
            rel = f"{rel_dir}/{record['name']}" if rel_dir else record["name"]
            self.store.update_file(workspace_id, file_id, {"rel_path": rel, "synced_at": self.clock()})
            self._move_on_disk(workspace, record, rel)
        self._emit(workspace_id, file_id, "file.moved", int(record["revision"]), {"parent_id": parent_id})
        return self.get_file_metadata(workspace_id, file_id, scope)

    def _rename_on_disk(self, workspace: Dict[str, Any], record: Dict[str, Any], new_name: str) -> None:
        """Keep the real file aligned with a metadata rename (external content only)."""

        old_rel = record.get("rel_path") if record else None
        if not old_rel:
            return
        rel_dir = old_rel.rsplit("/", 1)[0] if "/" in old_rel else ""
        new_rel = f"{rel_dir}/{new_name}" if rel_dir else new_name
        self._move_on_disk(workspace, record, new_rel)

    def _move_on_disk(self, workspace: Dict[str, Any], record: Dict[str, Any], new_rel: str) -> None:
        old_rel = record.get("rel_path")
        if not old_rel or old_rel == new_rel:
            return
        root = self._root_path(workspace)
        try:
            source, _clean = folderfs._secure_join(root, old_rel)
            target, clean = folderfs._secure_join(root, new_rel)
            if not source.exists():
                return
            if clean.count("/"):
                folderfs.ensure_directory(root, clean.rsplit("/", 1)[0])
            source.replace(target)
        except Exception:
            # The watcher reconciles the difference on its next pass.
            return
        self.store.update_file(
            workspace["workspace_id"], record["file_id"], {"rel_path": new_rel, "synced_at": self.clock()}
        )

    def update_file(
        self,
        workspace_id: str,
        file_id: str,
        scope: ScopeView,
        *,
        name: Optional[str] = None,
        parent_id: Optional[str] = None,
        expected_revision: Optional[int] = None,
        move_parent: bool = False,
    ) -> FileIdentity:
        with self.sync_service.workspace_lock(workspace_id):
            record = self._file_record(workspace_id, file_id, scope)
            next_expected = expected_revision
            if name is not None and name.strip() != record["name"]:
                updated = self.rename_file(workspace_id, file_id, scope, name, next_expected)
                if next_expected is not None:
                    next_expected = updated.revision
            else:
                updated = self.file_identity(record)
            if move_parent and (parent_id != record["parent_id"]):
                updated = self.move_file(workspace_id, file_id, scope, parent_id, next_expected)
            return updated

    def delete_file(self, workspace_id: str, file_id: str, scope: ScopeView) -> Dict[str, Any]:
        workspace = self._workspace_record(workspace_id, scope)
        self._require_writable(workspace)
        with self.sync_service.workspace_lock(workspace_id):
            return self._delete_file_locked(workspace, workspace_id, file_id, scope)

    def _delete_file_locked(
        self, workspace: Dict[str, Any], workspace_id: str, file_id: str, scope: ScopeView
    ) -> Dict[str, Any]:
        record = self._file_record(workspace_id, file_id, scope)
        tenant = workspace["tenant_id"]
        targets = [record]
        if record["kind"] == FileKind.FOLDER.value:
            for descendant_id in self.store.list_file_ids_under(workspace_id, file_id):
                row = self.store.get_file(workspace_id, descendant_id)
                if row is not None:
                    targets.append(row)
        stamp = self.clock()
        removed_blobs = 0
        removed_source = 0
        for target in targets:
            self.store.cancel_jobs_for_file(target["file_id"], stamp, reason="file_deleted")
            self.store.delete_chunks(target["file_id"])
            self.store.delete_revisions(target["file_id"])
            if (target.get("origin") or "blob") == ContentOrigin.EXTERNAL.value:
                # A file the user deletes in the explorer is a real file in the root; a folder is
                # only removed when it is empty (untracked content is never destroyed).
                rel = target.get("rel_path")
                if rel:
                    try:
                        if target["kind"] == FileKind.FILE.value:
                            removed_source += folderfs.remove_relative(self._root_path(workspace), rel)
                        else:
                            folderfs.try_remove_empty_directory(self._root_path(workspace), rel)
                    except Exception:
                        pass
            else:
                removed_blobs += self.storage.delete_file(tenant, workspace_id, target["file_id"])
            self.store.soft_delete_file(workspace_id, target["file_id"], stamp)
            self._emit(workspace_id, target["file_id"], "file.deleted", int(target["revision"]))
        return {
            "file_id": file_id,
            "deleted": True,
            "removed_files": len(targets),
            "removed_blobs": removed_blobs,
            "removed_source_files": removed_source,
        }

    # ------------------------------------------------------------------ write contract
    def restore_file_revision(self, workspace_id: str, file_id: str, scope: ScopeView,
                              revision: int, expected_revision: int) -> WorkspaceWriteResult:
        """Restore retained managed bytes as a new revision, conditional on the current revision."""
        import base64

        with self.sync_service.workspace_lock(workspace_id):
            workspace = self._workspace_record(workspace_id, scope)
            self._require_writable(workspace)
            self._require_open(workspace, for_write=True)
            record = self._file_record(workspace_id, file_id, scope)
            identity = self.get_file_metadata(workspace_id, file_id, scope)
            if (identity.storage_provider is not WorkspaceStorageProvider.SERVER_MANAGED
                    or identity.content_origin is not ContentOrigin.BLOB or self._is_folder_backed(workspace)
                    or identity.kind is not FileKind.FILE):
                raise WorkspaceFailure(WorkspaceErrorCode.PROVIDER_MISMATCH, "retained_managed_revision_required")
            if identity.revision != expected_revision or revision >= expected_revision:
                raise WorkspaceFailure(WorkspaceErrorCode.REVISION_CONFLICT, file_id=file_id,
                                       expected_revision=expected_revision, current_revision=identity.revision)
            from app.workspace.tools import relative_path_of

            path = relative_path_of(identity)
            if path.split("/", 1)[0].casefold() == ".agcore":
                raise WorkspaceFailure(WorkspaceErrorCode.FORBIDDEN, "use the authoring revision contract")
            data, _ = self.read_revision_bytes(workspace, record, revision)
            return self._write_file_locked(workspace_id, scope, WorkspaceWriteRequest(
                path=path, content_base64=base64.b64encode(data).decode("ascii"), mime_type=identity.mime_type,
                expected_revision=expected_revision, expected_content_hash=identity.content_hash, create_parents=False,
            ))

    def write_file(
        self, workspace_id: str, scope: ScopeView, request: WorkspaceWriteRequest
    ) -> WorkspaceWriteResult:
        """Canvas / Coding Agent common write: one call, every provider (§A1.5)."""
        with self.sync_service.workspace_lock(workspace_id):
            return self._write_file_locked(workspace_id, scope, request)

    def _write_file_locked(self, workspace_id: str, scope: ScopeView, request: WorkspaceWriteRequest) -> WorkspaceWriteResult:
        workspace = self._workspace_record(workspace_id, scope)
        self._require_writable(workspace)
        try:
            rel = validate_relative_path(request.path)
        except InvalidRelativePath as exc:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, str(exc)) from exc
        provider = WorkspaceStorageProvider(workspace.get("storage_provider") or "server_managed")

        if provider is WorkspaceStorageProvider.LOCAL_BROWSER:
            return WorkspaceWriteResult(
                workspace_id=workspace_id,
                path=rel,
                storage_provider=provider,
                content_origin=ContentOrigin.EXTERNAL,
                client_write=ClientWriteDirective(
                    client_handle_id=workspace.get("client_handle_id"),
                    relative_path=rel,
                ),
            )

        data = _write_payload(request)
        if self._extension_blocked(rel.rsplit("/", 1)[-1]):
            raise WorkspaceFailure(WorkspaceErrorCode.UNSUPPORTED_MEDIA_TYPE, name=rel)
        if self._is_folder_backed(workspace):
            existing = self.store.get_file_by_rel_path(workspace_id, rel)
        else:
            existing = self._lookup_managed_by_rel_path(workspace_id, rel)

        # WO-B01-S01 §5 / Final Amendment §2: Pre-write Expected Revision check BEFORE any disk/blob write
        if request.expected_revision is not None:
            current_rev = int(existing["revision"]) if existing is not None else 0
            if existing is None or current_rev != int(request.expected_revision):
                raise WorkspaceFailure(
                    WorkspaceErrorCode.REVISION_CONFLICT,
                    file_id=existing["file_id"] if existing is not None else None,
                    expected_revision=int(request.expected_revision),
                    current_revision=current_rev,
                )

        # WO-B01-S01 Final Amendment §2: Folder-backed Pre-write External File Validation
        # Verify Allowed Root, Identity/Path, live disk stat + SHA-256 content_hash against DB before overwrite.
        # If externally modified: refuse overwrite, reconcile DB metadata, and return CONTENT_CONFLICT (409).
        if self._is_folder_backed(workspace) and existing is not None and request.overwrite:
            root = self._root_path(workspace)
            try:
                live_bytes, live_digest = folderfs.read_relative(root, rel)
                live_stat = (root / rel).stat()
            except folderfs.FolderError as exc:
                if exc.code == "file_not_found":
                    live_bytes, live_digest, live_stat = None, None, None
                else:
                    raise self._folder_failure(exc) from exc
            db_hash = existing.get("content_hash")
            if live_digest is not None and db_hash is not None and live_digest != db_hash:
                stamp = self.clock()
                reconciled_rev = int(existing["revision"]) + 1
                self.store.update_file(
                    workspace_id,
                    existing["file_id"],
                    {
                        "content_hash": live_digest,
                        "size_bytes": len(live_bytes or b""),
                        "revision": reconciled_rev,
                        "ext_mtime": float(live_stat.st_mtime) if live_stat is not None else existing.get("ext_mtime"),
                        "synced_at": stamp,
                        "updated_at": stamp,
                    },
                )
                self.store.add_revision(
                    {
                        "file_id": existing["file_id"],
                        "workspace_id": workspace_id,
                        "revision": reconciled_rev,
                        "content_hash": live_digest,
                        "size_bytes": len(live_bytes or b""),
                        "blob_key": "external",
                        "parser_version": None,
                        "created_at": stamp,
                    }
                )
                raise WorkspaceFailure(
                    WorkspaceErrorCode.CONTENT_CONFLICT,
                    "external file modification detected before write; metadata reconciled",
                    file_id=existing["file_id"],
                    expected_content_hash=db_hash,
                    current_content_hash=live_digest,
                    current_revision=reconciled_rev,
                    external_modification=True,
                )

        if request.expected_content_hash is not None:
            current_hash: Optional[str] = existing.get("content_hash") if existing else None
            # CP-02 #5: For folder-backed workspaces, hash the LIVE file on disk so external edits
            # made outside AGCore are never silently overwritten using a stale SQLite cache.
            if self._is_folder_backed(workspace):
                root = self._root_path(workspace)
                try:
                    _live_bytes, live_digest = folderfs.read_relative(root, rel)
                    current_hash = live_digest
                except folderfs.FolderError as exc:
                    if exc.code == "file_not_found":
                        current_hash = None
                    else:
                        raise self._folder_failure(exc) from exc
            if current_hash != request.expected_content_hash:
                raise WorkspaceFailure(
                    WorkspaceErrorCode.CONTENT_CONFLICT,
                    expected_content_hash=request.expected_content_hash,
                    current_content_hash=current_hash,
                )
        if existing is not None and not request.overwrite:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_EXISTS, name=rel, file_id=existing["file_id"])

        if self._is_folder_backed(workspace):
            row = self._write_external_bytes(
                workspace,
                rel,
                data,
                mime_type=request.mime_type,
                create_parents=request.create_parents,
                overwrite=request.overwrite,
            )
            identity = self.file_identity(row, provider)
        else:
            rel_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
            parent_id = self._ensure_folder_rows(workspace_id, rel_dir) if rel_dir else None
            identity = self.create_file(
                workspace_id,
                scope,
                rel.rsplit("/", 1)[-1],
                data,
                parent_id=parent_id,
                expected_revision=request.expected_revision,
                overwrite=request.overwrite,
            )
        origin = ContentOrigin.EXTERNAL if self._is_folder_backed(workspace) else ContentOrigin.BLOB
        return WorkspaceWriteResult(
            workspace_id=workspace_id,
            path=rel,
            file=identity,
            revision=identity.revision,
            content_hash=identity.content_hash,
            written_bytes=identity.size_bytes,
            storage_provider=provider,
            content_origin=origin,
        )

    def _lookup_managed_by_rel_path(self, workspace_id: str, rel: str) -> Optional[Dict[str, Any]]:
        """Resolve an active file row by POSIX relative path in a server_managed workspace."""
        parts = [p for p in rel.split("/") if p]
        if not parts:
            return None
        parent_id: Optional[str] = None
        for seg in parts[:-1]:
            folder_row = self.store.find_file_by_name(workspace_id, parent_id, seg)
            if folder_row is None or folder_row.get("kind") != FileKind.FOLDER.value:
                return None
            parent_id = folder_row["file_id"]
        leaf = self.store.find_file_by_name(workspace_id, parent_id, parts[-1])
        if leaf is None or leaf.get("kind") != FileKind.FILE.value:
            return None
        return leaf

    def _write_external_bytes(
        self,
        workspace: Dict[str, Any],
        rel: str,
        data: bytes,
        *,
        mime_type: Optional[str] = None,
        create_parents: bool = True,
        overwrite: bool = True,
    ) -> Dict[str, Any]:
        # The watcher thread may be scanning the same root; the per-workspace lock keeps the
        # disk write and its metadata row a single step.
        with self.sync_service.workspace_lock(workspace["workspace_id"]):
            return self._write_external_bytes_locked(
                workspace,
                rel,
                data,
                mime_type=mime_type,
                create_parents=create_parents,
                overwrite=overwrite,
            )

    def _write_external_bytes_locked(
        self,
        workspace: Dict[str, Any],
        rel: str,
        data: bytes,
        *,
        mime_type: Optional[str] = None,
        create_parents: bool = True,
        overwrite: bool = True,
    ) -> Dict[str, Any]:
        workspace_id = workspace["workspace_id"]
        root = self._root_path(workspace)
        existing = self.store.get_file_by_rel_path(workspace_id, rel)
        if existing is not None and existing["kind"] != FileKind.FILE.value:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, "target is a folder")
        if existing is None and (
            self.store.count_files(workspace_id, kind=FileKind.FILE.value) >= self.settings.max_files_per_workspace
        ):
            raise WorkspaceFailure(WorkspaceErrorCode.QUOTA_EXCEEDED, "file limit reached")
        try:
            size, digest = folderfs.write_relative(
                root,
                rel,
                data,
                create_parents=create_parents,
                overwrite=overwrite,
                max_bytes=self.settings.max_file_bytes,
            )
        except folderfs.FolderError as exc:
            raise self._folder_failure(exc) from exc
        stamp = self.clock()
        parent_id = self._ensure_folder_rows(workspace_id, rel.rsplit("/", 1)[0] if "/" in rel else "")
        name = rel.rsplit("/", 1)[-1]
        resolved_mime = mime_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
        if existing is None:
            file_id = _new_id("wf")
            self.store.insert_file(
                {
                    "file_id": file_id,
                    "workspace_id": workspace_id,
                    "parent_id": parent_id,
                    "kind": FileKind.FILE.value,
                    "name": name,
                    "mime_type": resolved_mime,
                    "size_bytes": size,
                    "content_hash": digest,
                    "revision": 1,
                    "index_status": IndexState.PENDING.value,
                    "index_error": None,
                    "index_updated_at": stamp,
                    "created_at": stamp,
                    "updated_at": stamp,
                    "deleted_at": None,
                    "origin": ContentOrigin.EXTERNAL.value,
                    "rel_path": rel,
                    "ext_mtime": None,
                    "synced_at": stamp,
                }
            )
            self.store.add_revision(
                {
                    "file_id": file_id,
                    "workspace_id": workspace_id,
                    "revision": 1,
                    "content_hash": digest,
                    "size_bytes": size,
                    "blob_key": "external",
                    "parser_version": None,
                    "created_at": stamp,
                }
            )
            self._emit(workspace_id, file_id, "file.created", 1, {"path": rel, "writer": "workspace_write_contract"})
        else:
            file_id = existing["file_id"]
            revision = int(existing["revision"]) + 1
            self.store.add_revision(
                {
                    "file_id": file_id,
                    "workspace_id": workspace_id,
                    "revision": revision,
                    "content_hash": digest,
                    "size_bytes": size,
                    "blob_key": "external",
                    "parser_version": None,
                    "created_at": stamp,
                }
            )
            self.store.cancel_jobs_for_file(file_id, stamp, reason="file_changed")
            self.store.delete_chunks(file_id)
            self.store.update_file(
                workspace_id,
                file_id,
                {
                    "parent_id": parent_id,
                    "name": name,
                    "rel_path": rel,
                    "mime_type": resolved_mime,
                    "size_bytes": size,
                    "content_hash": digest,
                    "revision": revision,
                    "index_status": IndexState.PENDING.value,
                    "index_error": None,
                    "index_updated_at": stamp,
                    "ext_mtime": None,
                    "synced_at": stamp,
                    "updated_at": stamp,
                },
            )
            self._prune_revisions(workspace["tenant_id"], workspace_id, file_id, origin="external")
            self._emit(workspace_id, file_id, "file.updated", revision, {"path": rel, "writer": "workspace_write_contract"})
        self._notify_file(workspace_id, file_id)
        return self.store.get_file(workspace_id, file_id) or existing or {}

    # ------------------------------------------------------------------ references
    def register_artifact_reference(
        self, workspace_id: str, scope: ScopeView, ref: ArtifactReferenceInput
    ) -> ArtifactReference:
        self._workspace_record(workspace_id, scope)
        if ref.file_id is not None:
            self._file_record(workspace_id, ref.file_id, scope)
        if not ref.artifact_id or len(ref.artifact_id) > 128:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "artifact_id required")
        existing = [
            row
            for row in self.store.list_artifact_refs(workspace_id, ref.kind)
            if row["artifact_id"] == ref.artifact_id
        ]
        if existing:
            row = existing[0]
            return ArtifactReference(
                artifact_ref_id=row["artifact_ref_id"],
                workspace_id=workspace_id,
                artifact_id=row["artifact_id"],
                kind=row["kind"],
                file_id=row["file_id"],
                metadata=json.loads(row["metadata"] or "{}"),
                created_at=row["created_at"],
            )
        stamp = self.clock()
        record = {
            "artifact_ref_id": _new_id("wref"),
            "workspace_id": workspace_id,
            "artifact_id": ref.artifact_id,
            "kind": ref.kind or "artifact",
            "file_id": ref.file_id,
            "metadata": json.dumps(ref.metadata or {}, ensure_ascii=False),
            "created_at": stamp,
        }
        self.store.add_artifact_ref(record)
        return ArtifactReference(
            artifact_ref_id=record["artifact_ref_id"],
            workspace_id=workspace_id,
            artifact_id=record["artifact_id"],
            kind=record["kind"],
            file_id=record["file_id"],
            metadata=ref.metadata or {},
            created_at=stamp,
        )

    def list_artifact_references(
        self, workspace_id: str, scope: ScopeView, kind: Optional[str] = None
    ) -> List[ArtifactReference]:
        self._workspace_record(workspace_id, scope)
        return [
            ArtifactReference(
                artifact_ref_id=row["artifact_ref_id"],
                workspace_id=workspace_id,
                artifact_id=row["artifact_id"],
                kind=row["kind"],
                file_id=row["file_id"],
                metadata=json.loads(row["metadata"] or "{}"),
                created_at=row["created_at"],
            )
            for row in self.store.list_artifact_refs(workspace_id, kind)
        ]

    def delete_artifact_reference(self, workspace_id: str, scope: ScopeView, artifact_ref_id: str) -> bool:
        self._workspace_record(workspace_id, scope)
        if self.store.get_artifact_ref(workspace_id, artifact_ref_id) is None:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, artifact_ref_id=artifact_ref_id)
        return self.store.delete_artifact_ref(workspace_id, artifact_ref_id)

    def add_conversation_reference(self, workspace_id: str, scope: ScopeView, conversation_id: str) -> Dict[str, Any]:
        self._workspace_record(workspace_id, scope)
        clean = (conversation_id or "").strip()
        if not clean or len(clean) > 128 or _CONTROL_CHARS.search(clean):
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "invalid conversation_id")
        self.store.add_conversation_ref(workspace_id, clean, self.clock())
        return {"workspace_id": workspace_id, "conversation_id": clean}

    def list_conversation_references(self, workspace_id: str, scope: ScopeView) -> List[Dict[str, Any]]:
        self._workspace_record(workspace_id, scope)
        return [
            {"workspace_id": row["workspace_id"], "conversation_id": row["conversation_id"], "created_at": row["created_at"]}
            for row in self.store.list_conversation_refs(workspace_id)
        ]

    def list_events(self, workspace_id: str, scope: ScopeView, since: int = 0, limit: int = 100) -> Dict[str, Any]:
        self._workspace_record(workspace_id, scope)
        rows = self.store.list_events(workspace_id, since, limit)
        items = [
            {
                "event_id": row["event_id"],
                "type": row["type"],
                "workspace_id": row["workspace_id"],
                "file_id": row["file_id"],
                "revision": row["revision"],
                "at": row["at"],
            }
            for row in rows
        ]
        next_since = rows[-1]["event_id"] if rows else since
        return {"items": items, "next_since": next_since}

    # ------------------------------------------------------------------ recovery
    def recover(self) -> Dict[str, int]:
        """Restart recovery: requeue interrupted jobs, sweep temp files, drop orphan blobs.

        Folder-backed workspaces are re-validated before workers can read them. A missing
        or out-of-scope root closes its workspace without removing files or index metadata.
        """

        requeued = self.store.stale_indexing_jobs(self.clock())
        temp_removed = self.storage.sweep_temp(older_than_seconds=0)
        closed = 0
        for workspace in self.store.list_all_workspaces():
            if workspace.get("status") == "deleted" or workspace.get("lifecycle_state") != "open":
                continue
            if not self._is_folder_backed(workspace):
                continue
            try:
                root_dir = self._root_path(workspace)
                temp_removed += folderfs.sweep_owned_temp_files(root_dir)
                continue
            except WorkspaceFailure as exc:
                reason = exc.error.code.value
            stamp = self.clock()
            for file_row in self.store.list_files(workspace["workspace_id"], recursive=True):
                self.store.cancel_jobs_for_file(file_row["file_id"], stamp, reason=reason)
            self.store.update_workspace(
                workspace["workspace_id"],
                {"lifecycle_state": WorkspaceLifecycleState.CLOSED.value, "closed_at": stamp, "updated_at": stamp},
            )
            self.store.upsert_watch_state(
                workspace["workspace_id"], {"watching": 0, "last_error": reason, "updated_at": stamp}
            )
            self._emit(workspace["workspace_id"], None, "workspace.closed", 0, {"reason": reason})
            closed += 1
        known: List[Path] = []
        for workspace in self.store.list_all_workspaces():
            for row in self.store.list_files(workspace["workspace_id"], recursive=True, include_deleted=True):
                if (row.get("origin") or "blob") == ContentOrigin.EXTERNAL.value:
                    continue
                for revision in self.store.list_revisions(row["file_id"]):
                    try:
                        known.append(
                            self.storage.blob_path(workspace["tenant_id"], workspace["workspace_id"], row["file_id"], int(revision["revision"]))
                        )
                    except StorageError:
                        continue
        orphans = 0
        for blob in self.storage.orphan_blobs(known):
            try:
                blob.unlink()
                orphans += 1
            except OSError:
                continue
        return {
            "requeued_jobs": requeued,
            "temp_removed": temp_removed,
            "orphan_blobs_removed": orphans,
            "workspaces_closed": closed,
        }

    def workspace_usage(self, workspace_id: str, scope: ScopeView) -> Dict[str, Any]:
        record = self._workspace_record(workspace_id, scope)
        provider = WorkspaceStorageProvider(record.get("storage_provider") or "server_managed")
        if self._is_folder_backed(record) or provider is WorkspaceStorageProvider.LOCAL_BROWSER:
            # Zero-copy: the workspace holds metadata, not file bodies.
            return {
                "usage_bytes": 0,
                "limit_bytes": 0,
                "files": self.store.count_files(workspace_id, kind=FileKind.FILE.value),
                "file_limit": self.settings.max_files_per_workspace,
                "zero_copy": True,
                "storage_provider": provider.value,
            }
        return {
            "usage_bytes": self.storage.workspace_usage(record["tenant_id"], workspace_id),
            "limit_bytes": self.settings.max_workspace_bytes,
            "files": self.store.count_files(workspace_id, kind=FileKind.FILE.value),
            "file_limit": self.settings.max_files_per_workspace,
            "zero_copy": False,
            "storage_provider": provider.value,
        }
