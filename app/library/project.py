"""WO-R33 WP-02/WP-04: repository-based project customisation (``<project>/.agcore/``).

A project's memory, skills, rules, hooks, workflows, MCP definitions and settings are plain
files in the project's own folder, so they travel with the repository and survive restarts::

    .agcore/
      MEMORY.md                      index (managed block + free text)
      memory/architecture.md         entries (one ``##`` section each)
      memory/decisions.md
      memory/known-issues.md
      memory/lessons-learned.md
      skills/<name>/SKILL.md
      rules/*.json|md                the existing workspace rules path (R3)
      hooks/*.json                   trusted handler ids only
      workflows/*.json
      mcp.json                       definitions only (registration stays an admin action)
      settings.json

Every read and write goes through the workspace manager with the caller's scope, so a project
is only visible to whoever may open its workspace (scope isolation) and every provider gets
the same contract:

* ``server_managed`` / ``server_mounted_folder`` (incl. desktop): read + write, with the
  manager's revisions (history, diff) and ``expected_content_hash`` conflict detection.
* read-only folders: read only.
* ``local_browser``: the server holds a *snapshot*; customisations are read from it and are
  read-only here (stated in :meth:`ProjectCustomizations.overview` as ``limitation``).

Memory entries carry provenance (``source``), timestamps and a verification flag; context
assembly (:meth:`memory_context`) uses MEMORY.md as the index and adds only the entries that
are relevant to the turn, inside a token budget.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import sqlite3
import heapq
import contextvars
import threading
from collections import OrderedDict
from contextlib import contextmanager
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from app.library.definitions import checksum_files, validate_item
from app.library.secret_scan import find_secrets

__all__ = ["ProjectCustomizations", "ProjectError", "MemoryEntry", "MEMORY_CATEGORIES", "SessionMemory",
           "ProductMemory", "get_project_customizations", "turn_memory_context"]

ROOT = ".agcore"

# CLOSE-03 ADDENDUM 01 F04 / ADDENDUM 02 R02: (1) within one initialization pass the .agcore listing is taken
# once — it only locates files, it is never the authorization; (2) every read checks the caller's access to that
# one file, the delegated scope and the Workspace lifecycle, and takes the CURRENT revision/hash; (3) only
# server-stored (immutable blob) revisions are cached, keyed by (workspace, file_id, revision, content_hash);
# folder-backed files can change on disk before a sync, so they are read and hash-verified every time and a
# mismatch is a conflict, never cached; (4) the cache has an entry and a total byte budget (LRU).
_LISTING_MEMO: contextvars.ContextVar[Optional[Dict[Tuple[str, str], Dict[str, Any]]]] = contextvars.ContextVar(
    "agcore_project_listing_memo", default=None)
_CONTENT_CACHE: "OrderedDict[Tuple[str, str, int, str], Tuple[str, int]]" = OrderedDict()
_CONTENT_CACHE_LOCK = threading.Lock()
_CONTENT_CACHE_MAX_ENTRIES = 512
_CONTENT_CACHE_MAX_TEXT = 256 * 1024
_CONTENT_CACHE_BYTES = [0]


def content_cache_budget() -> int:
    """Total byte budget (conservative estimate of retained text + key overhead). AGCORE_PROJECT_CONTENT_CACHE_BYTES."""
    import os

    try:
        return max(0, int(os.environ.get("AGCORE_PROJECT_CONTENT_CACHE_BYTES", str(32 * 1024 * 1024))))
    except ValueError:
        return 32 * 1024 * 1024


def _entry_cost(text: str) -> int:
    import sys

    return sys.getsizeof(text) + 256  # str object incl. header + key tuple/OrderedDict node overhead


def content_cache_stats() -> Dict[str, int]:
    with _CONTENT_CACHE_LOCK:
        return {"entries": len(_CONTENT_CACHE), "bytes": _CONTENT_CACHE_BYTES[0], "budget": content_cache_budget()}


def _cache_put(key: Tuple[str, str, int, str], text: str) -> None:
    cost = _entry_cost(text)
    budget = content_cache_budget()
    if len(text) > _CONTENT_CACHE_MAX_TEXT or cost > budget:
        return  # one oversized item is never cached
    with _CONTENT_CACHE_LOCK:
        old = _CONTENT_CACHE.pop(key, None)
        if old is not None:
            _CONTENT_CACHE_BYTES[0] -= old[1]
        _CONTENT_CACHE[key] = (text, cost)
        _CONTENT_CACHE_BYTES[0] += cost
        while _CONTENT_CACHE and (len(_CONTENT_CACHE) > _CONTENT_CACHE_MAX_ENTRIES or _CONTENT_CACHE_BYTES[0] > budget):
            _k, (_t, c) = _CONTENT_CACHE.popitem(last=False)
            _CONTENT_CACHE_BYTES[0] -= c


def _cache_get(key: Tuple[str, str, int, str]) -> Optional[str]:
    with _CONTENT_CACHE_LOCK:
        hit = _CONTENT_CACHE.get(key)
        if hit is None:
            return None
        _CONTENT_CACHE.move_to_end(key)
        return hit[0]


def _cache_clear() -> None:
    with _CONTENT_CACHE_LOCK:
        _CONTENT_CACHE.clear()
        _CONTENT_CACHE_BYTES[0] = 0


@contextmanager
def control_plane_pass():
    """One run-initialization pass: the .agcore listing is read at most once per (workspace, caller)."""

    from app.workspace.manager import validation_snapshot

    token = _LISTING_MEMO.set({})
    try:
        with validation_snapshot():
            yield
    finally:
        _LISTING_MEMO.reset(token)


def _scope_key(scope: Any) -> str:
    return "|".join(str(getattr(scope, attr, "") or "") for attr in ("tenant_id", "owner_id", "service_id", "role"))
MEMORY_CATEGORIES = ("architecture", "decisions", "known-issues", "lessons-learned")
_ENTRY_META = re.compile(r"<!--\s*agcore:memory\s+(.*?)-->", re.S)
_META_PAIR = re.compile(r'(\w+)=("([^"]*)"|\S+)')
_INDEX_START = "<!-- agcore:index:start -->"
_INDEX_END = "<!-- agcore:index:end -->"
_MAX_ENTRY_CHARS = 4000
_AUTHORABLE = frozenset({"skills", "workflows"})
_KIND_DIRS = {"skills": "skills", "rules": "rules", "hooks": "hooks", "workflows": "workflows"}


def is_authoring_state_path(path: str) -> bool:
    parts = [part.split(":", 1)[0].rstrip(" .").casefold() for part in path.split("/")]
    return parts[:2] == [ROOT, "authoring"]


class ProjectError(RuntimeError):
    def __init__(self, code: str, detail: str = "", *, status: int = 400, **context: Any) -> None:
        self.code = code
        self.status = status
        self.context = context
        super().__init__(f"{code}: {detail}" if detail else code)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _tokens(text: str) -> List[str]:
    lowered = (text or "").lower()
    words = re.findall(r"[a-z0-9_]{2,}", lowered)
    hangul = re.findall(r"[가-힣]+", lowered)
    grams = [chunk[i:i + 2] for chunk in hangul for i in range(max(1, len(chunk) - 1))]
    return words + grams


def _similarity(a: str, b: str) -> float:
    left, right = set(_tokens(a)), set(_tokens(b))
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def estimate_tokens(text: str) -> int:
    # Conservative for Korean: ~1 token per 2 characters, never below the word count.
    return max(len(text) // 2, len(text.split()))


@dataclass
class MemoryEntry:
    id: str
    category: str
    title: str
    body: str
    source: str = "user"
    created: str = ""
    updated: str = ""
    verified: bool = False
    scope: str = "workspace"

    def render(self) -> str:
        meta = (f'id={self.id} source="{self.source}" created={self.created} updated={self.updated} '
                f'verified={"true" if self.verified else "false"}')
        return f"## {self.title}\n<!-- agcore:memory {meta} -->\n{self.body.strip()}\n"

    def as_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "category": self.category, "title": self.title, "body": self.body,
                "source": self.source, "created": self.created, "updated": self.updated,
                "verified": self.verified, "scope": self.scope}


def parse_memory_file(category: str, text: str) -> Tuple[str, List[MemoryEntry]]:
    """Split a category file into (preamble, entries).  Unmanaged ``##`` sections become entries too."""
    lines = (text or "").splitlines()
    preamble: List[str] = []
    entries: List[MemoryEntry] = []
    current: Optional[Dict[str, Any]] = None
    for line in lines:
        if line.startswith("## "):
            if current is not None:
                entries.append(_finish(category, current))
            current = {"title": line[3:].strip(), "lines": []}
            continue
        if current is None:
            preamble.append(line)
        else:
            current["lines"].append(line)
    if current is not None:
        entries.append(_finish(category, current))
    return "\n".join(preamble).strip(), entries


def _finish(category: str, raw: Mapping[str, Any]) -> MemoryEntry:
    body = "\n".join(raw["lines"])
    meta: Dict[str, str] = {}
    match = _ENTRY_META.search(body)
    if match:
        for key, value, quoted in _META_PAIR.findall(match.group(1)):
            meta[key] = quoted if value.startswith('"') else value
        body = (body[:match.start()] + body[match.end():])
    digest = hashlib.sha1(f"{category}:{raw['title']}".encode("utf-8")).hexdigest()[:10]
    return MemoryEntry(
        id=meta.get("id") or f"mem-{digest}", category=category, title=str(raw["title"]), body=body.strip(),
        source=meta.get("source", "file"), created=meta.get("created", ""), updated=meta.get("updated", ""),
        verified=meta.get("verified", "false") == "true",
    )


def render_memory_file(category: str, preamble: str, entries: Iterable[MemoryEntry]) -> str:
    title = category.replace("-", " ").title()
    head = preamble.strip() or f"# {title}"
    parts = [head, ""]
    for entry in entries:
        parts.append(entry.render())
    return "\n".join(parts).rstrip() + "\n"


def render_index(existing: str, entries: Mapping[str, List[MemoryEntry]]) -> str:
    lines = [_INDEX_START, "", "<!-- 이 블록은 AGCore가 관리합니다. 블록 밖의 내용은 그대로 유지됩니다. -->", ""]
    for category in MEMORY_CATEGORIES:
        items = entries.get(category) or []
        lines.append(f"### {category} ({len(items)})")
        for entry in items:
            mark = "" if entry.verified else " _(미검증)_"
            lines.append(f"- [{entry.title}](memory/{category}.md) `{entry.id}`{mark}")
        lines.append("")
    lines.append(_INDEX_END)
    block = "\n".join(lines)
    text = existing or "# Project Memory\n\n프로젝트에서 반복해서 쓰는 사실·결정·주의사항입니다.\n\n"
    if _INDEX_START in text and _INDEX_END in text:
        start = text.index(_INDEX_START)
        end = text.index(_INDEX_END) + len(_INDEX_END)
        return text[:start] + block + text[end:]
    return text.rstrip() + "\n\n" + block + "\n"


# --------------------------------------------------------------------------------------
# Session / product memory (server-side scopes)
# --------------------------------------------------------------------------------------
SessionMemoryKey = Tuple[str, str, str, str, str, str]


def session_memory_key(scope: Any, conversation_id: str, *, workspace_id: Optional[str],
                       branch_id: str = "main") -> SessionMemoryKey:
    return (str(scope.tenant_id or ""), str(scope.owner_id or ""), str(scope.service_id or ""),
            conversation_id, workspace_id or "", branch_id)


class SessionMemory:
    """Bounded, restart-safe notes in the existing conversation archive."""

    def __init__(self, max_entries: int = 50) -> None:
        self.max_entries = max_entries

    def add(self, key: SessionMemoryKey, entry: MemoryEntry, *, supersedes_id: Optional[str] = None) -> MemoryEntry:
        from app.runtime.conversation_archive import archive

        entry.scope = "session"
        archive().remember(key, entry.id, entry.as_dict(), self.max_entries, supersedes_id=supersedes_id)
        return entry

    def list(self, key: SessionMemoryKey, *, limit: int = -1) -> List[MemoryEntry]:
        from app.runtime.conversation_archive import archive

        return [MemoryEntry(**row) for row in archive().session_notes(key, limit)]

    def history(self, key: SessionMemoryKey) -> List[Dict[str, Any]]:
        from app.runtime.conversation_archive import archive

        return archive().session_note_history(key)

    def delete(self, key: SessionMemoryKey, entry_id: str) -> bool:
        from app.runtime.conversation_archive import archive

        return archive().forget(key, entry_id)


class ProductMemory:
    """Per tenant+service memory (``product`` scope), a JSON file under the AGCore state dir."""

    def __init__(self, path: Optional[str] = None) -> None:
        from pathlib import Path

        if path is None:
            from app.config import STATE_DIR

            path = str(Path(STATE_DIR) / "memory" / "product.json")
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load(self) -> Dict[str, List[Dict[str, Any]]]:
        if not self.path.is_file():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def list(self, tenant: str, service: str) -> List[MemoryEntry]:
        rows = self._load().get(f"{tenant}/{service}", [])
        return [MemoryEntry(**{**row, "scope": "product"}) for row in rows]

    def save(self, tenant: str, service: str, entries: List[MemoryEntry]) -> None:
        with self._lock:
            data = self._load()
            data[f"{tenant}/{service}"] = [entry.as_dict() for entry in entries]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)


# --------------------------------------------------------------------------------------
# Project service
# --------------------------------------------------------------------------------------
class ProjectCustomizations:
    def __init__(self, manager_factory: Any = None, *, product_memory: Optional[ProductMemory] = None) -> None:
        self._manager_factory = manager_factory
        self.sessions = SessionMemory()
        self._product = product_memory
        self.listeners: List[Any] = []
        # WO-R34 WP-03 fast path: parsed memory + inverted index per workspace, keyed by file revisions
        self._snapshots: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._snapshot_lock = threading.Lock()
        self.snapshot_stats = {"hits": 0, "builds": 0, "parse_files": 0}

    @property
    def product(self) -> ProductMemory:
        if self._product is None:
            self._product = ProductMemory()
        return self._product

    def manager(self) -> Any:
        if self._manager_factory is not None:
            return self._manager_factory()
        from app.workspace.runtime import get_runtime

        return get_runtime().manager

    # -- provider / access --------------------------------------------------------------
    def access(self, workspace_id: str, scope: Any) -> Dict[str, Any]:
        from app.workspace.contracts import WorkspaceStorageProvider

        identity = self.manager().get_workspace(workspace_id, scope)
        root = identity.root
        provider = root.storage_provider
        adapter, writable, limitation = "server_managed", True, ""
        if provider is WorkspaceStorageProvider.LOCAL_BROWSER:
            adapter, writable = "browser_snapshot", False
            limitation = ("브라우저 로컬 폴더는 서버가 스냅샷만 보관합니다. .agcore 변경은 폴더에서 직접 편집한 뒤 "
                          "다시 동기화하세요(이 화면에서는 읽기 전용).")
        elif root.read_only:
            adapter, writable = "read_only_folder", False
            limitation = "읽기 전용 폴더입니다. .agcore를 수정할 수 없습니다."
        elif provider is WorkspaceStorageProvider.SERVER_MOUNTED_FOLDER:
            adapter = "writable_folder"
        elif root.zero_copy or root.display_path:
            adapter = "writable_folder"
        return {"workspace_id": workspace_id, "name": identity.name, "storage_provider": provider.value,
                "adapter": adapter, "writable": writable, "limitation": limitation}

    def _require_writable(self, workspace_id: str, scope: Any) -> None:
        access = self.access(workspace_id, scope)
        if not access["writable"]:
            raise ProjectError("project_read_only", access["limitation"], status=409, adapter=access["adapter"])

    # -- raw files ----------------------------------------------------------------------
    def _files(self, workspace_id: str, scope: Any) -> Dict[str, Any]:
        memo = _LISTING_MEMO.get()
        if memo is not None:
            key = (workspace_id, _scope_key(scope))
            if key not in memo:
                memo[key] = self._files_uncached(workspace_id, scope)
            return memo[key]
        return self._files_uncached(workspace_id, scope)

    def _files_uncached(self, workspace_id: str, scope: Any) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        manager = self.manager()
        store = getattr(manager, "store", None)
        if store is not None and hasattr(store, "find_file_by_name") and store.find_file_by_name(workspace_id, None, ROOT) is None:
            manager.get_workspace(workspace_id, scope)  # access is still checked for an empty project
            return out
        # CLOSE-03 A1 (U01): read only the control-plane subtree. Access and pins are checked by the manager on
        # every call (no cached authorization); the whole-Workspace enumeration stays for explicit browsing only.
        root = store.find_root_entry_exact(workspace_id, ROOT) if hasattr(store, "find_root_entry_exact") else None
        if root is not None and hasattr(manager, "list_subtree"):
            listing = manager.list_subtree(workspace_id, scope, root["file_id"])
        elif root is None and hasattr(store, "find_root_entry_exact"):
            manager.get_workspace(workspace_id, scope)
            return out  # only a differently-cased root exists, which was never the project root
        else:
            listing = manager.list_files(workspace_id, scope, recursive=True)
        for item in listing:
            if getattr(item.kind, "value", item.kind) != "file":
                continue
            rel = (item.relative_path or item.path or "").lstrip("/")
            if rel == ROOT or rel.startswith(ROOT + "/"):
                out[rel] = item
        return out

    def read(self, workspace_id: str, scope: Any, rel: str, *, revision: Optional[int] = None) -> Optional[Dict[str, Any]]:
        item = self._files(workspace_id, scope).get(rel)
        if item is None:
            return None
        manager = self.manager()
        cap = int(getattr(getattr(manager, "settings", None), "max_file_bytes", 0) or 0) or 512 * 1024
        if revision is not None or not hasattr(manager, "read_file_bytes"):
            content = manager.read_file(workspace_id, item.file_id, scope, revision=revision, max_bytes=cap)
            text = content.text if content.text is not None else content.bytes.decode("utf-8", errors="replace")
            return {"path": rel, "file_id": item.file_id, "text": text, "content_hash": content.content_hash,
                    "revision": content.revision}
        # R02 / REV.01: per-read authorization of this one file (owner/tenant/service via _file_record, delegated
        # scope and run pin via check_read) and the Workspace lifecycle, on the file's CURRENT record — never the
        # memoized listing's. No display path is built (REV.01 A0: the parent-chain walk of get_file_metadata
        # was the measured cost); the workspace record comes from this pass's validation snapshot.
        from app.workspace.pins import check_read

        record = manager._file_record(workspace_id, item.file_id, scope)
        manager._require_open(manager._workspace_record(workspace_id, scope))
        current_rev = int(record["revision"])
        check_read(item.file_id, None, current_rev)
        current_hash = str(record.get("content_hash") or "")
        immutable = (record.get("origin") or "blob") == "blob"
        key = (workspace_id, item.file_id, current_rev, current_hash)
        if immutable and current_hash:
            cached = _cache_get(key)
            if cached is not None:
                # REV.01 R02: a hit honours this run's pin exactly as the reader does (never the current revision
                # in place of a pinned one); permits_file and the pinned revision were checked above.
                pin = check_read(item.file_id, None, current_rev)
                if pin is not None and pin.content_hash and pin.content_hash != current_hash:
                    from app.workspace.manager import WorkspaceFailure
                    from app.workspace.contracts import WorkspaceErrorCode

                    raise WorkspaceFailure(WorkspaceErrorCode.CONTENT_CONFLICT, file_id=item.file_id,
                                           revision=current_rev, reason="pinned_hash_mismatch")
                return {"path": rel, "file_id": item.file_id, "text": cached, "content_hash": current_hash,
                        "revision": current_rev}
        data, got_rev, got_hash = manager.read_file_bytes(workspace_id, item.file_id, scope, revision=current_rev,
                                                         max_bytes=cap, _validated_record=record)  # hash-verified bytes of that revision
        from app.workspace.textutil import decode_text

        text = decode_text(data)[0] if data else ""
        if text is None:
            text = data.decode("utf-8", errors="replace")
        if immutable and got_hash == current_hash and int(got_rev) == current_rev:
            _cache_put(key, text)
        return {"path": rel, "file_id": item.file_id, "text": text, "content_hash": got_hash, "revision": int(got_rev)}

    def write(self, workspace_id: str, scope: Any, rel: str, text: str, *,
              expected_content_hash: Optional[str] = None, create_only: bool = False) -> Dict[str, Any]:
        from app.workspace.contracts import WorkspaceWriteRequest
        from app.workspace.manager import WorkspaceFailure

        if not (rel == ROOT or rel.startswith(ROOT + "/")) or ".." in rel.split("/"):
            raise ProjectError("path_outside_agcore", rel)
        self._require_writable(workspace_id, scope)
        findings = find_secrets(text)
        if findings:
            raise ProjectError("credential_not_allowed", ", ".join(findings), status=422)
        if create_only and rel in self._files(workspace_id, scope):
            raise ProjectError("already_exists", rel, status=409)
        try:
            result = self.manager().write_file(workspace_id, scope, WorkspaceWriteRequest(
                path=rel, content=text, mime_type="text/markdown" if rel.endswith(".md") else "application/json",
                expected_content_hash=expected_content_hash, overwrite=not create_only,
            ))
        except WorkspaceFailure as exc:
            code = getattr(getattr(exc, "error", None), "code", None)
            code_value = getattr(code, "value", str(code))
            if code_value == "file_exists" and create_only:
                raise ProjectError("already_exists", rel, status=409) from exc
            if code_value == "content_conflict":
                raise ProjectError("edit_conflict", "the file changed since it was read", status=409) from exc
            raise ProjectError(code_value or "workspace_error", str(exc), status=getattr(exc, "status_code", 400)) from exc
        for listener in list(self.listeners):
            listener(workspace_id, rel)
        return {"path": rel, "revision": result.revision, "content_hash": result.content_hash}

    def delete(self, workspace_id: str, scope: Any, rel: str) -> Dict[str, Any]:
        self._require_writable(workspace_id, scope)
        item = self._files(workspace_id, scope).get(rel)
        if item is None:
            raise ProjectError("not_found", rel, status=404)
        self.manager().delete_file(workspace_id, item.file_id, scope)
        for listener in list(self.listeners):
            listener(workspace_id, rel)
        return {"path": rel, "deleted": True}

    def history(self, workspace_id: str, scope: Any, rel: str) -> List[Dict[str, Any]]:
        item = self._files(workspace_id, scope).get(rel)
        if item is None:
            raise ProjectError("not_found", rel, status=404)
        rows = self.manager().store.list_revisions(item.file_id)
        return [{"revision": row.get("revision"), "content_hash": row.get("content_hash"),
                 "created_at": row.get("created_at"), "size_bytes": row.get("size_bytes")} for row in rows]

    def diff(self, workspace_id: str, scope: Any, rel: str, base: int, target: Optional[int] = None) -> Dict[str, Any]:
        left = self.read(workspace_id, scope, rel, revision=base)
        right = self.read(workspace_id, scope, rel, revision=target)
        if left is None or right is None:
            raise ProjectError("not_found", rel, status=404)
        lines = difflib.unified_diff(left["text"].splitlines(keepends=True), right["text"].splitlines(keepends=True),
                                     fromfile=f"{rel}@{left['revision']}", tofile=f"{rel}@{right['revision']}")
        text = "".join(lines)
        return {"path": rel, "base": left["revision"], "target": right["revision"], "changed": bool(text), "diff": text}

    # -- overview -----------------------------------------------------------------------
    def overview(self, workspace_id: str, scope: Any) -> Dict[str, Any]:
        access = self.access(workspace_id, scope)
        files = sorted(self._files(workspace_id, scope))
        groups: Dict[str, List[str]] = {"memory": [], "skills": [], "rules": [], "hooks": [], "workflows": [],
                                        "mcp": [], "settings": [], "other": []}
        for rel in files:
            sub = rel[len(ROOT) + 1:]
            if sub == "MEMORY.md" or sub.startswith("memory/"):
                groups["memory"].append(rel)
            elif sub.startswith("skills/"):
                groups["skills"].append(rel)
            elif sub.startswith("rules/") or sub in ("rules.json", "rules.md"):
                groups["rules"].append(rel)
            elif sub.startswith("hooks/"):
                groups["hooks"].append(rel)
            elif sub.startswith("workflows/"):
                groups["workflows"].append(rel)
            elif sub == "mcp.json":
                groups["mcp"].append(rel)
            elif sub == "settings.json":
                groups["settings"].append(rel)
            else:
                groups["other"].append(rel)
        return {**access, "root": ROOT, "files": groups, "initialized": bool(files)}

    def initialize(self, workspace_id: str, scope: Any) -> Dict[str, Any]:
        """Create the ``.agcore`` skeleton (never overwrites an existing file)."""
        self._require_writable(workspace_id, scope)
        existing = self._files(workspace_id, scope)
        created = []
        skeleton = {f"{ROOT}/memory/{category}.md": f"# {category.replace('-', ' ').title()}\n"
                    for category in MEMORY_CATEGORIES}
        skeleton[f"{ROOT}/settings.json"] = json.dumps(
            {"memory": {"enabled": True, "context_budget_tokens": 1500, "max_entries_per_turn": 4}}, indent=1) + "\n"
        for rel, text in skeleton.items():
            if rel not in existing:
                self.write(workspace_id, scope, rel, text)
                created.append(rel)
        if f"{ROOT}/MEMORY.md" not in existing:
            self.write(workspace_id, scope, f"{ROOT}/MEMORY.md", render_index("", {}))
            created.append(f"{ROOT}/MEMORY.md")
        return {"created": created}

    def settings(self, workspace_id: str, scope: Any) -> Dict[str, Any]:
        found = self.read(workspace_id, scope, f"{ROOT}/settings.json")
        defaults = {"memory": {"enabled": True, "context_budget_tokens": 1500, "max_entries_per_turn": 4}}
        if not found:
            return defaults
        try:
            data = json.loads(found["text"])
        except json.JSONDecodeError:
            return defaults
        merged = dict(defaults)
        if isinstance(data, Mapping):
            for key, value in data.items():
                merged[key] = {**merged.get(key, {}), **value} if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping) else value
        return merged

    # -- memory -------------------------------------------------------------------------
    def _memory(self, workspace_id: str, scope: Any) -> Dict[str, Tuple[str, List[MemoryEntry], Optional[str]]]:
        out = {}
        for category in MEMORY_CATEGORIES:
            found = self.read(workspace_id, scope, f"{ROOT}/memory/{category}.md")
            preamble, entries = parse_memory_file(category, found["text"] if found else "")
            out[category] = (preamble, entries, found["content_hash"] if found else None)
        return out

    def memory_entries(self, workspace_id: str, scope: Any, *, query: str = "") -> List[Dict[str, Any]]:
        entries = [entry for _, items, _ in self._memory(workspace_id, scope).values() for entry in items]
        if query.strip():
            scored = [(self._score(query, entry), entry) for entry in entries]
            entries = [entry for score, entry in sorted(scored, key=lambda pair: -pair[0]) if score > 0]
        return [entry.as_dict() for entry in entries]

    @staticmethod
    def _score(query: str, entry: MemoryEntry) -> float:
        title = _similarity(query, entry.title)
        body = _similarity(query, entry.body)
        lowered = query.lower()
        exact = 0.5 if entry.title.lower() in lowered or any(word in entry.title.lower() for word in lowered.split() if len(word) > 2) else 0.0
        return round(2 * title + body + exact, 4)

    def conflicts(self, workspace_id: str, scope: Any, title: str, body: str, *, exclude: str = "") -> List[Dict[str, Any]]:
        found = []
        for _, items, _ in self._memory(workspace_id, scope).values():
            for entry in items:
                if entry.id == exclude:
                    continue
                score = max(_similarity(title, entry.title), _similarity(f"{title} {body}", f"{entry.title} {entry.body}"))
                if entry.title.strip().lower() == title.strip().lower() or score >= 0.55:
                    found.append({"id": entry.id, "category": entry.category, "title": entry.title,
                                  "similarity": round(score, 3)})
        return found

    def _save_category(self, workspace_id: str, scope: Any, category: str, preamble: str, entries: List[MemoryEntry],
                       expected_hash: Optional[str]) -> None:
        self.write(workspace_id, scope, f"{ROOT}/memory/{category}.md", render_memory_file(category, preamble, entries),
                   expected_content_hash=expected_hash)
        self._reindex(workspace_id, scope)

    def _reindex(self, workspace_id: str, scope: Any) -> None:
        memory = self._memory(workspace_id, scope)
        current = self.read(workspace_id, scope, f"{ROOT}/MEMORY.md")
        text = render_index(current["text"] if current else "", {cat: items for cat, (_, items, _) in memory.items()})
        if current is None or current["text"] != text:
            self.write(workspace_id, scope, f"{ROOT}/MEMORY.md", text,
                       expected_content_hash=current["content_hash"] if current else None)

    def add_memory(self, workspace_id: str, scope: Any, *, category: str, title: str, body: str, source: str = "user",
                   verified: bool = False, force: bool = False) -> Dict[str, Any]:
        if category not in MEMORY_CATEGORIES:
            raise ProjectError("invalid_category", category)
        title, body = title.strip(), body.strip()
        if not title or not body:
            raise ProjectError("title_and_body_required")
        if len(body) > _MAX_ENTRY_CHARS:
            raise ProjectError("entry_too_long", f"max {_MAX_ENTRY_CHARS} chars", status=422)
        findings = find_secrets(f"{title}\n{body}")
        if findings:
            raise ProjectError("credential_not_allowed", ", ".join(findings), status=422)
        conflicts = self.conflicts(workspace_id, scope, title, body)
        if conflicts and not force:
            raise ProjectError("memory_conflict", "a similar entry exists", status=409, conflicts=conflicts)
        memory = self._memory(workspace_id, scope)
        preamble, entries, digest = memory[category]
        now = _now()
        entry = MemoryEntry(id=f"mem-{uuid.uuid4().hex[:10]}", category=category, title=title, body=body,
                            source=source[:120], created=now, updated=now, verified=verified)
        self._save_category(workspace_id, scope, category, preamble, [*entries, entry], digest)
        return {"entry": entry.as_dict(), "conflicts": conflicts}

    def _locate(self, workspace_id: str, scope: Any, entry_id: str):
        for category, (preamble, entries, digest) in self._memory(workspace_id, scope).items():
            for index, entry in enumerate(entries):
                if entry.id == entry_id:
                    return category, preamble, entries, digest, index
        raise ProjectError("memory_not_found", entry_id, status=404)

    def update_memory(self, workspace_id: str, scope: Any, entry_id: str, *, title: Optional[str] = None,
                      body: Optional[str] = None, verified: Optional[bool] = None,
                      category: Optional[str] = None) -> Dict[str, Any]:
        source_cat, preamble, entries, digest, index = self._locate(workspace_id, scope, entry_id)
        entry = entries[index]
        if title is not None:
            entry.title = title.strip()
        if body is not None:
            if len(body) > _MAX_ENTRY_CHARS:
                raise ProjectError("entry_too_long", status=422)
            entry.body = body.strip()
        findings = find_secrets(f"{entry.title}\n{entry.body}")
        if findings:
            raise ProjectError("credential_not_allowed", ", ".join(findings), status=422)
        if verified is not None:
            entry.verified = bool(verified)
        entry.updated = _now()
        if category and category != source_cat:
            if category not in MEMORY_CATEGORIES:
                raise ProjectError("invalid_category", category)
            remaining = entries[:index] + entries[index + 1:]
            self.write(workspace_id, scope, f"{ROOT}/memory/{source_cat}.md",
                       render_memory_file(source_cat, preamble, remaining), expected_content_hash=digest)
            target_pre, target_entries, target_digest = self._memory(workspace_id, scope)[category]
            entry.category = category
            self._save_category(workspace_id, scope, category, target_pre, [*target_entries, entry], target_digest)
        else:
            self._save_category(workspace_id, scope, source_cat, preamble, entries, digest)
        return {"entry": entry.as_dict()}

    def delete_memory(self, workspace_id: str, scope: Any, entry_id: str) -> Dict[str, Any]:
        category, preamble, entries, digest, index = self._locate(workspace_id, scope, entry_id)
        removed = entries.pop(index)
        self._save_category(workspace_id, scope, category, preamble, entries, digest)
        return {"deleted": removed.id}

    # -- WO-R34 WP-03: memory fast path ------------------------------------------------------
    def _memory_file_records(self, workspace_id: str, scope: Any) -> Optional[Dict[str, Optional[Dict[str, Any]]]]:
        """The memory/settings file rows by path (a few indexed lookups, no workspace listing)."""

        manager = self.manager()
        store = getattr(manager, "store", None)
        if store is None or not hasattr(store, "find_file_by_name"):
            return None
        manager.get_workspace(workspace_id, scope)  # access check (scope isolation)
        batch=getattr(store,'project_memory_records',None)
        if callable(batch):
            return batch(workspace_id,ROOT,MEMORY_CATEGORIES)
        root = store.find_file_by_name(workspace_id, None, ROOT)
        records: Dict[str, Optional[Dict[str, Any]]] = {}
        if root is None:
            return records
        records[f"{ROOT}/settings.json"] = store.find_file_by_name(workspace_id, root["file_id"], "settings.json")
        folder = store.find_file_by_name(workspace_id, root["file_id"], "memory")
        for category in MEMORY_CATEGORIES:
            records[f"{ROOT}/memory/{category}.md"] = (
                store.find_file_by_name(workspace_id, folder["file_id"], f"{category}.md") if folder else None)
        return records

    def _memory_snapshot(self, workspace_id: str, scope: Any) -> Dict[str, Any]:
        records = self._memory_file_records(workspace_id, scope)
        if records is None:  # manager without a store (tests/fakes): parse every turn as before
            memory = self._memory(workspace_id, scope)
            return _build_snapshot(None, self.settings(workspace_id, scope), memory, [])
        token = tuple(sorted((rel, (row or {}).get("file_id"), (row or {}).get("revision"), (row or {}).get("content_hash"))
                             for rel, row in records.items()))
        with self._snapshot_lock:
            cached = self._snapshots.get(workspace_id)
            if cached is not None and cached["token"] == token:
                self._snapshots.move_to_end(workspace_id)
                self.snapshot_stats["hits"] += 1
                return {**cached, "_hit": True}
        errors: List[str] = []
        memory: Dict[str, Tuple[str, List[MemoryEntry], Optional[str]]] = {}
        for category in MEMORY_CATEGORIES:
            rel = f"{ROOT}/memory/{category}.md"
            text, digest = "", None
            if records.get(rel):
                try:
                    found = self.read(workspace_id, scope, rel)
                    text, digest = (found["text"], found["content_hash"]) if found else ("", None)
                    self.snapshot_stats["parse_files"] += 1
                except Exception as exc:  # noqa: BLE001 - reported, never silent
                    errors.append(f"{category}:{getattr(exc, 'code', type(exc).__name__)}")
            preamble, entries = parse_memory_file(category, text)
            memory[category] = (preamble, entries, digest)
        snapshot = _build_snapshot(token, self.settings(workspace_id, scope), memory, errors)
        with self._snapshot_lock:
            self._snapshots[workspace_id] = snapshot
            self._snapshots.move_to_end(workspace_id)
            while len(self._snapshots) > 64:
                self._snapshots.popitem(last=False)
            self.snapshot_stats["builds"] += 1
        return snapshot

    def memory_context(self, workspace_id: str, scope: Any, query: str, *, budget_tokens: Optional[int] = None,
                       max_entries: Optional[int] = None) -> Dict[str, Any]:
        """The memory block for one turn: index headline + only the relevant entries, within budget.

        WO-R34: parsed once per file revision (cached), candidates from an inverted token index,
        top-N by heap; no model call. Read/parse failures are reported in ``status``.
        """
        snapshot = self._memory_snapshot(workspace_id, scope)
        settings = snapshot["settings"].get("memory", {})
        status = {"entries_total": len(snapshot["entries"]), "errors": list(snapshot["errors"]),
                  "cache": "hit" if snapshot.get("_hit") else "built"}
        if settings.get("enabled") is False:
            return {"text": "", "entries": [], "tokens": 0, "reason": "memory_disabled", "status": status}
        budget = int(budget_tokens or settings.get("context_budget_tokens") or 1500)
        limit = int(max_entries or settings.get("max_entries_per_turn") or 4)
        entries: List[MemoryEntry] = snapshot["entries"]
        if not entries:
            return {"text": "", "entries": [], "tokens": 0,
                    "reason": "memory_unreadable" if snapshot["errors"] else "no_memory", "status": status}
        scored = _rank(snapshot, query, max(limit * 8, 32))
        status["candidates"] = len(scored)
        chosen: List[MemoryEntry] = []
        header = (f"[프로젝트 메모리] 이 프로젝트의 .agcore/MEMORY.md에 기록된 항목 {len(entries)}개 중 이번 요청과 관련된 것만 "
                  "아래에 싣습니다. 미검증 항목은 사실로 단정하지 말고, 현재 파일·근거와 다르면 현재 근거를 따르세요.")
        used = estimate_tokens(header)
        lines = [header]
        for score, entry in scored:
            if score <= 0 or len(chosen) >= limit:
                break
            body = entry.body if len(entry.body) <= 900 else entry.body[:900] + " …"
            block = f"- ({entry.category}{'' if entry.verified else ', 미검증'}) {entry.title}: {body}"
            cost = estimate_tokens(block)
            if used + cost > budget:
                continue
            lines.append(block)
            used += cost
            chosen.append(entry)
        if not chosen:
            return {"text": "", "entries": [], "tokens": 0, "reason": "no_relevant_entry", "status": status}
        return {"text": "\n".join(lines), "entries": [entry.id for entry in chosen], "tokens": used, "budget": budget,
                "status": status}

    # -- typed items (skills / rules / hooks / workflows / mcp) ----------------------------
    def item_path(self, kind: str, item_id: str, *, suffix: str = ".json") -> str:
        if kind == "skills":
            return f"{ROOT}/skills/{item_id}/SKILL.md"
        if kind == "mcp":
            return f"{ROOT}/mcp.json"
        if kind in _KIND_DIRS:
            return f"{ROOT}/{_KIND_DIRS[kind]}/{item_id}{suffix}"
        raise ProjectError("unknown_kind", kind, status=404)

    def items(self, workspace_id: str, scope: Any, kind: str) -> List[Dict[str, Any]]:
        files = self._files(workspace_id, scope)
        out = []
        for rel in sorted(files):
            sub = rel[len(ROOT) + 1:]
            if kind == "skills" and sub.startswith("skills/") and sub.endswith("/SKILL.md"):
                out.append({"id": sub.split("/")[1], "path": rel})
            elif kind == "mcp" and sub == "mcp.json":
                out.append({"id": "mcp", "path": rel})
            elif kind in ("rules", "hooks", "workflows") and sub.startswith(f"{kind}/") and sub.count("/") == 1:
                out.append({"id": sub.split("/")[1].rsplit(".", 1)[0], "path": rel})
        return out

    def skill_files(self, workspace_id: str, scope: Any, *, enabled_only: bool = False) -> Dict[str, Dict[str, str]]:
        grouped: Dict[str, Dict[str, str]] = {}
        for rel in sorted(self._files(workspace_id, scope)):
            sub = rel[len(ROOT) + 1:]
            parts = sub.split("/")
            if len(parts) >= 3 and parts[0] == "skills":
                found = self.read(workspace_id, scope, rel)
                if found:
                    grouped.setdefault(parts[1], {})["/".join(parts[2:])] = found["text"]
        return {
            name: group for name, group in grouped.items()
            if "SKILL.md" in group and (
                not enabled_only or self.item_enabled(workspace_id, scope, "skills", name, group)
            )
        }

    def _activation_path(self, kind: str, item_id: str) -> str:
        if kind not in _AUTHORABLE:
            raise ProjectError("not_authorable", kind, status=422)
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}", item_id):
            raise ProjectError("invalid_item_id", item_id, status=422)
        return f"{ROOT}/authoring/{kind}/{item_id}.json"

    def item_enabled(self, workspace_id: str, scope: Any, kind: str, item_id: str,
                     files: Mapping[str, str]) -> bool:
        from app.library.learning_s05 import PREFIX

        if item_id.startswith(PREFIX):
            from app.library.learning import get_skill_learning

            if not get_skill_learning().s05_item_active(workspace_id, scope, kind, item_id, checksum_files(files)):
                return False
        state = self.read(workspace_id, scope, self._activation_path(kind, item_id))
        if state is None:
            return True  # preserve existing file-based authoring for legacy project bundles
        try:
            checksum = json.loads(state["text"]).get("active_checksum")
        except (ValueError, AttributeError):
            return False
        return checksum == checksum_files(files)

    def preview_item(self, workspace_id: str, scope: Any, kind: str, item_id: str, text: str, *,
                     known_capabilities: Optional[Iterable[str]] = None,
                     file_name: Optional[str] = None) -> Dict[str, Any]:
        self.access(workspace_id, scope)
        suffix = ".md" if (kind == "rules" and (file_name or "").endswith(".md")) else ".json"
        rel = self.item_path(kind, item_id, suffix=suffix)
        name = rel.rsplit("/", 1)[-1]
        files = {name: text}
        if kind == "skills":
            files = {**self.skill_files(workspace_id, scope).get(item_id, {}), "SKILL.md": text}
        report = validate_item(kind, item_id, files, known_capabilities=known_capabilities)
        return {"ok": report.ok, "validation": dict(report), "path": rel}

    def save_item(self, workspace_id: str, scope: Any, kind: str, item_id: str, text: str, *,
                  expected_content_hash: Optional[str] = None, known_capabilities: Optional[Iterable[str]] = None,
                  file_name: Optional[str] = None, draft: bool = False) -> Dict[str, Any]:
        manager = self.manager()
        with manager.sync_service.workspace_lock(workspace_id):
            preview = self.preview_item(workspace_id, scope, kind, item_id, text,
                                        known_capabilities=known_capabilities, file_name=file_name)
            report = preview["validation"]
            if not preview["ok"]:
                raise ProjectError("validation_failed", "; ".join(report["errors"][:5]), status=422, report=report)
            rel = preview["path"]
            if draft:
                activation_path = self._activation_path(kind, item_id)
                current = self.read(workspace_id, scope, rel)
                if current is not None and current["content_hash"] != expected_content_hash:
                    raise ProjectError("edit_conflict", "the file changed since it was read", status=409)
                # Withdraw activation before the content write, including when restoring
                # the same checksum. If the write fails the item stays withdrawn.
                self.write(workspace_id, scope, activation_path, '{"active_checksum":null}\n')
                result = self.write(workspace_id, scope, rel, text, expected_content_hash=expected_content_hash,
                                    create_only=current is None)
            else:
                result = self.write(workspace_id, scope, rel, text, expected_content_hash=expected_content_hash)
            return {**result, "validation": report}

    def set_item_enabled(self, workspace_id: str, scope: Any, kind: str, item_id: str, *,
                         enabled: bool, expected_content_hash: str, learning_promotion: bool = False,
                         expected_active_checksum: Optional[str] = None) -> Dict[str, Any]:
        from app.library.learning_s05 import PREFIX

        if enabled and item_id.startswith(PREFIX) and not learning_promotion:
            raise ProjectError("learning_evaluation_required", "Use the evaluated learning approval.", status=409)
        rel = self.item_path(kind, item_id)
        activation_path = self._activation_path(kind, item_id)
        manager = self.manager()
        with manager.sync_service.workspace_lock(workspace_id):
            current = self.read(workspace_id, scope, rel)
            if current is None:
                raise ProjectError("not_found", rel, status=404)
            if current["content_hash"] != expected_content_hash:
                raise ProjectError("edit_conflict", "the file changed since it was read", status=409)
            checksum = None
            if enabled:
                files = {rel.rsplit("/", 1)[-1]: current["text"]}
                if kind == "skills":
                    files = self.skill_files(workspace_id, scope)[item_id]
                report = validate_item(kind, item_id, files)
                if not report.ok:
                    raise ProjectError("validation_failed", "; ".join(report["errors"][:5]), status=422, report=dict(report))
                checksum = checksum_files(files)
                if expected_active_checksum is not None and checksum != expected_active_checksum:
                    # CLOSE-04 F03: the approval bound every file that goes live, not only the item file.
                    raise ProjectError("activation_content_changed",
                                       "the item's files changed after the activation was approved", status=409)
            self.write(workspace_id, scope, activation_path, json.dumps({"active_checksum": checksum}) + "\n")
            return {"enabled": enabled, "content_hash": current["content_hash"]}

    def restore_item(self, workspace_id: str, scope: Any, kind: str, item_id: str, *, revision: int,
                     expected_content_hash: str, known_capabilities: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        self._activation_path(kind, item_id)
        rel = self.item_path(kind, item_id)
        prior = self.read(workspace_id, scope, rel, revision=revision)
        if prior is None:
            raise ProjectError("not_found", rel, status=404)
        return self.save_item(workspace_id, scope, kind, item_id, prior["text"], draft=True,
                              expected_content_hash=expected_content_hash, known_capabilities=known_capabilities)

    def export_bundle(self, workspace_id: str, scope: Any) -> Dict[str, Any]:
        files = {}
        for rel in sorted(self._files(workspace_id, scope)):
            found = self.read(workspace_id, scope, rel)
            if found and not is_authoring_state_path(rel):
                files[rel] = found["text"]
        return {"format": "agcore.project-bundle/1", "exported_at": time.time(), "files": files}

    def import_bundle(self, workspace_id: str, scope: Any, bundle: Mapping[str, Any], *, overwrite: bool = False) -> Dict[str, Any]:
        from app.workspace.contracts import InvalidRelativePath, validate_relative_path

        if bundle.get("format") != "agcore.project-bundle/1":
            raise ProjectError("unsupported_bundle_format", str(bundle.get("format")), status=422)
        incoming = bundle.get("files", {})
        if not isinstance(incoming, Mapping):
            raise ProjectError("invalid_bundle_files", status=422)
        self._require_writable(workspace_id, scope)
        manager = self.manager()
        written, skipped, failed = [], [], []
        with manager.sync_service.workspace_lock(workspace_id):
            existing = self._files(workspace_id, scope)
            skill_files = self.skill_files(workspace_id, scope)
            writes: Dict[str, str] = {}
            skill_groups: Dict[str, List[str]] = {}
            workflows: Dict[str, str] = {}
            for rel, text in incoming.items():
                try:
                    normalized = validate_relative_path(rel)
                except (InvalidRelativePath, TypeError):
                    failed.append({"path": str(rel), "code": "invalid_path"})
                    continue
                if not normalized.startswith(ROOT + "/") or is_authoring_state_path(normalized):
                    failed.append({"path": rel, "code": "path_not_importable"})
                    continue
                if rel in existing and not overwrite:
                    skipped.append(rel)
                    continue
                if not isinstance(text, str):
                    failed.append({"path": rel, "code": "invalid_text"})
                    continue
                if find_secrets(text):
                    failed.append({"path": rel, "code": "credential_not_allowed"})
                    continue
                parts = normalized.split("/")
                if len(parts) >= 4 and parts[1] == "skills":
                    item_id, name = parts[2], "/".join(parts[3:])
                    skill_files.setdefault(item_id, {})[name] = text
                    skill_groups.setdefault(item_id, []).append(rel)
                else:
                    kind_item = _kind_of(normalized)
                    if kind_item is not None:
                        kind, item_id, name = kind_item
                        report = validate_item(kind, item_id, {name: text})
                        if not report.ok:
                            failed.append({"path": rel, "code": "validation_failed", "errors": report["errors"][:3]})
                            continue
                        if kind == "workflows":
                            workflows[item_id] = rel
                writes[rel] = text

            for item_id, paths in skill_groups.items():
                report = validate_item("skills", item_id, skill_files[item_id])
                if not report.ok:
                    for rel in paths:
                        del writes[rel]
                        failed.append({"path": rel, "code": "validation_failed", "errors": report["errors"][:3]})
            groups = [("skills", item_id, paths) for item_id, paths in skill_groups.items()
                      if any(rel in writes for rel in paths)]
            groups.extend(("workflows", item_id, [rel]) for item_id, rel in workflows.items())
            for kind, item_id, paths in groups:
                try:
                    state_path = self._activation_path(kind, item_id)
                    self.write(workspace_id, scope, state_path, '{"active_checksum":null}\n')
                except ProjectError as exc:
                    for rel in paths:
                        del writes[rel]
                        failed.append({"path": rel, "code": exc.code})
            for rel, text in writes.items():
                try:
                    self.write(workspace_id, scope, rel, text, create_only=not overwrite)
                    written.append(rel)
                except ProjectError as exc:
                    failed.append({"path": rel, "code": exc.code})
        return {"written": written, "skipped": skipped, "failed": failed}


def _build_snapshot(token: Any, settings: Dict[str, Any], memory: Mapping[str, Tuple[str, List[MemoryEntry], Optional[str]]],
                    errors: List[str]) -> Dict[str, Any]:
    entries = [entry for _, items, _ in memory.values() for entry in items]
    title_tokens, body_tokens, titles = [], [], []
    postings: Dict[str, List[int]] = {}
    for index, entry in enumerate(entries):
        t, b = set(_tokens(entry.title)), set(_tokens(entry.body))
        title_tokens.append(t)
        body_tokens.append(b)
        titles.append(entry.title.lower())
        for term in t | b:
            postings.setdefault(term, []).append(index)
    return {"token": token, "settings": settings, "entries": entries, "errors": errors, "title_tokens": title_tokens,
            "body_tokens": body_tokens, "titles": titles, "postings": postings}


def _rank(snapshot: Mapping[str, Any], query: str, keep: int) -> List[Tuple[float, MemoryEntry]]:
    """Same score as :meth:`ProjectCustomizations._score`, computed only for candidate entries."""

    q_tokens = set(_tokens(query))
    lowered = query.lower()
    words = [word for word in lowered.split() if len(word) > 2]
    candidates: set = set()
    for token in q_tokens:
        candidates.update(snapshot["postings"].get(token, ()))
    # exact-title rule: an entry whose title occurs in the query, or shares a long query word
    for index, title in enumerate(snapshot["titles"]):
        if index not in candidates and (title in lowered or any(word in title for word in words)):
            candidates.add(index)
    entries = snapshot["entries"]

    def jaccard(left: set, right: set) -> float:
        if not left or not right:
            return 0.0
        return len(left & right) / len(left | right)

    scored = []
    for index in candidates:
        title = snapshot["titles"][index]
        exact = 0.5 if title in lowered or any(word in title for word in words) else 0.0
        score = round(2 * jaccard(q_tokens, snapshot["title_tokens"][index]) + jaccard(q_tokens, snapshot["body_tokens"][index]) + exact, 4)
        scored.append((score, index))
    best = heapq.nlargest(keep, scored, key=lambda pair: (pair[0], -pair[1]))
    return [(score, entries[index]) for score, index in best]


def turn_memory_context(service: "ProjectCustomizations", scope: Any, *, workspace_id: Optional[str],
                        conversation_id: Optional[str], query: str, branch_id: str = "main") -> Dict[str, Any]:
    """Memory for one agent turn: session + product + workspace, each only when relevant (fail-open)."""
    blocks: List[str] = []
    used: Dict[str, List[str]] = {"session": [], "product": [], "workspace": []}
    tenant = str(getattr(scope, "tenant_id", "") or "")
    service_id = str(getattr(scope, "service_id", "") or "")
    if conversation_id:
        try:
            notes = service.sessions.list(session_memory_key(scope, conversation_id, workspace_id=workspace_id,
                                                              branch_id=branch_id), limit=6)
        except (OSError, sqlite3.Error):
            notes = []
            used["session_unavailable"] = []
        if notes:
            blocks.append("[이 대화에서 기억할 내용] " + " / ".join(f"{n.title}: {n.body[:300]}" for n in notes[-6:]))
            used["session"] = [n.id for n in notes[-6:]]
    try:
        product = service.product.list(tenant, service_id)
    except Exception:  # noqa: BLE001
        product = []
    relevant = sorted(((service._score(query, e), e) for e in product), key=lambda pair: -pair[0])
    picked = [e for score, e in relevant if score > 0][:3]
    if picked:
        blocks.append("[서비스 공통 메모리] " + " / ".join(f"{e.title}: {e.body[:300]}" for e in picked))
        used["product"] = [e.id for e in picked]
    if workspace_id:
        try:
            context = service.memory_context(workspace_id, scope, query)
        except Exception:  # noqa: BLE001 - memory never breaks a turn
            context = {"text": ""}
        if context.get("text"):
            blocks.append(context["text"])
            used["workspace"] = list(context.get("entries") or [])
    return {"text": "\n\n".join(blocks), "used": used}


def _kind_of(rel: str) -> Optional[Tuple[str, str, str]]:
    sub = rel[len(ROOT) + 1:]
    parts = sub.split("/")
    if parts[0] in ("rules", "hooks", "workflows") and len(parts) == 2:
        return parts[0], parts[1].rsplit(".", 1)[0], parts[1]
    if sub == "mcp.json":
        return "mcp", "mcp", "mcp.json"
    return None


_SERVICE: Optional[ProjectCustomizations] = None


def get_project_customizations() -> ProjectCustomizations:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = ProjectCustomizations()
    return _SERVICE


def set_project_customizations(service: Optional[ProjectCustomizations]) -> None:
    global _SERVICE
    _SERVICE = service
