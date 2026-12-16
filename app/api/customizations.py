"""WO-R33 WP-02/WP-04: project customisation + memory API.

Base ``/api/v1/projects/{workspace_id}/customizations`` (workspace-scoped: the caller must be
able to open the workspace) plus ``/api/v1/memory/session`` and ``/api/v1/memory/product``.

Every write answers with ``runtime``: what the running engines now hold for that workspace
(registered project skills, conflicts, hooks, effective rules, workflow validation), so the
UI confirms an edit by reading the runtime back — never by trusting its own save.
"""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.core.auth import ExecutionScope, require_admin_caller, require_authenticated_caller
from app.library.project import (
    MEMORY_CATEGORIES,
    MemoryEntry,
    ProjectError,
    _now,
    get_project_customizations,
    is_authoring_state_path,
)

router = APIRouter(tags=["customizations"])


# CLOSE-03 A1 (U01): every handler here does synchronous SQLite/.agcore work and awaits nothing, so they are
# plain ``def`` handlers (FastAPI runs them in the thread pool) instead of blocking the event loop.
def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, ProjectError):
        return HTTPException(status_code=exc.status, detail={"code": exc.code, "message": str(exc), "retryable": False,
                                                             "context": exc.context})
    from app.workspace.manager import WorkspaceFailure

    if isinstance(exc, WorkspaceFailure):
        return HTTPException(status_code=exc.status_code, detail={"code": exc.error.code.value, "message": exc.error.message,
                                                                  "retryable": False, "context": {}})
    raise exc


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - mapped or re-raised by _http
        raise _http(exc) from exc


def runtime_view(workspace_id: str, scope: ExecutionScope) -> Dict[str, Any]:
    """What the runtime holds for this workspace right now (read back after every change)."""
    from app.workflow.omni import get_omni_bridge
    from app.library.scoped import get_project_hooks, get_scoped_catalog, project_rules

    project = get_project_customizations()
    bridge = get_omni_bridge(create=True)
    engine = get_scoped_catalog().engine_for(bridge.skills if bridge is not None else None, workspace_id, scope)
    project_skills = list(getattr(engine, "project_skills", []))
    hooks = get_project_hooks().sync(bridge.hooks if bridge is not None else None, workspace_id, scope)
    rules = project_rules(project, workspace_id, scope)
    effective: Dict[str, Any] = {}
    conflicts: List[Dict[str, Any]] = []
    try:
        effective = bridge.resolve_rules(extra_rules=rules) if bridge is not None else {}
    except Exception as exc:  # noqa: BLE001
        conflicts = [{"error": str(exc)[:200]}]
    from app.api.workflows_library import project_workflows

    workflows = project_workflows(workspace_id, scope)
    return {
        "skills": {"registered": project_skills, "conflicts": list(getattr(engine, "project_conflicts", []))},
        "hooks": {"registered": hooks},
        "rules": {"project": [{"key": rule["key"], "value": rule["value"]} for rule in rules],
                  "effective": effective, "conflicts": conflicts},
        "workflows": [{"id": item["id"], "valid": not item["validation"]["errors"],
                       "errors": item["validation"]["errors"][:3]} for item in workflows],
    }


class FileBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    text: str
    expected_content_hash: Optional[str] = None


class ItemBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    expected_content_hash: Optional[str] = None
    file_name: Optional[str] = None
    draft: bool = False


class ActivationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    expected_content_hash: str = Field(min_length=1, max_length=80)


class RollbackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1)
    expected_content_hash: str = Field(min_length=1, max_length=80)


class MemoryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str = "decisions"
    title: str
    body: str
    verified: bool = False
    force: bool = False
    source: str = "user"


class MemoryPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = None
    body: Optional[str] = None
    verified: Optional[bool] = None
    category: Optional[str] = None


class ImportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle: Dict[str, Any]
    overwrite: bool = False


BASE = "/projects/{workspace_id}/customizations"


@router.get(BASE)
def overview(workspace_id: str, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return _call(get_project_customizations().overview, workspace_id, scope)


@router.post(BASE + "/init")
def initialize(workspace_id: str, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return _call(get_project_customizations().initialize, workspace_id, scope)


@router.get(BASE + "/runtime")
def runtime(workspace_id: str, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return _call(runtime_view, workspace_id, scope)


@router.get(BASE + "/file")
def read_file(workspace_id: str, path: str = Query(...), revision: Optional[int] = Query(default=None),
                    scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    found = _call(get_project_customizations().read, workspace_id, scope, path, revision=revision)
    if found is None:
        raise HTTPException(404, detail={"code": "not_found", "message": path, "retryable": False, "context": {}})
    return found


@router.put(BASE + "/file")
def write_file(workspace_id: str, body: FileBody,
                     scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    from app.library.definitions import validate_item
    from app.library.project import _kind_of

    project = get_project_customizations()
    if is_authoring_state_path(body.path):
        raise HTTPException(403, detail={"code": "authoring_state_managed"})
    kind_item = _kind_of(body.path)
    if kind_item is not None:
        report = validate_item(kind_item[0], kind_item[1], {kind_item[2]: body.text})
        if not report.ok:
            raise HTTPException(422, detail={"code": "validation_failed", "message": "; ".join(report["errors"][:5]),
                                             "retryable": False, "context": {"report": dict(report)}})
    if body.path.endswith("/SKILL.md") and body.path.startswith(".agcore/skills/"):
        item_id = body.path.split("/")[2]
        result = _call(project.save_item, workspace_id, scope, "skills", item_id, body.text,
                       expected_content_hash=body.expected_content_hash)
    else:
        result = _call(project.write, workspace_id, scope, body.path, body.text,
                       expected_content_hash=body.expected_content_hash)
    return {**result, "runtime": _call(runtime_view, workspace_id, scope)}


@router.delete(BASE + "/file")
def delete_file(workspace_id: str, path: str = Query(...),
                      scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    if is_authoring_state_path(path):
        raise HTTPException(403, detail={"code": "authoring_state_managed"})
    result = _call(get_project_customizations().delete, workspace_id, scope, path)
    return {**result, "runtime": _call(runtime_view, workspace_id, scope)}


@router.get(BASE + "/history")
def history(workspace_id: str, path: str = Query(...),
                  scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return {"path": path, "revisions": _call(get_project_customizations().history, workspace_id, scope, path)}


@router.get(BASE + "/diff")
def diff(workspace_id: str, path: str = Query(...), base: int = Query(...), target: Optional[int] = Query(default=None),
               scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return _call(get_project_customizations().diff, workspace_id, scope, path, base, target)


@router.get(BASE + "/items/{kind}")
def items(workspace_id: str, kind: str, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    project = get_project_customizations()
    records = _call(project.items, workspace_id, scope, kind)
    if kind == "skills":
        registered = set(_call(runtime_view, workspace_id, scope)["skills"]["registered"])
        records = [{**item, "enabled": item["id"] in registered} for item in records]
    if kind == "workflows":
        from app.api.workflows_library import project_workflows

        active = {item["id"] for item in _call(project_workflows, workspace_id, scope) if not item["validation"]["errors"]}
        records = [{**item, "enabled": item["id"] in active} for item in records]
    return {"kind": kind, "items": records}


@router.put(BASE + "/items/{kind}/{item_id}")
def save_item(workspace_id: str, kind: str, item_id: str, body: ItemBody,
                    scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    from app.api.library import known_capabilities

    result = _call(get_project_customizations().save_item, workspace_id, scope, kind, item_id, body.text,
                   expected_content_hash=body.expected_content_hash, known_capabilities=known_capabilities(),
                   file_name=body.file_name, draft=body.draft)
    return {**result, "runtime": _call(runtime_view, workspace_id, scope)}


@router.post(BASE + "/items/{kind}/{item_id}/preview")
def preview_item(workspace_id: str, kind: str, item_id: str, body: ItemBody,
                       scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    from app.api.library import known_capabilities

    return _call(get_project_customizations().preview_item, workspace_id, scope, kind, item_id, body.text,
                 known_capabilities=known_capabilities(), file_name=body.file_name)


def _require_user(scope: ExecutionScope) -> None:
    from app.workflow.safety import classify_principal

    if classify_principal(scope) != "user":
        raise HTTPException(403, detail={"code": "human_author_required"})


@router.post(BASE + "/items/{kind}/{item_id}/activation")
def activate_item(workspace_id: str, kind: str, item_id: str, body: ActivationBody,
                        scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    _require_user(scope)
    result = _call(get_project_customizations().set_item_enabled, workspace_id, scope, kind, item_id,
                   enabled=body.enabled, expected_content_hash=body.expected_content_hash)
    return {**result, "runtime": _call(runtime_view, workspace_id, scope)}


@router.post(BASE + "/items/{kind}/{item_id}/rollback")
def restore_item(workspace_id: str, kind: str, item_id: str, body: RollbackBody,
                       scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    from app.api.library import known_capabilities

    _require_user(scope)
    result = _call(get_project_customizations().restore_item, workspace_id, scope, kind, item_id,
                   revision=body.revision, expected_content_hash=body.expected_content_hash,
                   known_capabilities=known_capabilities())
    return {**result, "runtime": _call(runtime_view, workspace_id, scope)}


@router.get(BASE + "/memory")
def list_memory(workspace_id: str, query: str = Query(default=""),
                      scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    entries = _call(get_project_customizations().memory_entries, workspace_id, scope, query=query)
    return {"categories": list(MEMORY_CATEGORIES), "entries": entries}


@router.post(BASE + "/memory", status_code=201)
def add_memory(workspace_id: str, body: MemoryBody,
                     scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return _call(get_project_customizations().add_memory, workspace_id, scope, category=body.category, title=body.title,
                 body=body.body, source=body.source, verified=body.verified, force=body.force)


@router.patch(BASE + "/memory/{entry_id}")
def update_memory(workspace_id: str, entry_id: str, body: MemoryPatch,
                        scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return _call(get_project_customizations().update_memory, workspace_id, scope, entry_id, **body.model_dump())


@router.delete(BASE + "/memory/{entry_id}")
def delete_memory(workspace_id: str, entry_id: str,
                        scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return _call(get_project_customizations().delete_memory, workspace_id, scope, entry_id)


@router.get(BASE + "/memory/context")
def memory_context(workspace_id: str, query: str = Query(...),
                         scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    """Exactly the block a turn with this message would receive (for the UI preview)."""
    return _call(get_project_customizations().memory_context, workspace_id, scope, query)


@router.get(BASE + "/export")
def export_bundle(workspace_id: str, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return _call(get_project_customizations().export_bundle, workspace_id, scope)


@router.post(BASE + "/import")
def import_bundle(workspace_id: str, body: ImportBody,
                        scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    result = _call(get_project_customizations().import_bundle, workspace_id, scope, body.bundle, overwrite=body.overwrite)
    return {**result, "runtime": _call(runtime_view, workspace_id, scope)}


# -- session / product memory ---------------------------------------------------------
def scoped_session_memory_key(scope: ExecutionScope, conversation_id: str, branch_id: str):
    from app.library.project import session_memory_key
    from app.workspace.binding import ConversationWorkspaceError, check_workspace_binding, find_conversation_workspace

    try:
        binding = find_conversation_workspace(scope, conversation_id)
        if binding is not None:
            check_workspace_binding(scope, binding)
    except ConversationWorkspaceError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    return session_memory_key(scope, conversation_id, workspace_id=binding.workspace_id if binding else None,
                              branch_id=branch_id)


class SessionNote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=200)
    branch_id: str = Field(default="main", pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=4000)
    supersedes_id: Optional[str] = Field(default=None, min_length=1, max_length=200)


@router.get("/memory/session")
def list_session(conversation_id: str = Query(...),
                       branch_id: str = Query("main", pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"),
                       scope: ExecutionScope = Depends(require_authenticated_caller),
                       include_history: bool = Query(False)) -> Dict[str, Any]:
    sessions = get_project_customizations().sessions
    key = scoped_session_memory_key(scope, conversation_id, branch_id)
    result = {"entries": [note.as_dict() for note in sessions.list(key)]}
    if include_history:
        result["history"] = sessions.history(key)
    return result


@router.post("/memory/session", status_code=201)
def add_session(body: SessionNote, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    from app.library.secret_scan import find_secrets

    if find_secrets(f"{body.title}\n{body.body}"):
        raise HTTPException(422, detail={"code": "credential_not_allowed", "message": "secret-like content",
                                         "retryable": False, "context": {}})
    now = _now()
    note = MemoryEntry(id=f"ses-{uuid.uuid4().hex[:10]}", category="session", title=body.title, body=body.body,
                       source="user", created=now, updated=now, verified=False)
    from app.runtime.conversation_archive import SyncError

    try:
        get_project_customizations().sessions.add(
            scoped_session_memory_key(scope, body.conversation_id, body.branch_id), note,
            supersedes_id=body.supersedes_id,
        )
    except SyncError as exc:
        raise HTTPException(exc.status, detail={"code": exc.code}) from exc
    return {"entry": note.as_dict()}


@router.delete("/memory/session/{entry_id}")
def delete_session(entry_id: str, conversation_id: str = Query(...),
                         branch_id: str = Query("main", pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"),
                         scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    deleted = get_project_customizations().sessions.delete(scoped_session_memory_key(scope, conversation_id, branch_id), entry_id)
    return {"deleted": deleted}


class ProductNote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=4000)
    verified: bool = True


@router.get("/memory/product")
def list_product(scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    entries = get_project_customizations().product.list(str(scope.tenant_id or ""), str(scope.service_id or ""))
    return {"entries": [entry.as_dict() for entry in entries], "editable": bool(getattr(scope, "is_admin", False))}


@router.post("/memory/product", status_code=201)
def add_product(body: ProductNote, scope: ExecutionScope = Depends(require_admin_caller)) -> Dict[str, Any]:
    from app.library.secret_scan import find_secrets

    if find_secrets(f"{body.title}\n{body.body}"):
        raise HTTPException(422, detail={"code": "credential_not_allowed", "message": "secret-like content",
                                         "retryable": False, "context": {}})
    store = get_project_customizations().product
    tenant, service = str(scope.tenant_id or ""), str(scope.service_id or "")
    entries: List[MemoryEntry] = store.list(tenant, service)
    now = _now()
    entry = MemoryEntry(id=f"prd-{uuid.uuid4().hex[:10]}", category="product", title=body.title, body=body.body,
                        source=f"admin:{scope.owner_id}", created=now, updated=now, verified=body.verified, scope="product")
    store.save(tenant, service, [*entries, entry])
    return {"entry": entry.as_dict()}


@router.delete("/memory/product/{entry_id}")
def delete_product(entry_id: str, scope: ExecutionScope = Depends(require_admin_caller)) -> Dict[str, Any]:
    store = get_project_customizations().product
    tenant, service = str(scope.tenant_id or ""), str(scope.service_id or "")
    entries = store.list(tenant, service)
    kept = [entry for entry in entries if entry.id != entry_id]
    store.save(tenant, service, kept)
    return {"deleted": len(kept) != len(entries)}
