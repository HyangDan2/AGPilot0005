"""R3 office/workspace bridge (FIX-06).

R3's workflow runtime calls a capability by id through
``app/workflow/office_adapter.py`` (``RuntimeOfficeAdapter``).  Two of the five capabilities
belong to AGCore, not AGTools:

* ``workspace.rag.search``  → ``POST /api/v1/knowledge/search`` (``dk/v1``, already in R21)
* ``workspace.file.write``  → ``POST /api/v1/workspace/files`` (this module)

The adapter's default endpoint map already names ``/api/v1/workspace/files``; this module is
the AGCore side of that contract, so the R3 runtime adapter can be pointed at AGCore with
``provided_capabilities={'workspace.rag.search','workspace.file.write'}`` and at AGTools for
the three Office capabilities.  Nothing here re-implements R3: it is a thin, additive surface
over the existing workspace manager (same validation, same ownership checks, same limits).
"""

from __future__ import annotations

import base64
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.core.auth import ExecutionScope, resolve_caller_scope
from app.workspace.contracts import WorkspaceWriteRequest
from app.workspace.runtime import WorkspaceRuntime, get_runtime

router = APIRouter(prefix="/api/v1", tags=["r3-office"])

R3_OFFICE_CONTRACT = "r3-office/v1"

#: What AGCore really provides to the R3 adapter, with the exact route that serves it.
CAPABILITIES: Dict[str, Dict[str, Any]] = {
    "workspace.rag.search": {
        "status": "provided",
        "method": "POST",
        "endpoint": "/api/v1/knowledge/search",
        "contract": "dk/v1",
        "side_effect": "read",
        "note": "Federated search; workspace + session attachments (+ AGTools documents).",
    },
    "workspace.file.write": {
        "status": "provided",
        "method": "POST",
        "endpoint": "/api/v1/workspace/files",
        "contract": R3_OFFICE_CONTRACT,
        "side_effect": "write",
        "note": "Writes into a managed workspace the caller owns; never into AGTools storage.",
    },
}


def get_scope(request: Request) -> ExecutionScope:
    try:
        scope = resolve_caller_scope(request)
    except Exception as exc:
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": str(exc)[:200]}) from exc
    if not scope.authenticated:
        raise HTTPException(status_code=401, detail={"code": "forbidden", "message": "authentication_required"})
    return scope


def get_workspace_runtime(scope: ExecutionScope = Depends(get_scope)) -> WorkspaceRuntime:
    runtime = get_runtime()
    if not runtime.settings.enabled:
        raise HTTPException(
            status_code=503,
            detail={"code": "workspace_disabled", "message": "AGCORE_WORKSPACE_ENABLED is off"},
        )
    return runtime


@router.get("/r3/office/capabilities")
def office_capabilities(
    scope: ExecutionScope = Depends(get_scope),
    runtime: WorkspaceRuntime = Depends(get_workspace_runtime),
):
    """Machine-readable answer for R3's ``provided_capabilities``.

    The three AGTools capabilities are reported as ``elsewhere`` with the service that owns
    them, so a consumer never mistakes absence here for absence in the platform.
    """

    return {
        "contract": R3_OFFICE_CONTRACT,
        "service": "agcore",
        "capabilities": [
            {"capability": name, **detail} for name, detail in CAPABILITIES.items()
        ],
        "elsewhere": [
            {"capability": name, "service": "agtools"}
            for name in ("office.xlsx.analyze", "office.docx.compare", "office.pptx.generate")
        ],
    }


def _envelope(capability: str, data: Dict[str, Any]) -> Dict[str, Any]:
    return {"capability": capability, "ok": True, "adapter": "runtime", "untrusted": False, "data": data}


@router.post("/workspace/files")
async def write_workspace_file(
    payload: Dict[str, Any],
    scope: ExecutionScope = Depends(get_scope),
    runtime: WorkspaceRuntime = Depends(get_workspace_runtime),
):
    """``workspace.file.write`` in the R3 envelope.

    The body is the adapter's ``{"capability", "params"}`` shape; a flat body is accepted so a
    direct caller does not have to fake the envelope.  ``overwrite`` defaults to **false** here
    because R3's contract says a write must not clobber an existing file silently.
    """

    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail={"code": "invalid_request", "message": "object body required"})
    capability = payload.get("capability") or "workspace.file.write"
    if capability != "workspace.file.write":
        raise HTTPException(
            status_code=422, detail={"code": "unknown_capability", "message": str(capability)[:80]}
        )
    params = payload.get("params") if isinstance(payload.get("params"), dict) else payload
    workspace_id = str(params.get("workspace_id") or "").strip()
    path = params.get("path")
    if not workspace_id:
        raise HTTPException(status_code=422, detail={"code": "workspace_required", "message": "workspace_id"})
    if not isinstance(path, str) or not path.strip():
        raise HTTPException(status_code=422, detail={"code": "invalid_path", "message": "path"})
    if params.get("content_base64") and params.get("content") is None:
        try:
            content: Optional[str] = base64.b64decode(params["content_base64"]).decode("utf-8")
        except Exception:
            raise HTTPException(
                status_code=422, detail={"code": "invalid_request", "message": "content_base64"}
            ) from None
    else:
        content = params.get("content")
    if content is None:
        raise HTTPException(status_code=422, detail={"code": "invalid_request", "message": "content"})
    overwrite = bool(params.get("overwrite", False))

    from app.workspace.manager import WorkspaceFailure
    from app.verification.service import artifact_verification_applies, get_verification_service

    verification = None
    try:
        workspace = runtime.manager.ensure_open(workspace_id, scope)
        if artifact_verification_applies(path) and not workspace.root.read_only:
            if not isinstance(content, str):
                raise HTTPException(422, detail={"code": "invalid_request", "message": "content"})
            verification = await get_verification_service().check_candidate(scope, path, content.encode("utf-8"))
            if verification["verdict"] != "GO":
                raise HTTPException(422, detail={"code": "artifact_verification_required", "verification": verification})
        result = runtime.manager.write_file(
            workspace_id,
            scope,
            WorkspaceWriteRequest(
                path=path,
                content=content,
                mime_type=params.get("mime_type"),
                overwrite=overwrite,
                create_parents=bool(params.get("create_parents", True)),
                expected_content_hash=params.get("expected_content_hash"),
            ),
        )
    except WorkspaceFailure as failure:
        code = getattr(failure.error.code, "value", str(failure.error.code))
        raise HTTPException(
            status_code=failure.status_code, detail={"code": code, "message": failure.error.message}
        ) from None
    data = result.model_dump(mode="json") if hasattr(result, "model_dump") else dict(result)
    data.setdefault("workspace_id", workspace_id)
    data.setdefault("path", path)
    data.setdefault("overwritten", overwrite)
    data.setdefault("created", not overwrite)
    if verification is not None:
        data["verification"] = verification
    return _envelope("workspace.file.write", data)
