"""AGCore Platform FastAPI Application Entrypoint."""
import asyncio
import logging
import os
import re
import time
from pathlib import Path
from contextlib import asynccontextmanager
from contextlib import suppress
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.openapi.docs import get_swagger_ui_html
from app.api.agent import router as agent_router
from app.api.demo import router as demo_router
from app.api.health import router as health_router
from app.api.config import router as config_router
from app.api.conversations import router as conversations_router
from app.api.tools_admin import router as tools_admin_router
from app.api.canvas import router as canvas_router
from app.api.workflow import router as workflow_router
from app.workspace.api import router as workspace_router
from app.knowledge.api import router as knowledge_router
from app.tools.policy import tool_policy
from app.config import is_workspace_enabled, settings
from app.core.runtime_config import sync_contracts_from_gateway
from app.gateway.client import gateway_client
from app.workspace.runtime import get_runtime as get_workspace_runtime

BASE_PATH = Path(__file__).resolve().parent.parent


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from app.config import validate_boot_configuration
    validate_boot_configuration()
    # WO-INT-03: the HD2AI Admin route was retired; Beta and Public are the HD2AI routes.
    await sync_contracts_from_gateway(gateway_client, list(dict.fromkeys([gateway_client.route, "hd2ai-beta", "hd2ai-public"])))
    from app.workflow.omni import get_omni_bridge

    bridge = await asyncio.to_thread(get_omni_bridge)
    await tool_policy.sync_all(bridge.registry)
    workspace = None
    memory_worker = None
    try:
        from app.runtime.semantic_memory import approved_scope, worker
        if scope := approved_scope():
            from app.gateway.client import gateway_for_service
            from app.runtime.conversation_archive import archive

            memory_worker = asyncio.create_task(worker(await asyncio.to_thread(archive), gateway_for_service(scope[2], gateway_client)))
        if is_workspace_enabled():
            workspace = await asyncio.to_thread(get_workspace_runtime)
            workspace.start_workers()
        yield
    finally:
        if memory_worker is not None:
            memory_worker.cancel()
            with suppress(asyncio.CancelledError):
                await memory_worker
        if workspace is not None:
            await asyncio.to_thread(workspace.shutdown)
        from app.tracing.store import shutdown_default_trajectory_logger
        shutdown_default_trajectory_logger(timeout_seconds=5.0)


app = FastAPI(
    title="HD2Lab Agent Core Platform (AGCore)",
    version="1.3.0",
    description="범용 Agentic AI Runtime 및 Tool Execution 백엔드 서비스",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)

# Deployment Profile-based CORS Middleware (R1-FIX-05 C.1)
_cors_origins = [o.strip() for o in settings.CORS_ALLOW_ORIGINS.split(",") if o.strip()] or ["https://hd2lab.duckdns.org"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=("*" not in _cors_origins),
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

_ATTACHMENT_UPLOAD_PATH = re.compile(r"/api/v1/conversations/[^/]+/attachments/?")


def _payload_too_large(max_bytes: int) -> JSONResponse:
    """WO-B01-S02 U2.4 (§7.1): the canonical ``file_too_large`` error body."""
    from app.workspace.contracts import WorkspaceError, WorkspaceErrorCode

    error = WorkspaceError(code=WorkspaceErrorCode.FILE_TOO_LARGE, message="Request payload too large.",
                           context={"max_bytes": int(max_bytes)})
    return JSONResponse(status_code=error.http_status, content={"detail": error.model_dump(mode="json")})


def _invalid_content_length() -> JSONResponse:
    from app.workspace.contracts import WorkspaceError, WorkspaceErrorCode

    error = WorkspaceError(code=WorkspaceErrorCode.INVALID_REQUEST, message="invalid Content-Length",
                           context={"reason": "invalid_content_length"})
    return JSONResponse(status_code=error.http_status, content={"detail": error.model_dump(mode="json")})


@app.middleware("http")
async def security_and_limit_middleware(request: Request, call_next):
    # R1-FIX-05 C.2-C.4: Validate Content-Length safely AND enforce actual received body size
    max_bytes = settings.MAX_REQUEST_BODY_BYTES
    if request.method == "POST" and _ATTACHMENT_UPLOAD_PATH.fullmatch(request.url.path):
        # WO-B01-S02 §4: session attachments have their own contract cap (20 MiB + multipart framing).
        from app.api.conversations import MAX_ATTACHMENT_BODY_BYTES

        max_bytes = max(max_bytes, MAX_ATTACHMENT_BODY_BYTES)
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            parsed_len = int(content_length.strip())
            if parsed_len < 0:
                return _invalid_content_length()
        except ValueError:
            return _invalid_content_length()
        if parsed_len > max_bytes:
            return _payload_too_large(max_bytes)

    if request.method in ("POST", "PUT", "PATCH"):
        # WO-B01-S02 §4: stop reading at the cap instead of buffering an unbounded (chunked) body.
        chunks, received = [], 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > max_bytes:
                return _payload_too_large(max_bytes)
            chunks.append(chunk)
        request._body = b"".join(chunks)  # what Request.body() caches; the endpoint reads it from here

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
    return response

# Brand Favicons and Assets
@app.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    path = BASE_PATH / "favicon.ico"
    return FileResponse(str(path)) if path.exists() else JSONResponse(status_code=404, content={"detail": "Not Found"})

@app.get("/favicon.svg", include_in_schema=False)
async def favicon_svg():
    path = BASE_PATH / "favicon.svg"
    return FileResponse(str(path), media_type="image/svg+xml") if path.exists() else JSONResponse(status_code=404, content={"detail": "Not Found"})

# Custom Styled Swagger UI (Supports reverse proxy prefix /admin/agcore)
@app.get("/docs", include_in_schema=False)
async def custom_swagger_ui_html(request: Request):
    """Custom styled Swagger documentation adhering to HD2Lab Dark Palette."""
    orig_uri = request.headers.get("x-original-uri", "")
    forwarded_prefix = request.headers.get("x-forwarded-prefix", "")
    prefix = ""
    if "/admin/agcore" in orig_uri or forwarded_prefix.startswith("/admin/agcore") or request.url.path.startswith("/admin/agcore") or "agcore" in str(request.headers.get("referer", "")):
        prefix = "/admin/agcore"
    openapi_url = f"{prefix}/openapi.json" if prefix else "./openapi.json"
    swagger_favicon = f"{prefix}/favicon.svg" if prefix else "./favicon.svg"
    return get_swagger_ui_html(
        openapi_url=openapi_url,
        title="HD2Lab Agent Core Platform (AGCore) — API Docs",
        oauth2_redirect_url=app.swagger_ui_oauth2_redirect_url,
        swagger_favicon_url=swagger_favicon,
    )

# Include API Routers under /api/v1
app.include_router(health_router, prefix="/api/v1")
app.include_router(config_router, prefix="/api/v1")
app.include_router(tools_admin_router, prefix="/api/v1")
app.include_router(agent_router, prefix="/api/v1")
app.include_router(conversations_router, prefix="/api/v1")
app.include_router(canvas_router, prefix="/api/v1")
app.include_router(workflow_router, prefix="/api/v1")
app.include_router(workspace_router)
app.include_router(knowledge_router)
app.include_router(demo_router, prefix="/api/v1")
# WO-PRERELEASE-01 WP-09: content PDF export and render capabilities.
from app.api.render import router as render_router  # noqa: E402

app.include_router(render_router, prefix="/api/v1")
# WO-R33: Built-in Library, project customisations, workflow library, verification, slash commands.
from app.api.library import router as library_router  # noqa: E402

app.include_router(library_router, prefix="/api/v1")
from app.api.customizations import router as customizations_router  # noqa: E402
from app.api.workflows_library import router as workflows_library_router  # noqa: E402

app.include_router(customizations_router, prefix="/api/v1")
app.include_router(workflows_library_router, prefix="/api/v1")
from app.api.learning import router as learning_router  # noqa: E402

app.include_router(learning_router, prefix="/api/v1")
from app.api.verification import router as verification_router  # noqa: E402

app.include_router(verification_router, prefix="/api/v1")
from app.api.commands import router as commands_router  # noqa: E402

app.include_router(commands_router, prefix="/api/v1")

# Mount built demo console frontend if dist directory exists
demo_dist = BASE_PATH / "demo" / "dist"
if demo_dist.exists():
    @app.get("/", include_in_schema=False)
    async def root_index():
        index_file = demo_dist / "index.html"
        if index_file.exists():
            return FileResponse(str(index_file))
        return RedirectResponse(url="demo/")

    @app.get("/demo", include_in_schema=False)
    async def demo_slash_redirect():
        return RedirectResponse(url="/demo/")

    if (demo_dist / "assets").exists():
        app.mount("/assets", StaticFiles(directory=str(demo_dist / "assets")), name="assets")

    app.mount("/demo", StaticFiles(directory=str(demo_dist), html=True), name="demo")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host=settings.HOST, port=settings.PORT, reload=True)


@app.get("/tool-policy-panel.js", include_in_schema=False)
async def tool_policy_panel_js():
    path = BASE_PATH / "demo" / "dist" / "tool-policy-panel.js"
    return FileResponse(str(path), media_type="application/javascript") if path.exists() else JSONResponse(status_code=404, content={"detail": "Not Found"})
