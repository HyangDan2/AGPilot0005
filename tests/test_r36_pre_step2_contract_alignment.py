"""WO-R36-PRE STEP 2 — CT-01..CT-04 Contract Alignment & Canvas Isolation Tests."""
from __future__ import annotations

import base64
import io
import json
import zipfile
from typing import Any, Dict, List

import httpx
import pytest

from app.canvas.editing import EditEnvelope, RuntimeEditAdapter
from app.canvas.errors import CanvasError
from app.canvas.events import GenerationService
from app.core.auth import (
    ConversationWorkspace,
    ExecutionScope,
    current_execution_scope,
    current_run_workspace_binding,
)
from app.runtime.delivery_gate import verify_actual_delivery
from app.runtime.state import AgentState
from app.schemas.gateway import GatewayMessage
from app.tools.dynamic_discovery import DynamicCapabilityDiscovery
from app.tools.registry import ToolRegistry
from app.workflow.omni_tools import OmniToolError, OmniToolRuntime, extract_written_artifact
from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec
from app.workflow.safety import ApprovalAuthority, ExecutionContext, approval_args_hash
from app.workspace.runtime import get_runtime as get_workspace_runtime
from app.workspace.tools import install_workspace_tools


def _scope(owner: str = "step2-owner", tenant: str = "step2-tenant") -> ExecutionScope:
    return ExecutionScope(
        authenticated=True,
        auth_source="trusted_proxy",
        tenant_id=tenant,
        owner_id=owner,
        service_id="hd2ai-beta",
        role="user",
    )


def _minimal_pptx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("ppt/presentation.xml", "<presentation/>")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_gap01_agtools_scope_headers_and_workspace_office_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GAP-01 (CT-01/CT-03): Scope headers propagate to AGTools; workspace files bridge into
    office.xlsx.analyze and generated PPTX bytes persist back into WorkspaceManager & Delivery Gate.
    """
    ws_rt = get_workspace_runtime()
    scope = _scope()
    ws = ws_rt.manager.create_workspace(scope, name="step2-gap01")
    ws_rt.manager.upload_file(ws.workspace_id, scope, "q4.xlsx", [b"FAKE_XLSX_BYTES"], overwrite=True)

    captured_requests: List[Dict[str, Any]] = []
    pptx_b64 = base64.b64encode(_minimal_pptx_bytes()).decode("ascii")

    async def _fake_request(self: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> httpx.Response:
        captured_requests.append({"method": method, "url": url, "headers": dict(kwargs.get("headers") or {}), "json": kwargs.get("json")})
        if url.endswith("/api/v1/xlsx/analyze"):
            body = kwargs.get("json") or {}
            assert body.get("file_content_base64") == base64.b64encode(b"FAKE_XLSX_BYTES").decode("ascii")
            return httpx.Response(
                200,
                json={"capability": "office.xlsx.analyze", "ok": True, "data": {"stats": {"Revenue": {"sum": 600.0}}}},
                request=httpx.Request(method, url),
            )
        if url.endswith("/api/v1/pptx/generate"):
            return httpx.Response(
                200,
                json={
                    "capability": "office.pptx.generate",
                    "ok": True,
                    "data": {
                        "document_id": "agdoc-1",
                        "name": "roadmap.pptx",
                        "output_path": "decks/roadmap.pptx",
                        "content_base64": pptx_b64,
                        "mime_type": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    },
                },
                request=httpx.Request(method, url),
            )
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(httpx.AsyncClient, "request", _fake_request)

    reg = UnifiedToolRegistry(bridge_legacy=False)
    disc = DynamicCapabilityDiscovery(reg, agtools_base_url="http://127.0.0.1:2150", service_token="svc-tok")

    async def _fake_get(self: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "version": "1.0.0",
                "tools": [
                    {
                        "name": "office.xlsx.analyze",
                        "description": "Analyze xlsx",
                        "side_effect": "read",
                        "permission": "read",
                        "approval_required": False,
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "file_ref": {
                                    "type": "string",
                                    "x-workspace-ref": {"content_field": "file_content_base64"},
                                }
                            },
                            "required": ["file_ref"],
                        },
                        "endpoint": {"method": "POST", "path": "/api/v1/xlsx/analyze"},
                    },
                    {
                        "name": "office.pptx.generate",
                        "description": "Generate pptx",
                        "side_effect": "write",
                        "permission": "write",
                        "approval_required": False,
                        "input_schema": {
                            "type": "object",
                            "properties": {"title": {"type": "string"}, "output_path": {"type": "string"}},
                            "required": ["title"],
                        },
                        "output_schema": {
                            "type": "object",
                            "x-workspace-artifact": {
                                "content_field": "content_base64",
                                "path_field": "output_path",
                                "fallback_name_field": "name",
                                "mime_type_field": "mime_type",
                            },
                        },
                        "endpoint": {"method": "POST", "path": "/api/v1/pptx/generate"},
                    },
                ],
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
    await disc.sync_agtools_from_http(manifest_path="/api/v1/tools/manifest", manifest_group="tools_manifest")

    ctx = ExecutionContext(
        tenant_id=scope.tenant_id,
        owner_id=scope.owner_id,
        service_id=scope.service_id,
        workspace_id=ws.workspace_id,
    )
    rt = OmniToolRuntime(
        registry=reg,
        context=ctx,
        service_id=scope.service_id,
        workspace_id=ws.workspace_id,
        execution_id="run-gap01",
        exclusive_definitions=True,
        side_effects_require_approval=False,
    )

    binding = ConversationWorkspace(workspace_id=ws.workspace_id, conversation_id="conv-gap01")
    tok = current_run_workspace_binding.set(binding)
    scope_tok = current_execution_scope.set(scope)
    try:
        res_xlsx = await rt.execute("office.xlsx.analyze", {"file_ref": "q4.xlsx"})
        assert res_xlsx["data"]["stats"]["Revenue"]["sum"] == 600.0
        assert captured_requests[0]["headers"]["X-HD2Lab-User"] == scope.owner_id
        assert captured_requests[0]["headers"]["X-HD2Lab-Tenant"] == scope.tenant_id

        res_pptx = await rt.execute("office.pptx.generate", {"title": "Q4", "output_path": "decks/roadmap.pptx"})
        assert res_pptx["data"]["path"] == "decks/roadmap.pptx"
        assert "content_base64" not in res_pptx["data"]
        assert len(rt.written_artifacts) == 1
        assert rt.written_artifacts[0]["path"] == "decks/roadmap.pptx"
        assert rt.written_artifacts[0]["file_id"]

        state = AgentState(
            run_id="run-gap01",
            workspace_id=ws.workspace_id,
            execution_scope=scope,
            required_artifacts=[{"path": "decks/roadmap.pptx", "format": "pptx"}],
            final_answer="Created decks/roadmap.pptx.",
        )
        verdict = verify_actual_delivery(state, shared_runtime=rt)
        assert verdict.status == "completed"
        assert verdict.outcome == "delivered"
        assert len(verdict.verified_artifacts) == 1
    finally:
        current_execution_scope.reset(scope_tok)
        current_run_workspace_binding.reset(tok)


@pytest.mark.asyncio
async def test_gap02_nested_workspace_create_file_normalized_into_written_artifacts() -> None:
    """GAP-02 (CT-02): Native workspace_create_file nested `file` payload normalizes into
    OmniToolRuntime.written_artifacts and passes Delivery Gate byte read-back + JSON validation.
    """
    ws_rt = get_workspace_runtime()
    scope = _scope(owner="step2-gap02", tenant="step2-gap02")
    ws = ws_rt.manager.create_workspace(scope, name="step2-gap02")

    legacy_reg = ToolRegistry()
    legacy_reg._tools.clear()
    legacy_reg._handlers.clear()
    install_workspace_tools(legacy_reg)

    unified = UnifiedToolRegistry(bridge_legacy=False)
    unified.bridge_legacy(legacy_registry=legacy_reg)

    spec = unified.get("builtin.workspace_create_file")
    assert spec is not None
    assert spec.side_effect == "write"
    assert spec.approval_required is False

    ctx = ExecutionContext(
        tenant_id=scope.tenant_id,
        owner_id=scope.owner_id,
        service_id=scope.service_id,
        workspace_id=ws.workspace_id,
    )
    rt = OmniToolRuntime(
        registry=unified,
        context=ctx,
        service_id=scope.service_id,
        workspace_id=ws.workspace_id,
        execution_id="run-gap02",
        exclusive_definitions=True,
        side_effects_require_approval=False,
    )
    binding = ConversationWorkspace(workspace_id=ws.workspace_id, conversation_id="conv-gap02")
    tok = current_run_workspace_binding.set(binding)
    scope_tok = current_execution_scope.set(scope)
    try:
        out = await rt.execute(
            "builtin.workspace_create_file",
            {
                "workspace_id": ws.workspace_id,
                "path": "deliverables/audit_summary.json",
                "content": json.dumps({"status": "ok", "count": 42}),
            },
        )
        container = out.get("result") or out.get("data") or out
        file_obj = container.get("file") if isinstance(container, dict) else None
        assert isinstance(file_obj, dict)
        assert file_obj["relative_path"] == "deliverables/audit_summary.json"
        assert len(rt.written_artifacts) == 1
        art = rt.written_artifacts[0]
        assert art["path"] == "deliverables/audit_summary.json"
        assert art["file_id"] == file_obj["file_id"]
        assert art["run_id"] == "run-gap02"

        state = AgentState(
            run_id="run-gap02",
            workspace_id=ws.workspace_id,
            execution_scope=scope,
            required_artifacts=[{"path": "deliverables/audit_summary.json", "format": "json"}],
            final_answer="Saved deliverables/audit_summary.json.",
        )
        verdict = verify_actual_delivery(state, shared_runtime=rt)
        assert verdict.status == "completed"
        assert verdict.outcome == "delivered"
        assert verdict.verified_artifacts[0]["path"] == "deliverables/audit_summary.json"
    finally:
        current_execution_scope.reset(scope_tok)
        current_run_workspace_binding.reset(tok)


@pytest.mark.asyncio
async def test_gap03_workspace_delete_file_pauses_for_approval_and_resumes_cleanly() -> None:
    """GAP-03 (CT-03): Native destructive builtin.workspace_delete_file pauses with awaiting_approval
    before touching storage, and executes cleanly after verified human approval without model confirm flag.
    """
    ws_rt = get_workspace_runtime()
    scope = _scope(owner="step2-gap03", tenant="step2-gap03")
    ws = ws_rt.manager.create_workspace(scope, name="step2-gap03")
    ws_rt.manager.upload_file(ws.workspace_id, scope, "obsolete.txt", [b"delete me"], overwrite=True)

    legacy_reg = ToolRegistry()
    legacy_reg._tools.clear()
    legacy_reg._handlers.clear()
    install_workspace_tools(legacy_reg)

    unified = UnifiedToolRegistry(bridge_legacy=False)
    unified.bridge_legacy(legacy_registry=legacy_reg)

    spec = unified.get("builtin.workspace_delete_file")
    assert spec is not None
    assert spec.side_effect == "destructive"
    assert spec.approval_required is True

    auth = ApprovalAuthority(secret=b"step2-test-approval-secret-32bytes!")
    ctx = ExecutionContext(
        tenant_id=scope.tenant_id,
        owner_id=scope.owner_id,
        service_id=scope.service_id,
        workspace_id=ws.workspace_id,
    )
    rt = OmniToolRuntime(
        registry=unified,
        context=ctx,
        service_id=scope.service_id,
        workspace_id=ws.workspace_id,
        execution_id="run-gap03",
        approvals=auth,
        exclusive_definitions=True,
        pause_on_missing_approval=True,
        side_effects_require_approval=False,
    )

    binding = ConversationWorkspace(workspace_id=ws.workspace_id, conversation_id="conv-gap03")
    tok = current_run_workspace_binding.set(binding)
    scope_tok = current_execution_scope.set(scope)
    try:
        # 1. Without approval -> pauses with ApprovalPause, file untouched
        with pytest.raises(OmniToolError) as exc_info:
            await rt.execute("builtin.workspace_delete_file", {"workspace_id": ws.workspace_id, "path": "obsolete.txt"})
        assert exc_info.value.code == "approval_required"
        assert rt.pending_approval is not None
        assert rt.pending_approval.tool_name == "builtin.workspace_delete_file"

        # 2. Issue verified human approval token for exact args_hash -> resumes & deletes without confirm=True
        args = {"workspace_id": ws.workspace_id, "path": "obsolete.txt"}
        grant = auth.issue_user_approval(
            ctx,
            run_id="run-gap03",
            capability="workspace_delete_file",
            args_hash=approval_args_hash(args),
            approved_by=scope.owner_id,
        )
        rt.approval_grants["builtin.workspace_delete_file"] = grant
        rt.pending_approval = None
        res = await rt.execute("builtin.workspace_delete_file", args)
        res_data = res.get("result") or res.get("data") or res
        assert res_data.get("path") == "obsolete.txt"
    finally:
        current_execution_scope.reset(scope_tok)
        current_run_workspace_binding.reset(tok)


def test_gap04_delivery_gate_normalizes_leading_slash_and_nl_contract() -> None:
    """GAP-04 (CT-04): Natural-language <delivery_contract> enforces actual artifact creation."""
    art = extract_written_artifact(
        {"file": {"path": "/results/exec_brief.md", "relative_path": "results/exec_brief.md", "size_bytes": 24}},
        run_id="run-gap04",
    )
    assert art is not None and art["path"] == "results/exec_brief.md"

    # Missing file -> fail-closed
    state_missing = AgentState(
        run_id="run-gap04",
        messages=[
            GatewayMessage(
                role="assistant",
                content='<delivery_contract>{"required_artifacts":[{"path":"/results/exec_brief.md"}]}</delivery_contract>\nDone.',
            )
        ],
        final_answer="Done.",
    )
    verdict_missing = verify_actual_delivery(state_missing, backing_store={})
    assert verdict_missing.status == "failed"
    assert verdict_missing.outcome == "required_artifact_missing"

    # Present file -> delivered
    class _FakeRT:
        pending_approval = None
        written_artifacts = [{"path": "/results/exec_brief.md", "run_id": "run-gap04"}]
        office = None

    verdict_ok = verify_actual_delivery(
        state_missing,
        shared_runtime=_FakeRT(),
        backing_store={"/results/exec_brief.md": "# Exec Brief\nVerified."},
    )
    assert verdict_ok.status == "completed"
    assert verdict_ok.outcome == "delivered"


@pytest.mark.asyncio
async def test_canvas_dev_gen_and_edit_adapter_blocked_inside_product_run() -> None:
    """FIX-03 Step 2 isolation: Canvas dev preview & runtime edit adapter cannot bypass an active Product run."""
    scope = _scope(owner="step2-canvas", tenant="step2-canvas")
    binding = ConversationWorkspace(workspace_id="ws-canvas", conversation_id="conv-canvas")
    tok = current_run_workspace_binding.set(binding)
    try:
        gen = GenerationService(manager=None, dev_preview=True)  # type: ignore[arg-type]
        with pytest.raises(CanvasError) as exc_gen:
            gen.ensure_dev_preview()
        assert exc_gen.value.context.get("product_run_bypass_blocked") is True

        adapter = RuntimeEditAdapter()
        env = EditEnvelope(
            artifact_id="art-1",
            artifact_type="markdown",
            operation="replace_selection",
            instruction="Rewrite",
            selected_text="Hello",
            base_revision=1,
        )
        with pytest.raises(CanvasError) as exc_edit:
            await adapter.propose_async(env, request={"service_id": "hd2ai-beta"})
        assert exc_edit.value.context.get("product_run_bypass_blocked") is True
    finally:
        current_run_workspace_binding.reset(tok)


@pytest.mark.asyncio
async def test_step2c_existing_file_overwrite_pauses_for_approval_and_resumes() -> None:
    """STEP 2-C: Overwriting an existing workspace file MUST pause with ApprovalPause (never
    silently overwrite), and succeeds only after verified ApprovalAuthority token grant.
    """
    ws_rt = get_workspace_runtime()
    scope = _scope(owner="step2c-overwrite", tenant="step2c-overwrite")
    ws = ws_rt.manager.create_workspace(scope, name="step2c-overwrite")
    ws_rt.manager.upload_file(ws.workspace_id, scope, "report.md", [b"v1"], overwrite=True)

    unified = UnifiedToolRegistry(bridge_legacy=False)
    install_workspace_tools(unified)

    auth = ApprovalAuthority(secret=b"step2c-overwrite-secret-32bytes!")
    ctx = ExecutionContext(
        tenant_id=scope.tenant_id,
        owner_id=scope.owner_id,
        service_id=scope.service_id,
        workspace_id=ws.workspace_id,
    )
    rt = OmniToolRuntime(
        registry=unified,
        context=ctx,
        service_id=scope.service_id,
        workspace_id=ws.workspace_id,
        execution_id="run-step2c-overwrite",
        approvals=auth,
        exclusive_definitions=True,
        pause_on_missing_approval=True,
        side_effects_require_approval=False,
    )

    t1 = current_run_workspace_binding.set(ConversationWorkspace(workspace_id=ws.workspace_id, conversation_id="conv-ov"))
    t2 = current_execution_scope.set(scope)
    args = {"workspace_id": ws.workspace_id, "path": "report.md", "content": "v2 updated"}
    try:
        # 1. Overwrite without approval -> pauses with ApprovalPause
        with pytest.raises(OmniToolError) as exc_info:
            await rt.execute("builtin.workspace_create_file", args)
        assert exc_info.value.code == "approval_required"
        assert rt.pending_approval is not None
        assert rt.pending_approval.tool_name == "builtin.workspace_create_file"

        # 2. Grant verified approval token -> resumes & overwrites cleanly
        grant = auth.issue_user_approval(
            ctx,
            run_id="run-step2c-overwrite",
            capability="workspace_create_file",
            args_hash=approval_args_hash(args),
            approved_by=scope.owner_id,
        )
        rt.approval_grants["builtin.workspace_create_file"] = grant
        rt.pending_approval = None
        out = await rt.execute("builtin.workspace_create_file", args)
        assert out.get("status") == "ok"
        assert any(a["path"] == "report.md" for a in rt.written_artifacts)
    finally:
        current_execution_scope.reset(t2)
        current_run_workspace_binding.reset(t1)
