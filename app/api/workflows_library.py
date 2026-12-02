"""WO-R33 WP-05: Reusable Workflow Library API (``/api/v1/workflow-library``).

Definitions come from the Built-in Library (Git + approved overlay) and from the project's
``.agcore/workflows``.  Running one creates an ordinary R3 workflow run (same approval gates,
checkpoint, resume and recovery) from the definition's steps and the caller's inputs; the run
record keeps the definition id/version/source, the inputs and the verification criteria, so a
run can always be traced back to the exact definition revision it executed.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Mapping, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.core.auth import ExecutionScope, require_authenticated_caller
from app.library.definitions import checksum_files
from app.library.workflows import WorkflowInputError, plan_steps_for, resolve_inputs, validate_workflow

router = APIRouter(prefix="/workflow-library", tags=["workflow-library"])
_WORKSPACE_FILE = re.compile(r"^[A-Za-z0-9_-]{6,128}$")


def _err(status: int, code: str, message: str, **context: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, "retryable": False, "context": context})


def _known() -> Optional[List[str]]:
    from app.api.library import known_capabilities

    return known_capabilities()


def library_workflows() -> List[Dict[str, Any]]:
    from app.library.runtime import get_library_store

    out = []
    for item_id, files in get_library_store().effective_items("workflows"):
        try:
            definition = json.loads(next(iter(files.values())))
        except json.JSONDecodeError:
            continue
        out.append({"id": item_id, "source": "library", "definition": definition, "checksum": checksum_files(files),
                    "validation": validate_workflow(definition, known_capabilities=_known())})
    return out


def project_workflows(workspace_id: Optional[str], scope: Any) -> List[Dict[str, Any]]:
    if not workspace_id:
        return []
    from app.library.project import get_project_customizations

    project = get_project_customizations()
    out = []
    for item in project.items(workspace_id, scope, "workflows"):
        found = project.read(workspace_id, scope, item["path"])
        if not found:
            continue
        try:
            definition = json.loads(found["text"])
        except json.JSONDecodeError as exc:
            out.append({"id": item["id"], "source": "project", "definition": {}, "checksum": found["content_hash"],
                        "validation": {"errors": [f"invalid_json: {exc.msg}"], "warnings": [], "capabilities": []}})
            continue
        validation = validate_workflow(definition, known_capabilities=_known())
        if definition.get("id") != item["id"]:
            validation["errors"].append("workflow_id_mismatch")
        out.append({"id": item["id"], "source": "project", "path": item["path"], "definition": definition,
                    "checksum": found["content_hash"], "validation": validation})
    return out


def _summary(item: Mapping[str, Any]) -> Dict[str, Any]:
    definition = item["definition"]
    return {"id": item["id"], "source": item["source"], "name": definition.get("name"),
            "version": definition.get("version"), "description": definition.get("description"),
            "inputs": definition.get("inputs", []), "required_capabilities": definition.get("required_capabilities", []),
            "approval_gates": definition.get("approval_gates", []), "valid": not item["validation"]["errors"],
            "errors": item["validation"]["errors"][:5], "warnings": item["validation"]["warnings"][:5],
            "checksum": item["checksum"]}


def _find(workflow_id: str, workspace_id: Optional[str], scope: Any, source: Optional[str]) -> Dict[str, Any]:
    candidates = []
    if source in (None, "project"):
        candidates += [item for item in project_workflows(workspace_id, scope) if item["id"] == workflow_id]
    if source in (None, "library"):
        candidates += [item for item in library_workflows() if item["id"] == workflow_id]
    if not candidates:
        raise _err(404, "workflow_definition_not_found", workflow_id)
    return candidates[0]


@router.get("")
async def list_definitions(workspace_id: Optional[str] = Query(default=None),
                           scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    items = [*project_workflows(workspace_id, scope), *library_workflows()]
    return {"workflows": [_summary(item) for item in items]}


@router.get("/{workflow_id}")
async def get_definition(workflow_id: str, workspace_id: Optional[str] = Query(default=None),
                         source: Optional[str] = Query(default=None),
                         scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    item = _find(workflow_id, workspace_id, scope, source)
    return {**_summary(item), "definition": item["definition"], "validation": item["validation"]}


class ValidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    definition: Dict[str, Any]


@router.post("/validate")
async def validate(body: ValidateBody, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    result = validate_workflow(body.definition, known_capabilities=_known())
    return {"ok": not result["errors"], **result}


class CloneBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str
    new_id: str = Field(min_length=2, max_length=64)
    name: Optional[str] = None
    source: Optional[str] = None


@router.post("/{workflow_id}/clone", status_code=201)
async def clone(workflow_id: str, body: CloneBody,
                scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    from app.library.project import ProjectError, get_project_customizations

    item = _find(workflow_id, body.workspace_id, scope, body.source)
    definition = dict(item["definition"])
    definition["id"] = body.new_id
    definition["version"] = "1.0.0"
    definition["name"] = body.name or f"{definition.get('name', workflow_id)} (복사본)"
    definition["derived_from"] = {"id": workflow_id, "source": item["source"], "version": item["definition"].get("version")}
    text = json.dumps(definition, ensure_ascii=False, indent=1) + "\n"
    project = get_project_customizations()
    try:
        if any(existing["id"] == body.new_id for existing in project.items(body.workspace_id, scope, "workflows")):
            raise ProjectError("already_exists", body.new_id, status=409)
        result = project.save_item(body.workspace_id, scope, "workflows", body.new_id, text, known_capabilities=_known())
    except ProjectError as exc:
        raise _err(exc.status, exc.code, str(exc), **exc.context) from exc
    return {"id": body.new_id, "path": result["path"], "definition": definition}


class RunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: Optional[str] = None
    inputs: Dict[str, Any] = Field(default_factory=dict)
    source: Optional[str] = None
    conversation_id: Optional[str] = None


async def _resolve_document_inputs(definition: Mapping[str, Any], inputs: Dict[str, Any], workspace_id: Optional[str],
                                   scope: ExecutionScope) -> Dict[str, Any]:
    """A ``document_id`` input may name a workspace file: it is registered with AGTools first."""
    import asyncio

    types = {str(item["name"]): str(item.get("type") or "string") for item in definition.get("inputs") or []}
    out = dict(inputs)
    for name, kind in types.items():
        value = out.get(name)
        if kind != "document_id" or not isinstance(value, str) or not value.startswith("wsfile:"):
            continue
        if not workspace_id:
            raise _err(422, "workspace_required", f"input {name} names a workspace file")
        file_id = value.split(":", 1)[1]
        if not _WORKSPACE_FILE.match(file_id):
            raise _err(422, "invalid_input", name)
        out[name] = await asyncio.to_thread(_register_workspace_file, workspace_id, file_id, scope)
    return out


def _register_workspace_file(workspace_id: str, file_id: str, scope: ExecutionScope) -> str:
    from app.api.render import _call
    from app.workspace.runtime import get_runtime

    manager = get_runtime().manager
    content = manager.read_file(workspace_id, file_id, scope, max_bytes=20 * 1024 * 1024)
    name = content.metadata.name
    stored = _call("POST", "/knowledge/documents", scope,
                   files={"file": (name, content.bytes, content.metadata.mime_type or "application/octet-stream")}).json()
    document_id = (stored.get("document") or {}).get("document_id")
    if not document_id:
        raise _err(502, "document_registration_failed", name)
    return str(document_id)


@router.post("/{workflow_id}/runs")
async def run(workflow_id: str, body: RunBody,
              scope: ExecutionScope = Depends(require_authenticated_caller)) -> JSONResponse:
    from app.api.workflow import _service
    from app.workflow.runtime import WorkflowRunRequest, WorkflowRuntimeError
    from app.workflow.safety import ScopeViolation

    item = _find(workflow_id, body.workspace_id, scope, body.source)
    definition = item["definition"]
    if item["validation"]["errors"]:
        raise _err(422, "workflow_definition_invalid", "; ".join(item["validation"]["errors"][:5]))
    unavailable = [w for w in item["validation"]["warnings"] if w.startswith("capability_unavailable")]
    if unavailable:
        raise _err(409, "capability_unavailable", "; ".join(unavailable))
    try:
        inputs = resolve_inputs(definition, body.inputs)
    except WorkflowInputError as exc:
        raise _err(422, exc.code, str(exc)) from exc
    inputs = await _resolve_document_inputs(definition, inputs, body.workspace_id, scope)
    context: Dict[str, Any] = {
        "inputs": inputs,
        "workflow_definition": {"id": item["id"], "version": definition.get("version"), "source": item["source"],
                                "checksum": item["checksum"]},
        "verification": definition.get("verification") or {},
    }
    if body.workspace_id:
        context["workspace_id"] = body.workspace_id
    if body.conversation_id:
        context["conversation_id"] = body.conversation_id
    if item["source"] == "project" and body.workspace_id:
        from app.library.project import get_project_customizations
        from app.library.scoped import project_rules

        rules = project_rules(get_project_customizations(), body.workspace_id, scope)
        if rules:
            context["rules"] = rules
    service = _service()
    request = WorkflowRunRequest(
        query=str(definition.get("name") or workflow_id), execution_mode="workflow",
        capabilities=list(definition.get("required_capabilities") or []),
        plan_steps=plan_steps_for(definition), context=context,
        max_retries=int((definition.get("recovery") or {}).get("max_retries", 0) or 0),
        replan_on_failure=bool((definition.get("recovery") or {}).get("replan_on_failure", False)),
    )
    execution = service.execution_context(scope, request)
    request = request.model_copy(update={"capabilities": tuple(
        service.filter_capabilities(scope, list(request.capabilities), context=execution))})
    try:
        result = await service.runtime.start(request, execution)
    except WorkflowRuntimeError as exc:
        raise _err(exc.http_status, exc.code, exc.detail) from exc
    except ScopeViolation as exc:
        raise _err(403, exc.code, str(exc)) from exc
    status_code = 202 if result.status in ("awaiting_approval", "recovery_required") else 200
    payload = result.model_dump(mode="json")
    payload["workflow_definition"] = context["workflow_definition"]
    return JSONResponse(status_code=status_code, content=payload)
