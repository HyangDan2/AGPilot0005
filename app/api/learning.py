"""WO-R33 WP-03: ``/learn`` and ``/remember`` (``/api/v1/learning``, ``/api/v1/memory/remember``).

A run is read with the caller's own scope (the same isolation as ``GET /agent/runs``), so a
user can only learn from runs they could open, and only into a workspace they can write.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.core.auth import ExecutionScope, require_authenticated_caller
from app.library.learning import LearningError, get_skill_learning
from app.library.project import ProjectError, get_project_customizations

router = APIRouter(tags=["learning"])


def _err(exc: Exception) -> HTTPException:
    if isinstance(exc, (LearningError, ProjectError)):
        return HTTPException(exc.status, detail={"code": exc.code, "message": str(exc), "retryable": False,
                                                 "context": getattr(exc, "context", {})})
    raise exc


def run_record(run_id: str, scope: ExecutionScope) -> Dict[str, Any]:
    """The facts learning may use about a run: status, request, answer head, tool sequence."""
    if run_id.startswith("wfrun_"):
        from app.api.workflow import _service

        service = _service()
        checkpoint = service.authorize_run(run_id, scope)
        context = service.run_context(scope, checkpoint)
        payload = service.runtime.get(run_id, context=context)
        status = (payload.get("checkpoint") or {}).get("status")
        traces = [{"tool_name": step.get("capability"), "status": step.get("status"), "arguments": {}}
                  for step in payload.get("steps") or []]
        return {"run_id": run_id, "status": status, "traces": traces,
                "request": str((checkpoint.metadata or {}).get("query") or (checkpoint.plan or {}).get("goal") or ""),
                "answer": "", "workspace_id": (checkpoint.scope or {}).get("workspace_id")}
    from app.runtime.runner import runner

    session, error = runner.lookup_session(run_id, owner_id=scope.owner_id, service_id=scope.service_id,
                                           tenant_id=scope.tenant_id, is_admin=scope.is_admin, caller_scope=scope)
    if session is None:
        raise HTTPException(404, detail={"code": "run_not_found", "message": error or run_id, "retryable": False,
                                         "context": {}})
    state = session.state
    return {"run_id": run_id, "status": state.status, "request": state.request_message or "",
            "answer": state.final_answer or "", "workspace_id": state.workspace_id,
            "traces": [trace.model_dump() for trace in state.traces]}


def existing_skills(workspace_id: str, scope: ExecutionScope) -> List[Dict[str, Any]]:
    from app.api.workflow import get_workflow_service
    from app.library.scoped import get_scoped_catalog

    runtime = get_workflow_service().runtime
    engine = get_scoped_catalog().engine_for(runtime.skills, workspace_id, scope)
    names = [{"name": item.name, "description": item.description} for item in engine.discover_skills()]
    # unregistered project folders (invalid or shadowing) still reserve their names
    for item in get_project_customizations().items(workspace_id, scope, "skills"):
        if item["id"] not in {entry["name"] for entry in names}:
            names.append({"name": item["id"], "description": ""})
    return names


def refresh_registry(workspace_id: str, scope: ExecutionScope) -> Dict[str, Any]:
    from app.api.workflow import get_workflow_service
    from app.library.scoped import get_scoped_catalog

    runtime = get_workflow_service().runtime
    engine = get_scoped_catalog().engine_for(runtime.skills, workspace_id, scope)
    return {"project_skills": list(getattr(engine, "project_skills", [])),
            "conflicts": list(getattr(engine, "project_conflicts", []))}


class SuggestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    workspace_id: str


class ProposeBody(SuggestBody):
    hint: str = Field(default="", max_length=400)


class ApproveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: Optional[str] = None


class DismissBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str
    fingerprint: str


def _same_workspace(record: Dict[str, Any], workspace_id: str) -> None:
    if record.get("workspace_id") and record["workspace_id"] != workspace_id:
        raise HTTPException(409, detail={"code": "run_belongs_to_another_workspace", "message": record["run_id"],
                                         "retryable": False, "context": {}})


@router.post("/learning/suggest")
async def suggest(body: SuggestBody, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    record = run_record(body.run_id, scope)
    _same_workspace(record, body.workspace_id)
    return get_skill_learning().suggestion(workspace_id=body.workspace_id, owner=str(scope.owner_id),
                                           request=record["request"], status=str(record["status"]),
                                           traces=record["traces"])


@router.post("/learning/proposals", status_code=201)
async def propose(body: ProposeBody, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    record = run_record(body.run_id, scope)
    _same_workspace(record, body.workspace_id)
    try:
        return await get_skill_learning().propose(workspace_id=body.workspace_id, scope=scope, run=record,
                                                  hint=body.hint, existing_skills=existing_skills(body.workspace_id, scope))
    except Exception as exc:  # noqa: BLE001
        raise _err(exc) from exc


@router.get("/learning/proposals")
async def proposals(workspace_id: str = Query(...), scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return {"proposals": get_skill_learning().list(workspace_id, str(scope.owner_id))}


@router.get("/learning/proposals/{proposal_id}")
async def proposal(proposal_id: str, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    try:
        return get_skill_learning().get(proposal_id, str(scope.owner_id))
    except Exception as exc:  # noqa: BLE001
        raise _err(exc) from exc


@router.post("/learning/proposals/{proposal_id}/approve")
async def approve(proposal_id: str, body: ApproveBody,
                  scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    try:
        return get_skill_learning().approve(proposal_id, scope, text=body.text, refresh=refresh_registry)
    except Exception as exc:  # noqa: BLE001
        raise _err(exc) from exc


@router.post("/learning/proposals/{proposal_id}/reject")
async def reject(proposal_id: str, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    try:
        return get_skill_learning().reject(proposal_id, scope)
    except Exception as exc:  # noqa: BLE001
        raise _err(exc) from exc


@router.post("/learning/dismiss")
async def dismiss(body: DismissBody, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    get_skill_learning().mark_seen(body.workspace_id, str(scope.owner_id), body.fingerprint)
    return {"dismissed": True}


class RememberBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4000)
    workspace_id: Optional[str] = None
    conversation_id: Optional[str] = None
    branch_id: str = Field(default="main", pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    category: str = "decisions"
    title: Optional[str] = Field(default=None, max_length=200)
    force: bool = False


@router.post("/memory/remember", status_code=201)
async def remember(body: RememberBody, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    """``/remember``: into the project's memory when a writable workspace is bound, else this conversation."""
    import uuid

    from app.library.project import MemoryEntry, _now
    from app.library.secret_scan import find_secrets

    text = body.text.strip()
    title = (body.title or text.splitlines()[0])[:80].strip()
    if find_secrets(text):
        raise HTTPException(422, detail={"code": "credential_not_allowed", "message": "secret-like content",
                                         "retryable": False, "context": {}})
    project = get_project_customizations()
    source = f"conversation:{body.conversation_id}" if body.conversation_id else "user"
    if body.workspace_id:
        try:
            access = project.access(body.workspace_id, scope)
            if access["writable"]:
                result = project.add_memory(body.workspace_id, scope, category=body.category, title=title, body=text,
                                            source=source, verified=False, force=body.force)
                return {"scope": "workspace", **result}
        except ProjectError as exc:
            raise _err(exc) from exc
    if not body.conversation_id:
        raise HTTPException(422, detail={"code": "no_memory_scope", "retryable": False, "context": {},
                                         "message": "a writable workspace or a conversation is required"})
    now = _now()
    entry = MemoryEntry(id=f"ses-{uuid.uuid4().hex[:10]}", category="session", title=title, body=text, source=source,
                        created=now, updated=now)
    from app.api.customizations import scoped_session_memory_key

    project.sessions.add(scoped_session_memory_key(scope, body.conversation_id, body.branch_id), entry)
    return {"scope": "session", "entry": entry.as_dict(), "conflicts": []}
