"""WO-R33 WP-02/WP-03: workspace-scoped skills, hooks and rules.

The shared :class:`SkillsEngine` holds the Library only.  A workspace's own skills
(``.agcore/skills``) are layered on top in a **per-workspace** engine, so

* a skill written in workspace A is never discoverable or loadable from workspace B;
* two workspaces may each have a skill with the same name and version without colliding;
* a project skill can never shadow a Library skill (it is reported as a conflict instead);
* the engine is rebuilt whenever the project's skill files change (checksum), so an edit that
  keeps the same version is never served from a stale cache.

Project hooks register trusted handlers wrapped so they only run for events of their own
workspace; project rules join as ``workspace``-layer rules (protected categories still win).
"""
from __future__ import annotations

import hashlib
import json
import threading
from typing import Any, Dict, List, Mapping, Optional, Tuple

from app.library.definitions import validate_item
from app.library.hook_handlers import handler

__all__ = ["ScopedSkillCatalog", "ProjectHookSync", "project_rules", "get_scoped_catalog"]


def _digest(groups: Mapping[str, Mapping[str, str]]) -> str:
    digest = hashlib.sha256()
    for name in sorted(groups):
        for file_name in sorted(groups[name]):
            digest.update(f"{name}/{file_name}\0{groups[name][file_name]}\0".encode("utf-8"))
    return digest.hexdigest()


import logging

logger = logging.getLogger(__name__)


class DegradedSkillCatalogue:
    """CLOSE-03 A2 (U02): the Library skills, explicitly marked as missing this Workspace's skills.

    Behaves like the shared engine for every read, and carries ``catalogue_degraded`` so the catalogue API,
    ``skill.list`` and the model guidance say the Workspace part could not be read (retryable), instead of
    silently presenting the Library list as the complete catalogue."""

    def __init__(self, base: Any, *, source: str, reason: str) -> None:
        self._base = base
        self.catalogue_degraded = {"code": "workspace_catalogue_degraded", "source": source, "reason": reason,
                                   "retryable": True}
        self.project_conflicts: List[Dict[str, Any]] = []
        self.project_skills: List[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


class ScopedSkillCatalog:
    def __init__(self, project: Any) -> None:
        self.project = project
        self._cache: Dict[Tuple[int, str], Tuple[str, Any]] = {}
        self._lock = threading.Lock()

    def engine_for(self, base: Any, workspace_id: Optional[str], scope: Any) -> Any:
        if not workspace_id or base is None:
            return base
        try:
            groups = self.project.skill_files(workspace_id, scope, enabled_only=True)
        except Exception:  # noqa: BLE001 - reported as degraded, never as "this Workspace has no skills"
            logger.warning("workspace_catalogue_degraded workspace=%s", workspace_id, exc_info=True)
            return DegradedSkillCatalogue(base, source="workspace", reason="workspace_skills_unreadable")
        if not groups:
            return base
        checksum = _digest(groups)
        key = (id(base), workspace_id)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[0] == checksum and getattr(cached[1], "_base_generation", None) == _generation(base):
                return cached[1]
        engine = self._build(base, workspace_id, groups)
        with self._lock:
            self._cache[key] = (checksum, engine)
        return engine

    def _build(self, base: Any, workspace_id: str, groups: Mapping[str, Mapping[str, str]]) -> Any:
        from app.workflow.skills import SkillsEngine, library_skill_package

        engine = SkillsEngine(register_builtins=False)
        engine._base_generation = _generation(base)  # type: ignore[attr-defined]
        engine.project_conflicts = []  # type: ignore[attr-defined]
        engine.project_skills = []  # type: ignore[attr-defined]
        library_names = set()
        for package in base.packages():
            engine.register(package, replace=True)
            library_names.add(package.manifest.name)
        for name, files in sorted(groups.items()):
            report = validate_item("skills", name, files)
            if not report.ok:
                engine.project_conflicts.append({"skill": name, "code": "invalid", "errors": report["errors"][:3]})
                continue
            if name in library_names:
                engine.project_conflicts.append({"skill": name, "code": "shadows_library_skill"})
                continue
            package = library_skill_package(files, source=f"workspace:{workspace_id}")
            package.manifest = package.manifest.model_copy(update={"scope": "workspace"})
            engine.register(package, replace=True)
            engine.project_skills.append(name)
        return engine


def _generation(base: Any) -> str:
    """A cheap fingerprint of the shared engine (Library edits rebuild scoped engines too)."""
    return "|".join(sorted(f"{p.manifest.name}@{p.manifest.version}:{p.checksum}" for p in base.packages()))


class ProjectHookSync:
    """Registers each workspace's ``.agcore/hooks`` on the shared registry, workspace-gated."""

    def __init__(self, project: Any) -> None:
        self.project = project
        self._registered: Dict[str, Tuple[str, List[str]]] = {}
        self._lock = threading.Lock()

    def sync(self, hooks: Any, workspace_id: Optional[str], scope: Any) -> List[str]:
        if not workspace_id or hooks is None:
            return []
        from app.workflow.hooks import FailurePolicy, HookDefinition, HookEvent

        from app.library.project import ProjectError

        documents = []
        for item in self.project.items(workspace_id, scope, "hooks"):
            found = self.project.read(workspace_id, scope, item["path"])
            if not found:
                raise ProjectError("project_hook_unavailable", item["path"], status=503)
            documents.append((item["id"], found["text"]))
        checksum = hashlib.sha256(json.dumps(documents, ensure_ascii=False).encode("utf-8")).hexdigest()
        with self._lock:
            current = self._registered.get(workspace_id)
            if current is not None and current[0] == checksum:
                return current[1]
            definitions: Dict[str, HookDefinition] = {}
            for item_id, text in documents:
                report = validate_item("hooks", item_id, {f"{item_id}.json": text})
                if not report.ok:
                    raise ProjectError("project_hook_unavailable", item_id, status=503, errors=report["errors"][:3])
                for hook in json.loads(text).get("hooks", []):
                    if hook.get("enabled") is False:
                        continue
                    for event in hook.get("events") or [hook.get("event")]:
                        hook_id = f"project:{workspace_id}:{hook['hook_id']}@{event}"
                        if hook_id in definitions:
                            raise ProjectError("duplicate_project_hook", hook_id, status=503)
                        definitions[hook_id] = HookDefinition(
                            hook_id=hook_id, event=HookEvent(event),
                            handler=_workspace_gate(workspace_id, handler(hook["handler"])),
                            failure_policy=FailurePolicy(hook.get("failure_policy") or "fail_open"),
                            required_permission=hook.get("required_permission"),
                            priority=int(hook.get("priority", 50)),
                            timeout_seconds=float(hook.get("timeout_seconds", 5)),
                            description=str(hook.get("description") or ""),
                        )
            for hook_id in (current[1] if current else []):
                hooks.unregister(hook_id)
            for definition in definitions.values():
                hooks.register(definition)
            registered = list(definitions)
            self._registered[workspace_id] = (checksum, registered)
            return registered


def _workspace_gate(workspace_id: str, fn: Any) -> Any:
    def gated(payload: Mapping[str, Any]) -> Any:
        target = payload.get("workspace_id")
        if str(target or "") != workspace_id:
            return None
        return fn(payload)

    return gated


def project_rules(project: Any, workspace_id: Optional[str], scope: Any) -> List[Dict[str, Any]]:
    """``.agcore/rules`` read through the workspace manager (every provider, not just folders)."""
    if not workspace_id:
        return []
    from app.workflow.rules import RuleLayer, RuleLoadError, parse_rule_document

    out: List[Dict[str, Any]] = []
    items = project.items(workspace_id, scope, "rules")
    for item in items:
        found = project.read(workspace_id, scope, item["path"])
        if not found:
            raise RuleLoadError(item["path"], "rule_file_unavailable")
        rules = parse_rule_document(found["text"], layer=RuleLayer.WORKSPACE, source=item["path"],
                                    fmt="md" if item["path"].endswith(".md") else "json")
        for rule in rules:
            out.append({"key": rule.key, "value": rule.value, "category": rule.category, "layer": "workspace",
                        "priority": rule.priority, "rule_id": f"project:{workspace_id}:{item['path']}:{rule.rule_id}"})
    return out


_CATALOG: Optional[ScopedSkillCatalog] = None
_HOOKS: Optional[ProjectHookSync] = None


def get_scoped_catalog() -> ScopedSkillCatalog:
    global _CATALOG
    if _CATALOG is None:
        from app.library.project import get_project_customizations

        _CATALOG = ScopedSkillCatalog(get_project_customizations())
    return _CATALOG


def get_project_hooks() -> ProjectHookSync:
    global _HOOKS
    if _HOOKS is None:
        from app.library.project import get_project_customizations

        _HOOKS = ProjectHookSync(get_project_customizations())
    return _HOOKS


def reset_scoped_state() -> None:
    global _CATALOG, _HOOKS
    _CATALOG = None
    _HOOKS = None
