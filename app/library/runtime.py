"""WO-R33 WP-01: apply the effective Library to the running engines.

The Library is read at stack construction and again on every published change
(:meth:`LibraryStore.on_change`), so an approved edit takes effect without a restart and a
disabled item is withdrawn — the Customizations UI confirms this by reading
:func:`runtime_status` back, never by trusting its own save.

* skills    → :class:`SkillsEngine` (``replace=True``: same-version edits drop stale caches)
* hooks     → :class:`HookRegistry` with trusted handlers only
* rules     → ``system``-layer rules added to every rules engine the runtime builds
* workflows / tools / mcp → served from the store by the Library and workflow APIs
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from app.library.definitions import checksum_files, validate_item
from app.library.hook_handlers import handler
from app.library.store import LibraryStore

__all__ = ["LibraryRuntime", "get_library_store", "set_library_store"]

logger = logging.getLogger("agcore.library")
_STORE: Optional[LibraryStore] = None


def get_library_store() -> LibraryStore:
    global _STORE
    if _STORE is None:
        _STORE = LibraryStore()
    return _STORE


def set_library_store(store: Optional[LibraryStore]) -> None:
    global _STORE
    _STORE = store


class LibraryRuntime:
    """Keeps one workflow stack's engines in step with the effective Library."""

    def __init__(self, store: LibraryStore, *, skills: Any = None, hooks: Any = None) -> None:
        self.store = store
        self.skills = skills
        self.hooks = hooks
        self.rules: List[Dict[str, Any]] = []
        self.applied: Dict[str, Dict[str, str]] = {"skills": {}, "hooks": {}, "rules": {}}
        self.rejected: List[Dict[str, str]] = []
        self._hook_ids: List[str] = []
        self.refresh()
        store.on_change(lambda kind, item_id: self.refresh())

    # -- application --------------------------------------------------------------------
    def refresh(self) -> Dict[str, Any]:
        self.rejected = []
        if self.skills is not None:
            self._apply_skills()
        if self.hooks is not None:
            self._apply_hooks()
        self._apply_rules()
        return self.status()

    def _valid(self, kind: str, item_id: str, files: Dict[str, str]) -> bool:
        report = validate_item(kind, item_id, files)
        if not report.ok:
            self.rejected.append({"kind": kind, "id": item_id, "errors": "; ".join(report["errors"][:3])})
            logger.warning("library item rejected %s/%s: %s", kind, item_id, report["errors"][:3])
        return report.ok

    def _apply_skills(self) -> None:
        from app.workflow.skills import library_skill_package

        wanted = {}
        for item_id, files in self.store.effective_items("skills"):
            if self._valid("skills", item_id, files):
                wanted[item_id] = files
        for item_id in list(self.applied["skills"]):
            if item_id not in wanted:
                self.skills.unregister(item_id)
                self.applied["skills"].pop(item_id, None)
        for item_id, files in wanted.items():
            checksum = checksum_files(files)
            if self.applied["skills"].get(item_id) == checksum:
                continue
            source = "builtin" if files == self.store.git_files("skills", item_id) else "library"
            package = library_skill_package(files, source=source)
            # A new version leaves older versions registered (pinning still works); a same-version
            # edit replaces the package and invalidates its cache.
            self.skills.register(package, replace=True)
            self.applied["skills"][item_id] = checksum

    def _apply_hooks(self) -> None:
        from app.workflow.hooks import FailurePolicy, HookDefinition, HookEvent

        for hook_id in self._hook_ids:
            self.hooks.unregister(hook_id)
        self._hook_ids = []
        self.applied["hooks"] = {}
        for item_id, files in self.store.effective_items("hooks", enabled_only=False):
            if not self._valid("hooks", item_id, files):
                continue
            item_enabled = self.store.is_enabled("hooks", item_id)
            payload = json.loads(next(iter(files.values())))
            for hook in payload.get("hooks", []):
                if not item_enabled and not hook.get("protected"):
                    continue
                if hook.get("enabled") is False and not hook.get("protected"):
                    continue
                events = hook.get("events") or [hook.get("event")]
                for event in events:
                    registered_id = f"library:{hook['hook_id']}@{event}"
                    definition = HookDefinition(
                        hook_id=registered_id,
                        event=HookEvent(event),
                        handler=handler(hook["handler"]),
                        failure_policy=FailurePolicy(hook.get("failure_policy") or "fail_open"),
                        required_permission=hook.get("required_permission"),
                        priority=int(hook.get("priority", 100)),
                        timeout_seconds=float(hook.get("timeout_seconds", 5)),
                        description=str(hook.get("description") or ""),
                    )
                    if registered_id in self.hooks:
                        self.hooks.unregister(registered_id)
                    self.hooks.register(definition)
                    self._hook_ids.append(registered_id)
            self.applied["hooks"][item_id] = checksum_files(files)

    def _apply_rules(self) -> None:
        from app.workflow.rules import RuleLayer, RuleLoadError, parse_rule_document

        rules: List[Dict[str, Any]] = []
        self.applied["rules"] = {}
        for item_id, files in self.store.effective_items("rules"):
            if not self._valid("rules", item_id, files):
                continue
            name, text = next(iter(files.items()))
            try:
                parsed = parse_rule_document(text, layer=RuleLayer.SYSTEM, source=f"library/{name}",
                                             fmt="md" if name.endswith(".md") else "json")
            except (RuleLoadError, ValueError) as exc:
                self.rejected.append({"kind": "rules", "id": item_id, "errors": str(exc)[:200]})
                continue
            for index, rule in enumerate(parsed):
                rules.append({"key": rule.key, "value": rule.value, "category": rule.category,
                              "priority": rule.priority, "rule_id": f"library:{item_id}:{rule.key}:{index}"})
            self.applied["rules"][item_id] = checksum_files(files)
        self.rules = rules

    # -- consumers ----------------------------------------------------------------------
    def add_rules_to(self, engine: Any) -> None:
        from app.workflow.rules import RuleLayer

        for rule in self.rules:
            try:
                engine.add(RuleLayer.SYSTEM, rule["key"], rule["value"], category=rule["category"],
                           rule_id=rule["rule_id"], priority=rule["priority"])
            except ValueError:
                continue

    def rule_value(self, key: str, default: Any = None) -> Any:
        for rule in self.rules:
            if rule["key"] == key:
                return rule["value"]
        return default

    def status(self) -> Dict[str, Any]:
        return {
            "applied": {kind: dict(items) for kind, items in self.applied.items()},
            "hooks_registered": list(self._hook_ids),
            "rules": [{"key": rule["key"], "value": rule["value"]} for rule in self.rules],
            "rejected": list(self.rejected),
        }
