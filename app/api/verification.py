"""WO-R33 WP-06: verification API (``/api/v1/verification``) and the ``artifact.verify`` capability."""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from app.core.auth import ExecutionScope, require_authenticated_caller
from app.verification.service import VerificationError, get_verification_service

router = APIRouter(prefix="/verification", tags=["verification"])


def _err(exc: Exception) -> HTTPException:
    if isinstance(exc, VerificationError):
        return HTTPException(exc.status, detail={"code": exc.code, "message": str(exc), "retryable": False, "context": {}})
    from app.workspace.manager import WorkspaceFailure

    if isinstance(exc, WorkspaceFailure):
        return HTTPException(exc.status_code, detail={"code": exc.error.code.value, "message": exc.error.message,
                                                      "retryable": False, "context": {}})
    raise exc


class StartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str
    file_id: str
    requirements: str = Field(default="", max_length=4000)
    auto_correct: bool = False
    max_iterations: Optional[int] = Field(default=None, ge=1, le=3)
    conversation_id: Optional[str] = None
    wait: bool = False


def _public(record: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in record.items() if key != "scope"}


@router.post("/runs", status_code=202)
async def start(body: StartBody, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    service = get_verification_service()
    try:
        record = service.create(scope, workspace_id=body.workspace_id, file_id=body.file_id,
                                requirements=body.requirements, auto_correct=body.auto_correct,
                                max_iterations=body.max_iterations, conversation_id=body.conversation_id)
    except Exception as exc:  # noqa: BLE001
        raise _err(exc) from exc
    if body.wait:
        return _public(await service.run(record, scope))
    service.start_background(record, scope)
    return _public(record)


@router.get("/runs")
async def list_runs(workspace_id: Optional[str] = Query(default=None), limit: int = Query(default=20, ge=1, le=100),
                    scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    return {"runs": get_verification_service().list(scope, workspace_id=workspace_id, limit=limit)}


@router.get("/runs/{run_id}")
async def get_run(run_id: str, scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    try:
        return _public(get_verification_service().load(run_id, scope))
    except Exception as exc:  # noqa: BLE001
        raise _err(exc) from exc


@router.get("/runs/{run_id}/evidence/{name}")
async def evidence(run_id: str, name: str, scope: ExecutionScope = Depends(require_authenticated_caller)) -> FileResponse:
    try:
        path = get_verification_service().evidence_file(run_id, name, scope)
    except Exception as exc:  # noqa: BLE001
        raise _err(exc) from exc
    return FileResponse(str(path), media_type="image/png", headers={"Cache-Control": "private, max-age=3600",
                                                                     "X-Content-Type-Options": "nosniff"})


@router.get("/capabilities")
def capabilities(scope: ExecutionScope = Depends(require_authenticated_caller)) -> Dict[str, Any]:
    from app.api.render import _call

    service = get_verification_service()
    limits = {"max_iterations": service.rule("verification.max_iterations", 3),
              "max_pages": service.rule("verification.max_render_pages", 12),
              "max_px": service.rule("verification.max_image_px", 1600),
              "timeout_seconds": service.rule("verification.timeout_seconds", 300)}
    try:
        tools = _call("GET", "/verification/capabilities", scope).json()
    except HTTPException as exc:
        return {"available": False, "reason": exc.detail, "limits": limits}
    return {"available": True, **tools, "limits": limits}


# --------------------------------------------------------------------------------------
# artifact.verify — the same loop as a workflow capability (no automatic correction)
# --------------------------------------------------------------------------------------
def register_artifact_verify(registry: Any) -> None:
    from app.workflow.registry import UnifiedToolSpec

    spec = UnifiedToolSpec(
        name="verify", namespace="artifact", capability="artifact.verify", permission="read", side_effect="none",
        timeout_seconds=600, source="builtin",
        description="Render a workspace artifact and judge it against frozen criteria (GO/NO_GO/UNVERIFIED/NOT_APPLICABLE).",
        input_schema={"type": "object", "properties": {"workspace_id": {"type": "string"}, "file_id": {"type": "string"},
                                                       "requirements": {"type": "string"}},
                      "required": ["workspace_id", "file_id"]},
    )

    async def handler(workspace_id: str, file_id: str, requirements: str = "", **_: Any) -> Dict[str, Any]:
        from app.core.auth import current_execution_scope

        scope = current_execution_scope.get()
        if scope is None or not getattr(scope, "authenticated", False):
            raise PermissionError("artifact.verify requires an authenticated execution scope")
        service = get_verification_service()
        record = service.create(scope, workspace_id=workspace_id, file_id=file_id, requirements=requirements,
                                auto_correct=False)
        record = await service.run(record, scope)
        last = record["iterations"][-1] if record["iterations"] else {}
        return {"verification_id": record["run_id"], "verdict": record["verdict"], "stop_reason": record["stop_reason"],
                "criteria": [{k: c.get(k) for k in ("id", "status", "required", "evidence")} for c in last.get("criteria", [])],
                "artifact": last.get("artifact"), "render": last.get("render")}

    try:
        registry.register(spec, handler=handler)
    except Exception:  # noqa: BLE001 - already registered in this process
        registry.register(spec, handler=handler, replace=True)
