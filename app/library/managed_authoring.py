"""WO-B01-S05-UAT-HF02 (WP-1) · Managed Authoring Tools on Existing ProjectCustomizations.

Preserves `ensure_agent_writable_path()` blocking raw `.agcore/**` writes while
exposing governed, schema-validated authoring capabilities through UnifiedToolRegistry:
- `project.memory_save`        -> Workspace Memory create/update (secret-scanned, scoped)
- `project.skill_draft_save`   -> Skill Draft create/update (ALWAYS draft=True, inactive)
- `project.workflow_draft_save`-> Workflow Draft create/update (ALWAYS draft=True, inactive)

All tools declare `permission="write"` and `side_effect="write"`, so read-only
delegated subagents are automatically denied and existing Approval + Effect Ledger apply.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from app.core.auth import current_execution_scope
from app.library.project import ProjectError, get_project_customizations
from app.workflow.omni_tools import OmniToolError


def _require_scope() -> Any:
    scope = current_execution_scope.get()
    if scope is None or not getattr(scope, "authenticated", False):
        raise OmniToolError("authentication_required", "Authenticated caller scope is required.", retryable=False)
    return scope


def _map_project_error(exc: ProjectError) -> OmniToolError:
    return OmniToolError(exc.code, str(exc), retryable=False, context=getattr(exc, "context", {}))


def project_memory_save(
    workspace_id: str,
    title: str,
    body: str,
    category: str = "decisions",
    entry_id: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Create or update a Workspace Memory entry via ProjectCustomizations (secret-scanned)."""
    scope = _require_scope()
    project = get_project_customizations()
    try:
        if entry_id:
            result = project.update_memory(
                workspace_id, scope, entry_id, title=title, body=body, category=category,
            )
        else:
            result = project.add_memory(
                workspace_id, scope, category=category, title=title, body=body,
                source="agent_managed_authoring", verified=False, force=force,
            )
        # Read-back verification (§5.4)
        entries = project.memory_entries(workspace_id, scope)
        saved_id = (result.get("entry") or {}).get("id") or entry_id
        persisted = any(e.get("id") == saved_id for e in entries) if saved_id else True
        return {"saved": persisted, "kind": "memory", **result}
    except ProjectError as exc:
        raise _map_project_error(exc) from exc


def project_skill_draft_save(
    workspace_id: str,
    skill_id: str,
    text: str,
    expected_content_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """Create or update a Workspace Skill Draft (ALWAYS draft=True; activation requires user approval)."""
    scope = _require_scope()
    project = get_project_customizations()
    try:
        saved = project.save_item(
            workspace_id, scope, "skills", skill_id, text,
            draft=True, expected_content_hash=expected_content_hash,
        )
        # Read-back verification (§5.4)
        rel = project.item_path("skills", skill_id)
        readback = project.read(workspace_id, scope, rel)
        return {
            "saved": readback is not None,
            "kind": "skills",
            "item_id": skill_id,
            "draft": True,
            "active": False,
            "content_hash": saved.get("content_hash"),
            "path": rel,
            "validation": saved.get("validation"),
        }
    except ProjectError as exc:
        raise _map_project_error(exc) from exc


def project_workflow_draft_save(
    workspace_id: str,
    workflow_id: str,
    definition: Any,
    expected_content_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """Create or update a Workspace Workflow Draft (ALWAYS draft=True; activation requires user approval)."""
    scope = _require_scope()
    project = get_project_customizations()
    if isinstance(definition, dict):
        # Strip any caller-supplied activation bypass fields (§5.4)
        clean_def = {k: v for k, v in definition.items() if k not in {"enabled", "active", "auto_activate"}}
        text = json.dumps(clean_def, ensure_ascii=False, indent=2)
    elif isinstance(definition, str):
        text = definition
    else:
        raise OmniToolError("invalid_arguments", "definition must be a JSON object or string.", retryable=False)
    try:
        saved = project.save_item(
            workspace_id, scope, "workflows", workflow_id, text,
            draft=True, expected_content_hash=expected_content_hash,
        )
        rel = project.item_path("workflows", workflow_id)
        readback = project.read(workspace_id, scope, rel)
        return {
            "saved": readback is not None,
            "kind": "workflows",
            "item_id": workflow_id,
            "draft": True,
            "active": False,
            "content_hash": saved.get("content_hash"),
            "path": rel,
            "validation": saved.get("validation"),
        }
    except ProjectError as exc:
        raise _map_project_error(exc) from exc


MANAGED_AUTHORING_TOOL_NAMES = (
    "project.memory_save",
    "project.skill_draft_save",
    "project.workflow_draft_save",
)
