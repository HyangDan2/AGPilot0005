"""WO-R33 WP-01: AGCore Built-in Library API (``/api/v1/library``).

Every authenticated caller may *read* the Library (the HD2AI Customizations panel shows it
read-only).  Every change is admin-only (the PO, through the AGCore admin console) and goes
through a revision: save draft → submit → approve → published; an import creates drafts only.
Git stays canonical: ``/drift`` and ``/export`` show and package what production changed.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.core.auth import ExecutionScope, require_admin_caller, require_authenticated_caller
from app.library.hook_handlers import handler_catalogue
from app.library.runtime import get_library_store
from app.library.store import LibraryError

router = APIRouter(prefix="/library", tags=["library"])


def _http(exc: LibraryError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={"code": exc.code, "message": str(exc), "retryable": False,
                                                         "context": exc.context})


def _actor(scope: ExecutionScope) -> str:
    return str(getattr(scope, "owner_id", "") or getattr(scope, "service_id", "") or "admin")


def known_capabilities() -> Optional[List[str]]:
    """Capabilities the running stack can serve (None when the workflow stack is not wired)."""
    try:
        from app.api.workflow import peek_workflow_service

        service = peek_workflow_service()
        if service is None:
            return None
        runtime = service.runtime
        names = {spec.capability for spec in runtime.registry.list_specs()} if runtime.registry is not None else set()
        if runtime.office is not None:
            names |= set(getattr(runtime.office, "capabilities", ()) or ())
        return sorted(names)
    except Exception:  # noqa: BLE001 - validation then skips the capability check
        return None


class DraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: Dict[str, str]
    note: str = ""
    expected_checksum: Optional[str] = None


class ValidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    id: str
    files: Dict[str, str]


class EnableBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class RejectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = ""


class ImportBody(BaseModel):
    model_config = ConfigDict(extra="allow")

    format: str
    items: List[Dict[str, Any]] = Field(default_factory=list)


@router.get("/items")
async def list_items(kind: Optional[str] = Query(default=None), query: Optional[str] = Query(default=None),
                     scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    store = get_library_store()
    items = store.search(query) if query else store.list_items(kind)
    if kind:
        items = [item for item in items if item["kind"] == kind]
    return {"items": items, "manifest": store.verify_manifest(), "editable": bool(getattr(scope, "is_admin", False))}


@router.get("/items/{kind}/{item_id}")
async def get_item(kind: str, item_id: str, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    try:
        return get_library_store().describe(kind, item_id)
    except LibraryError as exc:
        raise _http(exc) from exc


@router.get("/items/{kind}/{item_id}/diff")
async def diff_item(kind: str, item_id: str, base: str = Query(default="git"), target: str = Query(default="effective"),
                    scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    try:
        return get_library_store().diff(kind, item_id, base=base, target=target)
    except (LibraryError, ValueError) as exc:
        raise _http(exc if isinstance(exc, LibraryError) else LibraryError("invalid_revision", str(exc))) from exc


@router.post("/validate")
async def validate(body: ValidateBody, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    try:
        report = get_library_store().validate(body.kind, body.id, body.files, known_capabilities=known_capabilities())
    except LibraryError as exc:
        raise _http(exc) from exc
    return {"ok": report.ok, **report}


@router.post("/items/{kind}/{item_id}/drafts", status_code=201)
async def save_draft(kind: str, item_id: str, body: DraftBody,
                     scope: ExecutionScope = Depends(require_admin_caller)) -> Dict[str, Any]:
    try:
        return get_library_store().save_draft(kind, item_id, body.files, author=_actor(scope), note=body.note,
                                              expected_checksum=body.expected_checksum,
                                              known_capabilities=known_capabilities())
    except LibraryError as exc:
        raise _http(exc) from exc


@router.post("/items/{kind}/{item_id}/revisions/{revision}/{action}")
async def transition(kind: str, item_id: str, revision: int, action: str, body: Optional[RejectBody] = None,
                     scope: ExecutionScope = Depends(require_admin_caller)) -> Dict[str, Any]:
    store = get_library_store()
    try:
        if action == "submit":
            record = store.submit(kind, item_id, revision, actor=_actor(scope))
        elif action == "approve":
            record = store.approve(kind, item_id, revision, actor=_actor(scope))
        elif action == "reject":
            record = store.reject(kind, item_id, revision, actor=_actor(scope), reason=(body.reason if body else ""))
        else:
            raise LibraryError("unknown_action", action, status=404)
    except LibraryError as exc:
        raise _http(exc) from exc
    return {"revision": record, "runtime": runtime_status()}


@router.post("/items/{kind}/{item_id}/enabled")
async def set_enabled(kind: str, item_id: str, body: EnableBody,
                      scope: ExecutionScope = Depends(require_admin_caller)) -> Dict[str, Any]:
    try:
        result = get_library_store().set_enabled(kind, item_id, body.enabled, actor=_actor(scope))
    except LibraryError as exc:
        raise _http(exc) from exc
    return {**result, "runtime": runtime_status()}


@router.post("/items/{kind}/{item_id}/revert")
async def revert(kind: str, item_id: str, scope: ExecutionScope = Depends(require_admin_caller)) -> Dict[str, Any]:
    try:
        result = get_library_store().revert_to_git(kind, item_id, actor=_actor(scope))
    except LibraryError as exc:
        raise _http(exc) from exc
    return {"item": result, "runtime": runtime_status()}


@router.get("/drift")
async def drift(scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return get_library_store().drift()


@router.get("/export")
async def export_bundle(all_items: bool = Query(default=False),
                        scope: ExecutionScope = Depends(require_admin_caller)) -> Dict[str, Any]:
    return get_library_store().export_bundle(only_overlay=not all_items)


@router.post("/import")
async def import_bundle(body: ImportBody, scope: ExecutionScope = Depends(require_admin_caller)) -> Dict[str, Any]:
    try:
        return get_library_store().import_bundle(body.model_dump(), author=_actor(scope))
    except LibraryError as exc:
        raise _http(exc) from exc


@router.get("/audit")
async def audit(limit: int = Query(default=100, ge=1, le=500),
                scope: ExecutionScope = Depends(require_admin_caller)) -> Dict[str, Any]:
    return {"entries": get_library_store().audit(limit)}


@router.get("/hook-handlers")
async def hook_handlers(scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return {"handlers": handler_catalogue()}


def runtime_status() -> Dict[str, Any]:
    try:
        from app.api.workflow import peek_workflow_service

        service = peek_workflow_service()
    except Exception:  # noqa: BLE001
        service = None
    library = getattr(service, "library", None) if service is not None else None
    if library is None:
        return {"wired": False}
    return {"wired": True, **library.status()}


@router.get("/runtime")
async def runtime(scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return runtime_status()
