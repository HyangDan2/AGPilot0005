"""WO-R33 WP-01: the AGCore Built-in Library store.

Git is the canonical source.  ``library/`` in the AGCore checkout holds the shipped items and
``library/manifest.json`` their checksums.  A production edit made by the PO is **never**
written into the release directory: it goes to an overlay (``AGCORE_LIBRARY_OVERLAY_DIR``) as
a numbered revision with an author, a note and the Git checksum it was based on, and it only
takes effect after an explicit approval.  The overlay is always reported as drift against Git
(:meth:`LibraryStore.drift`) and can be exported as a bundle to be committed, so production
can never silently diverge from Git.

Revision lifecycle: ``draft`` → ``pending_approval`` → ``published`` (or ``rejected``).
Only one revision per item is published at a time; ``revert`` returns an item to Git.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from app.library.definitions import KINDS, ValidationReport, checksum_files, validate_item

__all__ = ["LibraryStore", "LibraryError", "default_library_root", "default_overlay_dir", "build_manifest"]

_ITEM_ID = re.compile(r"^[a-z0-9][a-z0-9\-_.]{0,63}$")
BUNDLE_FORMAT = "agcore.library-bundle/1"


class LibraryError(RuntimeError):
    def __init__(self, code: str, detail: str = "", *, status: int = 400, **context: Any) -> None:
        self.code = code
        self.status = status
        self.context = context
        super().__init__(f"{code}: {detail}" if detail else code)


def default_library_root() -> Path:
    configured = os.environ.get("AGCORE_LIBRARY_DIR", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "library"


def default_overlay_dir() -> Path:
    configured = os.environ.get("AGCORE_LIBRARY_OVERLAY_DIR", "").strip()
    if configured:
        return Path(configured)
    from app.config import STATE_DIR

    return Path(STATE_DIR) / "library-overlay"


# --------------------------------------------------------------------------------------
# Git tree reading
# --------------------------------------------------------------------------------------
def _read_git_items(root: Path) -> Dict[Tuple[str, str], Dict[str, str]]:
    items: Dict[Tuple[str, str], Dict[str, str]] = {}
    if not root.is_dir():
        return items
    skills = root / "skills"
    if skills.is_dir():
        for folder in sorted(path for path in skills.iterdir() if path.is_dir()):
            files: Dict[str, str] = {}
            for file in sorted(folder.rglob("*")):
                if file.is_file() and file.suffix.lower() in (".md", ".txt", ".json"):
                    files[file.relative_to(folder).as_posix()] = file.read_text(encoding="utf-8")
            if "SKILL.md" in files:
                items[("skills", folder.name)] = files
    for kind, suffixes in (("rules", (".json", ".md")), ("hooks", (".json",)), ("workflows", (".json",)),
                           ("tools", (".json",))):
        folder = root / kind
        if not folder.is_dir():
            continue
        for file in sorted(folder.iterdir()):
            if file.is_file() and file.suffix.lower() in suffixes:
                items[(kind, file.stem)] = {file.name: file.read_text(encoding="utf-8")}
    mcp = root / "mcp.json"
    if mcp.is_file():
        items[("mcp", "mcp")] = {"mcp.json": mcp.read_text(encoding="utf-8")}
    return items


def build_manifest(root: Path, *, version: str = "") -> Dict[str, Any]:
    items = _read_git_items(root)
    entries = []
    for (kind, item_id), files in sorted(items.items()):
        entries.append({"kind": kind, "id": item_id, "files": sorted(files), "checksum": checksum_files(files)})
    return {"schema": "agcore.library-manifest/1", "library_version": version or "1.0.0", "items": entries}


# --------------------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------------------
class LibraryStore:
    def __init__(self, root: Optional[Path] = None, overlay_dir: Optional[Path] = None) -> None:
        self.root = Path(root) if root is not None else default_library_root()
        self.overlay_dir = Path(overlay_dir) if overlay_dir is not None else default_overlay_dir()
        self._lock = threading.RLock()
        self._listeners: List[Callable[[str, str], None]] = []
        self._git = _read_git_items(self.root)
        self.manifest = self._load_manifest()

    # -- infrastructure -----------------------------------------------------------------
    def _load_manifest(self) -> Dict[str, Any]:
        path = self.root / "manifest.json"
        if not path.is_file():
            return {"items": []}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {"items": [], "error": "manifest_unreadable"}

    def on_change(self, listener: Callable[[str, str], None]) -> None:
        self._listeners.append(listener)

    def _notify(self, kind: str, item_id: str) -> None:
        for listener in list(self._listeners):
            listener(kind, item_id)

    def _state_path(self) -> Path:
        return self.overlay_dir / "state.json"

    def _state(self) -> Dict[str, Any]:
        path = self._state_path()
        if not path.is_file():
            return {"items": {}, "audit": []}
        return json.loads(path.read_text(encoding="utf-8"))

    def _save_state(self, state: Mapping[str, Any]) -> None:
        self.overlay_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self._state_path())

    def _revision_dir(self, kind: str, item_id: str) -> Path:
        return self.overlay_dir / "revisions" / kind / item_id

    def _read_revision(self, kind: str, item_id: str, revision: int) -> Dict[str, Any]:
        path = self._revision_dir(kind, item_id) / f"{int(revision):05d}.json"
        if not path.is_file():
            raise LibraryError("revision_not_found", f"{kind}/{item_id}@{revision}", status=404)
        return json.loads(path.read_text(encoding="utf-8"))

    def _write_revision(self, kind: str, item_id: str, record: Mapping[str, Any]) -> None:
        folder = self._revision_dir(kind, item_id)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{int(record['revision']):05d}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _key(kind: str, item_id: str) -> str:
        return f"{kind}/{item_id}"

    def _check(self, kind: str, item_id: str) -> None:
        if kind not in KINDS:
            raise LibraryError("unknown_kind", kind, status=404)
        if not _ITEM_ID.match(item_id or ""):
            raise LibraryError("invalid_item_id", item_id)

    def _audit(self, state: Dict[str, Any], action: str, kind: str, item_id: str, actor: str, **extra: Any) -> None:
        state.setdefault("audit", []).append({"at": time.time(), "action": action, "item": self._key(kind, item_id),
                                              "actor": actor, **extra})
        state["audit"] = state["audit"][-500:]

    # -- reading ------------------------------------------------------------------------
    def git_files(self, kind: str, item_id: str) -> Optional[Dict[str, str]]:
        files = self._git.get((kind, item_id))
        return dict(files) if files is not None else None

    def effective_files(self, kind: str, item_id: str) -> Optional[Dict[str, str]]:
        from app.library.learning_s05 import PREFIX

        if item_id.startswith(PREFIX):
            return None
        entry = self._state()["items"].get(self._key(kind, item_id)) or {}
        published = entry.get("published")
        if published:
            return dict(self._read_revision(kind, item_id, published)["files"])
        return self.git_files(kind, item_id)

    def is_enabled(self, kind: str, item_id: str) -> bool:
        entry = self._state()["items"].get(self._key(kind, item_id)) or {}
        return entry.get("enabled", True)

    def item_ids(self, kind: str) -> List[str]:
        ids = {item_id for (item_kind, item_id) in self._git if item_kind == kind}
        for key, entry in self._state()["items"].items():
            item_kind, _, item_id = key.partition("/")
            if item_kind == kind and entry.get("published"):
                ids.add(item_id)
        return sorted(ids)

    def effective_items(self, kind: str, *, enabled_only: bool = True) -> List[Tuple[str, Dict[str, str]]]:
        out = []
        for item_id in self.item_ids(kind):
            if enabled_only and not self.is_enabled(kind, item_id):
                continue
            files = self.effective_files(kind, item_id)
            if files:
                out.append((item_id, files))
        return out

    def describe(self, kind: str, item_id: str) -> Dict[str, Any]:
        self._check(kind, item_id)
        entry = self._state()["items"].get(self._key(kind, item_id)) or {}
        git = self.git_files(kind, item_id)
        files = self.effective_files(kind, item_id)
        drafts = [self._revision_summary(kind, item_id, number) for number in entry.get("revisions", [])]
        if files is None and not drafts:
            raise LibraryError("item_not_found", self._key(kind, item_id), status=404)
        report = validate_item(kind, item_id, files) if files else ValidationReport(errors=[], warnings=[], info={})
        return {
            "kind": kind, "id": item_id,
            "source": "overlay" if entry.get("published") else ("git" if git is not None else "draft_only"),
            "enabled": entry.get("enabled", True),
            "protected": self._is_protected(kind, files),
            "files": files or {},
            "checksum": checksum_files(files) if files else None,
            "git_checksum": checksum_files(git) if git is not None else None,
            "published_revision": entry.get("published"),
            "revisions": drafts,
            "drift": self._drift_status(kind, item_id, entry),
            "info": report.get("info", {}),
        }

    def _revision_summary(self, kind: str, item_id: str, number: int) -> Dict[str, Any]:
        record = self._read_revision(kind, item_id, number)
        return {key: record.get(key) for key in ("revision", "status", "author", "note", "created_at", "checksum",
                                                  "base_checksum", "approved_by", "approved_at", "rejected_by")}

    def _is_protected(self, kind: str, files: Optional[Mapping[str, str]]) -> bool:
        if kind != "hooks" or not files:
            return False
        try:
            payload = json.loads(next(iter(files.values())))
        except json.JSONDecodeError:
            return False
        return any(hook.get("protected") for hook in payload.get("hooks", []) if isinstance(hook, Mapping))

    def list_items(self, kind: Optional[str] = None) -> List[Dict[str, Any]]:
        state = self._state()["items"]
        kinds = [kind] if kind else list(KINDS)
        out = []
        for item_kind in kinds:
            ids = set(self.item_ids(item_kind))
            ids |= {key.partition("/")[2] for key in state if key.partition("/")[0] == item_kind}
            for item_id in sorted(ids):
                entry = state.get(self._key(item_kind, item_id)) or {}
                files = self.effective_files(item_kind, item_id)
                pending = [n for n in entry.get("revisions", [])
                           if self._read_revision(item_kind, item_id, n).get("status") == "pending_approval"]
                out.append({
                    "kind": item_kind, "id": item_id,
                    "source": "overlay" if entry.get("published") else ("git" if (item_kind, item_id) in self._git else "draft_only"),
                    "enabled": entry.get("enabled", True),
                    "protected": self._is_protected(item_kind, files),
                    "checksum": checksum_files(files) if files else None,
                    "summary": _summary_line(item_kind, files),
                    "pending_approval": pending,
                    "drift": self._drift_status(item_kind, item_id, entry),
                })
        return out

    def search(self, query: str) -> List[Dict[str, Any]]:
        needle = (query or "").strip().lower()
        if not needle:
            return self.list_items()
        hits = []
        for item in self.list_items():
            files = self.effective_files(item["kind"], item["id"]) or {}
            if needle in item["id"].lower() or any(needle in text.lower() for text in files.values()):
                hits.append(item)
        return hits

    # -- drift / integrity --------------------------------------------------------------
    def _drift_status(self, kind: str, item_id: str, entry: Mapping[str, Any]) -> str:
        published = entry.get("published")
        git = self.git_files(kind, item_id)
        if not published:
            return "in_sync" if entry.get("enabled", True) else "disabled_in_production"
        record = self._read_revision(kind, item_id, published)
        git_checksum = checksum_files(git) if git is not None else None
        if record.get("checksum") == git_checksum:
            return "in_sync"
        if record.get("base_checksum") != git_checksum:
            return "conflict_git_changed"
        return "production_ahead_of_git"

    def drift(self) -> Dict[str, Any]:
        items = [item for item in self.list_items() if item["drift"] != "in_sync"]
        integrity = self.verify_manifest()
        return {"in_sync": not items and integrity["ok"], "items": items, "manifest": integrity}

    def verify_manifest(self) -> Dict[str, Any]:
        expected = {(entry["kind"], entry["id"]): entry["checksum"] for entry in self.manifest.get("items", [])}
        actual = {key: checksum_files(files) for key, files in self._git.items()}
        mismatched = sorted(f"{k}/{i}" for (k, i), value in actual.items() if expected.get((k, i)) != value)
        missing = sorted(f"{k}/{i}" for (k, i) in expected if (k, i) not in actual)
        return {"ok": not mismatched and not missing, "mismatched": mismatched, "missing": missing,
                "library_version": self.manifest.get("library_version")}

    # -- editing ------------------------------------------------------------------------
    def validate(self, kind: str, item_id: str, files: Mapping[str, str],
                 *, known_capabilities: Optional[Iterable[str]] = None) -> ValidationReport:
        self._check(kind, item_id)
        return validate_item(kind, item_id, files, known_capabilities=known_capabilities)

    def save_draft(self, kind: str, item_id: str, files: Mapping[str, str], *, author: str, note: str = "",
                   expected_checksum: Optional[str] = None,
                   known_capabilities: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        self._check(kind, item_id)
        files = {str(name): str(text) for name, text in dict(files).items()}
        report = self.validate(kind, item_id, files, known_capabilities=known_capabilities)
        if not report.ok:
            raise LibraryError("validation_failed", "; ".join(report["errors"][:5]), status=422, report=dict(report))
        with self._lock:
            current = self.effective_files(kind, item_id)
            current_checksum = checksum_files(current) if current else None
            if expected_checksum is not None and expected_checksum != current_checksum:
                raise LibraryError("edit_conflict", "the item changed since it was opened", status=409,
                                   current_checksum=current_checksum)
            state = self._state()
            entry = state["items"].setdefault(self._key(kind, item_id), {"enabled": True, "revisions": []})
            number = max(entry["revisions"], default=0) + 1
            git = self.git_files(kind, item_id)
            record = {"revision": number, "status": "draft", "author": author, "note": note[:500],
                      "created_at": time.time(), "files": files, "checksum": checksum_files(files),
                      "base_checksum": checksum_files(git) if git is not None else None,
                      "parent_checksum": current_checksum, "validation": dict(report)}
            self._write_revision(kind, item_id, record)
            entry["revisions"].append(number)
            self._audit(state, "save_draft", kind, item_id, author, revision=number)
            self._save_state(state)
        return {k: v for k, v in record.items() if k != "files"}

    def _transition(self, kind: str, item_id: str, revision: int, *, actor: str, frm: Tuple[str, ...], to: str,
                    **extra: Any) -> Dict[str, Any]:
        self._check(kind, item_id)
        with self._lock:
            state = self._state()
            entry = state["items"].get(self._key(kind, item_id))
            if not entry or revision not in entry.get("revisions", []):
                raise LibraryError("revision_not_found", f"{kind}/{item_id}@{revision}", status=404)
            record = self._read_revision(kind, item_id, revision)
            if record["status"] not in frm:
                raise LibraryError("invalid_transition", f"{record['status']} -> {to}", status=409)
            record["status"] = to
            record.update(extra)
            if to == "published":
                report = validate_item(kind, item_id, record["files"])
                if not report.ok:
                    raise LibraryError("validation_failed", "; ".join(report["errors"][:5]), status=422)
                previous = entry.get("published")
                if previous and previous != revision:
                    old = self._read_revision(kind, item_id, previous)
                    old["status"] = "superseded"
                    self._write_revision(kind, item_id, old)
                entry["published"] = revision
            self._write_revision(kind, item_id, record)
            self._audit(state, to, kind, item_id, actor, revision=revision)
            self._save_state(state)
        if to == "published":
            self._notify(kind, item_id)
        return {k: v for k, v in record.items() if k != "files"}

    def submit(self, kind: str, item_id: str, revision: int, *, actor: str) -> Dict[str, Any]:
        return self._transition(kind, item_id, revision, actor=actor, frm=("draft",), to="pending_approval",
                                submitted_by=actor, submitted_at=time.time())

    def approve(self, kind: str, item_id: str, revision: int, *, actor: str) -> Dict[str, Any]:
        from app.library.learning_s05 import PREFIX

        if item_id.startswith(PREFIX):
            raise LibraryError("learning_workspace_required", item_id, status=409)
        return self._transition(kind, item_id, revision, actor=actor, frm=("pending_approval",), to="published",
                                approved_by=actor, approved_at=time.time())

    def reject(self, kind: str, item_id: str, revision: int, *, actor: str, reason: str = "") -> Dict[str, Any]:
        return self._transition(kind, item_id, revision, actor=actor, frm=("draft", "pending_approval"), to="rejected",
                                rejected_by=actor, rejected_reason=reason[:300])

    def revert_to_git(self, kind: str, item_id: str, *, actor: str) -> Dict[str, Any]:
        self._check(kind, item_id)
        with self._lock:
            state = self._state()
            entry = state["items"].get(self._key(kind, item_id))
            if not entry or not entry.get("published"):
                raise LibraryError("nothing_to_revert", self._key(kind, item_id), status=409)
            record = self._read_revision(kind, item_id, entry["published"])
            record["status"] = "reverted"
            self._write_revision(kind, item_id, record)
            entry["published"] = None
            self._audit(state, "revert_to_git", kind, item_id, actor)
            self._save_state(state)
        self._notify(kind, item_id)
        return self.describe(kind, item_id) if self.git_files(kind, item_id) is not None else {"kind": kind, "id": item_id, "source": "removed"}

    def set_enabled(self, kind: str, item_id: str, enabled: bool, *, actor: str) -> Dict[str, Any]:
        self._check(kind, item_id)
        files = self.effective_files(kind, item_id)
        if files is None:
            raise LibraryError("item_not_found", self._key(kind, item_id), status=404)
        if not enabled and self._is_protected(kind, files):
            raise LibraryError("protected_item_cannot_be_disabled", self._key(kind, item_id), status=403)
        with self._lock:
            state = self._state()
            entry = state["items"].setdefault(self._key(kind, item_id), {"enabled": True, "revisions": []})
            entry["enabled"] = bool(enabled)
            self._audit(state, "enable" if enabled else "disable", kind, item_id, actor)
            self._save_state(state)
        self._notify(kind, item_id)
        return {"kind": kind, "id": item_id, "enabled": bool(enabled)}

    # -- diff / export / import ---------------------------------------------------------
    def _files_for(self, kind: str, item_id: str, ref: str) -> Dict[str, str]:
        if ref == "git":
            return self.git_files(kind, item_id) or {}
        if ref == "effective":
            return self.effective_files(kind, item_id) or {}
        return dict(self._read_revision(kind, item_id, int(ref))["files"])

    def diff(self, kind: str, item_id: str, *, base: str = "git", target: str = "effective") -> Dict[str, Any]:
        self._check(kind, item_id)
        left = self._files_for(kind, item_id, base)
        right = self._files_for(kind, item_id, target)
        chunks = []
        for name in sorted(set(left) | set(right)):
            lines = list(difflib.unified_diff(
                (left.get(name) or "").splitlines(keepends=True), (right.get(name) or "").splitlines(keepends=True),
                fromfile=f"{base}/{name}", tofile=f"{target}/{name}",
            ))
            if lines:
                chunks.append("".join(lines))
        return {"kind": kind, "id": item_id, "base": base, "target": target, "changed": bool(chunks), "diff": "\n".join(chunks)}

    def export_bundle(self, *, only_overlay: bool = True) -> Dict[str, Any]:
        items = []
        for item in self.list_items():
            if only_overlay and item["source"] != "overlay" and item["enabled"]:
                continue
            files = self.effective_files(item["kind"], item["id"]) or {}
            git = self.git_files(item["kind"], item["id"])
            items.append({"kind": item["kind"], "id": item["id"], "enabled": item["enabled"], "files": files,
                          "checksum": checksum_files(files) if files else None,
                          "base_checksum": checksum_files(git) if git is not None else None})
        return {"format": BUNDLE_FORMAT, "exported_at": time.time(),
                "library_version": self.manifest.get("library_version"), "items": items}

    def import_bundle(self, bundle: Mapping[str, Any], *, author: str) -> Dict[str, Any]:
        """Import as drafts only — an imported bundle never publishes anything by itself."""
        if bundle.get("format") != BUNDLE_FORMAT:
            raise LibraryError("unsupported_bundle_format", str(bundle.get("format")), status=422)
        created, failed = [], []
        for item in bundle.get("items") or []:
            kind, item_id = str(item.get("kind")), str(item.get("id"))
            try:
                record = self.save_draft(kind, item_id, item.get("files") or {}, author=author, note="imported bundle")
                created.append({"kind": kind, "id": item_id, "revision": record["revision"]})
            except LibraryError as exc:
                failed.append({"kind": kind, "id": item_id, "code": exc.code, "detail": str(exc)[:300]})
        return {"created": created, "failed": failed}

    def audit(self, limit: int = 100) -> List[Dict[str, Any]]:
        return self._state().get("audit", [])[-limit:]


def _summary_line(kind: str, files: Optional[Mapping[str, str]]) -> str:
    if not files:
        return ""
    try:
        if kind == "skills":
            from app.workflow.skills import parse_skill_markdown

            manifest = parse_skill_markdown(files["SKILL.md"]).manifest
            return f"{manifest.description} (v{manifest.version})"
        payload = json.loads(next(iter(files.values())))
        if isinstance(payload, Mapping):
            if kind == "workflows":
                return f"{payload.get('name')} — {payload.get('description', '')}"
            if kind == "hooks":
                return ", ".join(str(hook.get("hook_id")) for hook in payload.get("hooks", []))
            if kind == "rules":
                return ", ".join(str(rule.get("key")) for rule in payload.get("rules", [])[:6])
            if kind == "mcp":
                return f"{len(payload.get('servers', []))} servers"
            return str(payload.get("description", ""))
    except Exception:  # noqa: BLE001 - a summary must never break a listing
        return ""
    return ""
