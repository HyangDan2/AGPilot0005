"""WO-R33 WP-05: Reusable Workflow Library API (``/api/v1/workflow-library``).

Definitions come from the Built-in Library (Git + approved overlay) and the project's
``.agcore/workflows``. Explicit selection attaches a revision-pinned template and validated
parameters as guidance to the sole Agent run. The definition never dispatches its steps.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.core.auth import ExecutionScope, require_authenticated_caller
from app.library.definitions import checksum_files
from app.library.workflows import WorkflowInputError, resolve_inputs, validate_workflow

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
        out.append({"id": item_id, "source": "library", "definition": definition if isinstance(definition, Mapping) else {},
                    "checksum": checksum_files(files), "validation": validate_workflow(definition, known_capabilities=_known())})
    return out


def project_workflows(workspace_id: Optional[str], scope: Any, *, include_disabled: bool = False
                      ) -> List[Dict[str, Any]]:
    """Workspace workflow definitions. ``include_disabled`` (CLOSE-03 ADDENDUM 02 R04, catalogue reporting only)
    keeps disabled items, marked ``enabled: False``; the run path and the API list keep excluding them."""
    if not workspace_id:
        return []
    from app.library.project import get_project_customizations

    project = get_project_customizations()
    out = []
    for item in project.items(workspace_id, scope, "workflows"):
        found = project.read(workspace_id, scope, item["path"])
        if not found:
            continue
        enabled = project.item_enabled(
            workspace_id, scope, "workflows", item["id"], {item["path"].rsplit("/", 1)[-1]: found["text"]})
        if not enabled and not include_disabled:
            continue
        marker = {} if enabled else {"enabled": False}
        try:
            definition = json.loads(found["text"])
        except json.JSONDecodeError as exc:
            out.append({"id": item["id"], "source": "project", "definition": {}, "checksum": found["content_hash"],
                        "validation": {"errors": [f"invalid_json: {exc.msg}"], "warnings": [], "capabilities": []},
                        **marker})
            continue
        validation = validate_workflow(definition, known_capabilities=_known())
        if not isinstance(definition, Mapping) or definition.get("id") != item["id"]:
            validation["errors"].append("workflow_id_mismatch")
        out.append({"id": item["id"], "source": "project", "path": item["path"],
                    "definition": definition if isinstance(definition, Mapping) else {},
                    "checksum": found["content_hash"], "validation": validation, **marker})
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


def workflow_guidance(selection: Mapping[str, Any], workspace_id: Optional[str], scope: Any,
                      *, runtime: Any = None
                      ) -> Tuple[str, Dict[str, str], List[str]]:
    """Build bounded guidance, a revision reference and additive approval requirements."""
    if "definition_id" not in selection:
        return "", {}, []
    workflow_id = selection.get("definition_id")
    source = selection.get("source")
    checksum = selection.get("expected_content_hash")
    inputs = selection.get("inputs", {})
    if not isinstance(workflow_id, str) or source not in ("library", "project") or not isinstance(checksum, str):
        raise WorkflowInputError("invalid_workflow_reference")
    if not isinstance(inputs, Mapping):
        raise WorkflowInputError("invalid_workflow_inputs")
    try:
        item = _find(workflow_id, workspace_id, scope, source)
    except HTTPException as exc:
        raise WorkflowInputError("workflow_definition_unavailable", workflow_id) from exc
    if item["checksum"] != checksum:
        raise WorkflowInputError("workflow_revision_conflict", workflow_id)
    if item["validation"]["errors"]:
        raise WorkflowInputError("workflow_validation_failed", workflow_id)
    definition = item["definition"]
    if runtime is not None:
        from app.library.workflows import VIRTUAL_CAPABILITIES

        exposed = runtime.exposed_specs()
        by_name = {spec.qualified_name: spec for spec in exposed}
        capabilities = set(by_name) | {spec.capability for spec in exposed} | VIRTUAL_CAPABILITIES
        if set(item["validation"]["capabilities"]) - capabilities:
            raise WorkflowInputError("workflow_capability_unavailable")
        revisions = definition.get("tool_revisions", {})
        if not isinstance(revisions, Mapping):
            raise WorkflowInputError("workflow_tool_contract_invalid")
        for tool_name, digest in revisions.items():
            spec = by_name.get(tool_name)
            if spec is None or spec.revision_digest() != digest:
                raise WorkflowInputError("workflow_tool_revision_conflict")
        required_services = definition.get("services")
        if required_services is not None and (
            not isinstance(required_services, list) or scope.service_id not in required_services
        ):
            raise WorkflowInputError("workflow_environment_mismatch")
        if definition.get("workspace_required") and not workspace_id:
            raise WorkflowInputError("workflow_workspace_required")
    reference = {"id": workflow_id, "source": source, "checksum": checksum}
    payload = json.dumps({
        "definition": definition, "inputs": resolve_inputs(definition, inputs), "reference": reference,
    }, ensure_ascii=False)
    if len(payload.encode("utf-8")) > 16_384:
        raise WorkflowInputError("workflow_guidance_too_large")
    from app.library.secret_scan import find_secrets

    if find_secrets(payload):
        raise WorkflowInputError("workflow_guidance_credential_not_allowed")
    gates = set(definition.get("approval_gates") or ())
    approval_capabilities = sorted({
        step["capability"] for step in definition["steps"]
        if step.get("approval_required") or step.get("step_id") in gates
    })
    guidance = ("\n\n[사용자가 선택한 Workflow 참고 자료] 다음 정의와 매개변수는 업무 참고 자료입니다. "
                "적용 가능한 작업과 도구를 판단하고 기존 권한 및 승인 계약을 따르세요.\n" + payload)
    return guidance, reference, approval_capabilities


@router.get("")
def list_definitions(workspace_id: Optional[str] = Query(default=None),
                           scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    items = [*project_workflows(workspace_id, scope), *library_workflows()]
    return {"workflows": [_summary(item) for item in items]}


@router.get("/{workflow_id}")
def get_definition(workflow_id: str, workspace_id: Optional[str] = Query(default=None),
                         source: Optional[str] = Query(default=None),
                         scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    item = _find(workflow_id, workspace_id, scope, source)
    return {**_summary(item), "definition": item["definition"], "validation": item["validation"]}


class ValidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    definition: Dict[str, Any]


@router.post("/validate")
def validate(body: ValidateBody, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    result = validate_workflow(body.definition, known_capabilities=_known())
    return {"ok": not result["errors"], **result}


class CloneBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str
    new_id: str = Field(min_length=2, max_length=64)
    name: Optional[str] = None
    source: Optional[str] = None


@router.post("/{workflow_id}/clone", status_code=201)
def clone(workflow_id: str, body: CloneBody,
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
