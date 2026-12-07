"""WO-R35-FIX002-A.2 — HTTP-Entrypoint Phase A Gate Closure Test Suite.

All A2-01..A2-04 requirements and Amendment §1–§3 are verified through authenticated
FastAPI HTTP API entrypoints (``/api/v1/agent/runs``, ``/api/v1/agent/runs/{run_id}``,
``/api/v1/agent/runs/{run_id}/approve``, ``/api/v1/agent/runs/{run_id}/events``)
using real ``WorkspaceManager`` storage (no fake storage substitutes).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
import time
from typing import Any, Dict, List, Optional
import zipfile

import httpx
import pytest

from app.config import settings
from app.core.auth import ExecutionScope
from app.main import app
from app.runtime.runner import runner
from app.schemas.gateway import ModelReply, ToolCall, FunctionCall, ModelUsage
from app.tools.dynamic_discovery import DynamicCapabilityDiscovery
from app.workflow.omni import OmniRuntimeBridge
from app.workflow.omni_tools import OmniToolRuntime
from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec
from app.workflow.safety import ApprovalAuthority, ExecutionContext, approval_args_hash


def _auth_headers(
    *,
    user: str = "alice",
    tenant: str = "tenant-a",
    service: str = "agcore-test",
    role: str = "user",
) -> Dict[str, str]:
    return {
        "X-HD2Lab-User": user,
        "X-HD2Lab-Tenant": tenant,
        "X-HD2Lab-Service": service,
        "X-HD2Lab-Role": role,
    }


def _make_ooxml_docx(body_text: str = "Verified Report") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types/>')
        zf.writestr("word/document.xml", f"<w:document><w:body><w:p>{body_text}</w:p></w:body></w:document>")
    return buf.getvalue()


class _ScriptedGatewayClient:
    """Minimal Gateway client stub with real /limits contract and scripted tool/answer turns."""

    def __init__(
        self,
        responses: List[ModelReply],
        *,
        input_budget_tokens: Optional[int] = 16384,
        limits_error: Optional[Exception] = None,
    ) -> None:
        self.route = "agcore-test"
        self._responses = list(responses)
        self._idx = 0
        self._input_budget = input_budget_tokens
        self._limits_error = limits_error

    async def get_route_limits(self, route: Optional[str] = None) -> Dict[str, Any]:
        if self._limits_error is not None:
            raise self._limits_error
        input_budget = self._input_budget or 16384
        max_out = 4096
        return {
            "route": route or self.route,
            "provider_id": "test-provider",
            "model": "test-model",
            "context_tokens": input_budget + max_out,
            "input_budget_tokens": input_budget,
            "max_output_tokens": max_out,
            "contract_revision": "rev-a2-1",
            "confirmed": True,
        }

    async def execute(self, **kwargs: Any) -> ModelReply:
        if self._idx < len(self._responses):
            resp = self._responses[self._idx]
            self._idx += 1
            return resp
        return ModelReply(
            content="Done.",
            tool_calls=[],
            finish_reason="stop",
            model_label="test-model",
            usage=ModelUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )


async def _wait_for_status(
    client: httpx.AsyncClient,
    run_id: str,
    headers: Dict[str, str],
    targets: set[str],
    timeout: float = 5.0,
) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = await client.get(f"/api/v1/agent/runs/{run_id}", headers=headers)
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last.get("status") in targets:
            return last
        await asyncio.sleep(0.03)
    raise AssertionError(f"Run {run_id} did not reach {targets}; last={last}")


def _parse_sse_events(raw_text: str) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    cur_event: Optional[str] = None
    cur_data: List[str] = []
    for line in raw_text.splitlines():
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            cur_data.append(line.split(":", 1)[1].strip())
        elif line == "" and cur_event is not None:
            payload = {}
            if cur_data:
                try:
                    payload = json.loads("\n".join(cur_data))
                except ValueError:
                    payload = {"raw": "\n".join(cur_data)}
            events.append({"event": cur_event, "data": payload})
            cur_event = None
            cur_data = []
    return events


def _install_trusted_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1,::1,testclient")


def _install_gateway(monkeypatch: pytest.MonkeyPatch, gw: Any) -> None:
    monkeypatch.setattr("app.gateway.client.gateway_client", gw)
    monkeypatch.setattr("app.runtime.graph.gateway_client", gw)
    monkeypatch.setattr("app.runtime.graph.gateway_for_service", lambda service_id, default=None: gw)


def _build_local_agtools_server(recorded_requests: List[Dict[str, Any]]) -> ThreadingHTTPServer:
    """Isolated local HTTP fixture implementing AGTools manifest + GET endpoint (no production bypass)."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            content_len = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(content_len) if content_len > 0 else b""
            recorded_requests.append({
                "method": "GET",
                "path": self.path,
                "content_length": content_len,
                "body": raw_body,
            })
            if self.path == "/api/v1/tools/manifest":
                payload = {
                    "tools": [
                        {
                            "name": "item_lookup",
                            "namespace": "agtools.inventory",
                            "description": "Lookup item by id",
                            "endpoint": {"method": "GET", "path": "/api/v1/items/{item_id}"},
                            "permission": "read",
                            "side_effect": "read",
                            "input_schema": {
                                "type": "object",
                                "properties": {
                                    "item_id": {"type": "string"},
                                    "verbose": {"type": "boolean"},
                                },
                                "required": ["item_id"],
                            },
                        }
                    ]
                }
            elif self.path == "/api/v1/r3/office/capabilities":
                payload = {"capabilities": []}
            elif self.path.startswith("/api/v1/items/42"):
                payload = {"item_id": "42", "status": "ok", "query_path": self.path}
            else:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


# --------------------------------------------------------------------------------------
# A2-01: Dynamic Discovery wired into OmniToolRuntime.ensure_catalogue() + GET query
#        params + normalization stale + transactional commit rollback
# --------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a2_01_http_ensure_catalogue_and_get_query_params(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_trusted_proxy(monkeypatch)
    recorded: List[Dict[str, Any]] = []
    server = _build_local_agtools_server(recorded)
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        # G-01: settings-only injection (zero test flags or URL hardcoding in product code)
        monkeypatch.setattr(settings, "AGTOOLS_ENABLED", True)
        monkeypatch.setattr(settings, "AGTOOLS_URL", f"{base_url}/api/v1")
        monkeypatch.setattr(settings, "AGTOOLS_TIMEOUT_SECONDS", 5.0)

        reg = UnifiedToolRegistry(bridge_legacy=False)
        gw = _ScriptedGatewayClient([
            ModelReply(
                content="",
                tool_calls=[
                    ToolCall(
                        id="tc_get_1",
                        function=FunctionCall(
                            name="agtools.inventory.item_lookup",
                            arguments=json.dumps({"item_id": "42", "verbose": True}),
                        ),
                    )
                ],
                finish_reason="tool_calls",
                model_label="test-model",
                usage=ModelUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
            ),
            ModelReply(
                content="Item 42 lookup succeeded.",
                tool_calls=[],
                finish_reason="stop",
                model_label="test-model",
                usage=ModelUsage(prompt_tokens=25, completion_tokens=10, total_tokens=35),
            ),
        ])
        _install_gateway(monkeypatch, gw)

        class _FakeWorkflowService:
            def __init__(self) -> None:
                from types import SimpleNamespace
                from app.workflow.authorization import RuleEnforcer
                from app.workflow.hooks import HookRegistry
                from app.workflow.ledger import ExecutionLedger

                self.tool_policy = None
                self.runtime = SimpleNamespace(
                    registry=reg,
                    mcp=None,
                    hooks=HookRegistry(),
                    skills=None,
                    rules=RuleEnforcer({}),
                    office=None,
                    approvals=ApprovalAuthority("test-secret-a2-1"),
                    execution_ledger=ExecutionLedger(),
                )

            def office_availability(self) -> Dict[str, Any]:
                return {}

        bridge = OmniRuntimeBridge(_FakeWorkflowService())
        monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/v1/agent/runs",
                headers=_auth_headers(),
                json={"message": "Look up item 42", "stream": False},
            )
            assert resp.status_code == 202, resp.text
            run_id = resp.json()["run_id"]
            final = await _wait_for_status(client, run_id, _auth_headers(), {"completed", "failed"})
            assert final["status"] == "completed", final

        # Verify ensure_catalogue() actually discovered agtools.inventory.item_lookup via HTTP
        assert reg.get("agtools.inventory.item_lookup") is not None
        item_reqs = [r for r in recorded if r["path"].startswith("/api/v1/items/42")]
        assert len(item_reqs) == 1, f"expected 1 GET item request, got {recorded}"
        assert item_reqs[0]["method"] == "GET"
        assert "verbose=true" in item_reqs[0]["path"].lower()
        assert item_reqs[0]["body"] == b""
        assert item_reqs[0]["content_length"] == 0
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_a2_01_normalization_failure_marks_stale_and_commit_failure_rolls_back() -> None:
    from app.workflow.registry import ToolSpecError

    reg = UnifiedToolRegistry(bridge_legacy=False)
    discovery = DynamicCapabilityDiscovery(reg)

    # Seed a valid spec via mocked HTTP transport
    valid_manifest = {
        "tools": [
            {
                "name": "ping",
                "namespace": "agtools.health",
                "description": "Health ping",
                "endpoint": {"method": "GET", "path": "/api/v1/ping"},
                "permission": "read",
                "side_effect": "read",
                "input_schema": {"type": "object", "properties": {}},
            }
        ]
    }
    mode = {"payload": valid_manifest}

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=mode["payload"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        res_ok = await discovery.sync_agtools_from_http(
            "http://agtools.local",
            manifest_path="/api/v1/tools/manifest",
            manifest_group="tools_manifest",
            http_client=http_client,
        )
        assert res_ok.get("synced", 0) >= 1 or reg.get("agtools.health.ping") is not None
        assert reg.get("agtools.health.ping") is not None
        assert reg.agtools_stale_reason is None

        # Normalization failure on malformed manifest payload -> marks stale while preserving existing spec
        mode["payload"] = {"unexpected": "not_a_manifest"}
        with pytest.raises(ToolSpecError):
            await discovery.sync_agtools_from_http(
                "http://agtools.local",
                manifest_path="/api/v1/tools/manifest",
                manifest_group="tools_manifest",
                http_client=http_client,
            )
        assert reg.agtools_stale_reason is not None
        assert "normalize_error" in reg.agtools_stale_reason
        assert reg.get("agtools.health.ping") is not None

    # Mid-commit failure -> atomic rollback to prior snapshot (zero partial leak)
    orig_register = reg.register
    call_count = {"n": 0}

    def _boom_on_second(spec: UnifiedToolSpec, **kwargs: Any) -> Any:
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise RuntimeError("simulated_mid_commit_crash")
        return orig_register(spec, **kwargs)

    reg.register = _boom_on_second  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="simulated_mid_commit_crash"):
        reg.sync_agtools_manifest(
            {
                "tools": [
                    {
                        "name": "first",
                        "namespace": "agtools.tx",
                        "description": "first tool",
                        "endpoint": {"method": "POST", "path": "/api/v1/first"},
                        "permission": "read",
                        "side_effect": "read",
                        "input_schema": {"type": "object", "properties": {}},
                    },
                    {
                        "name": "second",
                        "namespace": "agtools.tx",
                        "description": "second tool",
                        "endpoint": {"method": "POST", "path": "/api/v1/second"},
                        "permission": "read",
                        "side_effect": "read",
                        "input_schema": {"type": "object", "properties": {}},
                    },
                ]
            },
            manifest_group="tools_manifest",
        )
    # Prior snapshot restored; neither partial new spec leaked
    assert reg.get("agtools.health.ping") is not None
    assert reg.get("agtools.tx.first") is None
    assert reg.get("agtools.tx.second") is None
    assert reg.agtools_stale_reason is not None and "commit_rollback" in reg.agtools_stale_reason


# --------------------------------------------------------------------------------------
# A2-02: Zero CONTEXT_BUDGET_TOKENS fallback + provider_contract_ms + fail-closed HTTP
# --------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a2_02_http_run_provider_contract_budget_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_trusted_proxy(monkeypatch)
    monkeypatch.setattr(settings, "AGTOOLS_ENABLED", False)

    # 1. Confirmed provider contract -> effective_input_budget_tokens matches provider & contract_ms recorded
    gw_ok = _ScriptedGatewayClient(
        [ModelReply(content="Budget confirmed.", tool_calls=[], finish_reason="stop", model_label="test-model")],
        input_budget_tokens=18432,
    )
    _install_gateway(monkeypatch, gw_ok)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/api/v1/agent/runs",
            headers=_auth_headers(),
            json={"message": "Hello budget check", "stream": False},
        )
        assert resp.status_code == 202, resp.text
        run_id = resp.json()["run_id"]
        final = await _wait_for_status(client, run_id, _auth_headers(), {"completed", "failed"})
        assert final["status"] == "completed", final
        session = runner.get_session(run_id)
        assert session is not None
        report = session.state.context_report or {}
        assert report["effective_input_budget_tokens"] == report["provider_contract"]["input_budget_tokens"]
        assert report["effective_input_budget_tokens"] != settings.CONTEXT_BUDGET_TOKENS
        assert report["provider_contract"]["confirmed"] is True
        assert isinstance(report["provider_contract_ms"], (int, float))
        assert report["provider_contract_ms"] >= 0.0

        # 2. Unreachable /limits -> fail-closed HTTP 503 (never falls back to CONTEXT_BUDGET_TOKENS)
        gw_down = _ScriptedGatewayClient([], limits_error=RuntimeError("gateway_unreachable"))
        _install_gateway(monkeypatch, gw_down)
        resp_fail = await client.post(
            "/api/v1/agent/runs",
            headers=_auth_headers(),
            json={"message": "Should fail closed", "stream": False},
        )
        assert resp_fail.status_code == 503, resp_fail.text
        assert "provider_contract" in resp_fail.text


# --------------------------------------------------------------------------------------
# A2-03: Full HTTP Approval Lifecycle + Amendment §2 Pre-Execution Revalidation + Deny
# --------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a2_03_http_approval_lifecycle_revalidation_and_deny(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _install_trusted_proxy(monkeypatch)
    monkeypatch.setattr(settings, "AGTOOLS_ENABLED", False)
    monkeypatch.setattr(settings, "WORKSPACE_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_ALLOWED_SERVICES", "agcore-test")

    # Real WorkspaceManager for target revision change check
    from app.workspace.runtime import get_runtime as get_ws_runtime

    ws_mgr = get_ws_runtime().manager
    alice_scope = ExecutionScope(
        authenticated=True,
        auth_source="trusted_proxy",
        tenant_id="tenant-a",
        owner_id="alice",
        service_id="agcore-test",
        role="user",
    )
    ws = ws_mgr.create_workspace(alice_scope, "a2-approval-ws")
    stored_file = ws_mgr.upload_file(ws.workspace_id, alice_scope, "notes.txt", [b"v1 content"], overwrite=True)

    side_effect_counter = {"count": 0}
    approvals = ApprovalAuthority("test-secret-a2-3")

    def _make_bridge() -> OmniRuntimeBridge:
        from types import SimpleNamespace
        from app.workflow.authorization import RuleEnforcer
        from app.workflow.hooks import HookRegistry
        from app.workflow.ledger import ExecutionLedger

        reg = UnifiedToolRegistry(bridge_legacy=False)

        async def _write_handler(**kwargs: Any) -> Dict[str, Any]:
            side_effect_counter["count"] += 1
            return {"status": "written", "file_id": stored_file.file_id, "revision": stored_file.revision}

        reg.register(
            UnifiedToolSpec(
                name="dangerous_write",
                namespace="custom",
                capability="custom.dangerous_write",
                description="Write with approval required",
                source="builtin",
                permission="write",
                side_effect="write",
                approval_required=True,
                input_schema={
                    "type": "object",
                    "properties": {"file_id": {"type": "string"}, "note": {"type": "string"}},
                    "required": ["file_id", "note"],
                },
            ),
            handler=_write_handler,
            supersede=True,
        )

        class _Svc:
            tool_policy = None
            runtime = SimpleNamespace(
                registry=reg,
                mcp=None,
                hooks=HookRegistry(),
                skills=None,
                rules=RuleEnforcer({}),
                office=None,
                approvals=approvals,
                execution_ledger=ExecutionLedger(),
            )

            def office_availability(self) -> Dict[str, Any]:
                return {}

        return OmniRuntimeBridge(_Svc())

    bridge = _make_bridge()
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)

    gw = _ScriptedGatewayClient([
        ModelReply(
            content="",
            tool_calls=[
                ToolCall(
                    id="tc_approve_1",
                    function=FunctionCall(
                        name="custom.dangerous_write",
                        arguments=json.dumps({"file_id": stored_file.file_id, "note": "apply change"}),
                    ),
                )
            ],
            finish_reason="tool_calls",
            model_label="test-model",
        ),
        ModelReply(
            content="Write completed after approval.",
            tool_calls=[],
            finish_reason="stop",
            model_label="test-model",
        ),
    ])
    _install_gateway(monkeypatch, gw)

    alice_headers = _auth_headers(user="alice", tenant="tenant-a")
    bob_headers = _auth_headers(user="bob", tenant="tenant-b")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Start run via HTTP -> pauses in awaiting_approval with 0 side effects
        resp = await client.post(
            "/api/v1/agent/runs",
            headers=alice_headers,
            json={"message": "Write note", "workspace_id": ws.workspace_id, "stream": False},
        )
        assert resp.status_code == 202, resp.text
        run_id = resp.json()["run_id"]
        paused = await _wait_for_status(client, run_id, alice_headers, {"awaiting_approval", "failed"})
        assert paused["status"] == "awaiting_approval", paused
        assert side_effect_counter["count"] == 0

        # SSE replay while paused returns run.awaiting_approval cleanly
        sse_paused = await client.get(f"/api/v1/agent/runs/{run_id}/events", headers=alice_headers)
        assert sse_paused.status_code == 200
        paused_events = [e["event"] for e in _parse_sse_events(sse_paused.text)]
        assert "run.awaiting_approval" in paused_events

        # 2. Cross-tenant approve -> 403, 0 side effects
        r_cross = await client.post(
            f"/api/v1/agent/runs/{run_id}/approve",
            headers=bob_headers,
            json={"decision": "approve"},
        )
        assert r_cross.status_code == 403, r_cross.text
        assert side_effect_counter["count"] == 0

        # 3. Forged token -> 403, 0 side effects
        r_forged = await client.post(
            f"/api/v1/agent/runs/{run_id}/approve",
            headers=alice_headers,
            json={"decision": "approve", "approval_token": {"approval_id": "fake", "signature": "bad"}},
        )
        assert r_forged.status_code == 403, r_forged.text
        assert side_effect_counter["count"] == 0

        # 4. Expired token -> 403, 0 side effects
        sess = runner.get_session(run_id)
        assert sess is not None and sess.state.shared_runtime is not None
        pending = sess.state.shared_runtime.pending_approval
        assert pending is not None
        expired_tok = approvals.issue_user_approval(
            sess.state.shared_runtime.context,
            approved_by="alice",
            run_id=run_id,
            capability="custom.dangerous_write",
            args_hash=pending.args_hash,
            ttl_seconds=1,
        ).model_copy(update={"expires_at": datetime.now(timezone.utc) - timedelta(seconds=10)})
        # Re-sign expired token so expiry (not signature) triggers rejection
        expired_tok = expired_tok.model_copy(update={"signature": approvals._sign(expired_tok)})
        r_expired = await client.post(
            f"/api/v1/agent/runs/{run_id}/approve",
            headers=alice_headers,
            json={"decision": "approve", "approval_token": expired_tok.model_dump(mode="json")},
        )
        assert r_expired.status_code == 403, r_expired.text
        assert "expired_approval" in r_expired.text
        assert side_effect_counter["count"] == 0

        # 5. Target revision changed while paused -> 409, 0 side effects
        r_rev = await client.post(
            f"/api/v1/agent/runs/{run_id}/approve",
            headers=alice_headers,
            json={"decision": "approve", "expected_target_revision": stored_file.revision + 99},
        )
        assert r_rev.status_code == 409, r_rev.text
        assert "target_revision_changed" in r_rev.text
        assert side_effect_counter["count"] == 0

        # 6. args_hash mismatch -> 409, 0 side effects
        r_hash = await client.post(
            f"/api/v1/agent/runs/{run_id}/approve",
            headers=alice_headers,
            json={"decision": "approve", "expected_args_hash": "sha256:wrong"},
        )
        assert r_hash.status_code == 409, r_hash.text
        assert side_effect_counter["count"] == 0

        # 6b. contract_revision mismatch -> 409, 0 side effects
        r_crev = await client.post(
            f"/api/v1/agent/runs/{run_id}/approve",
            headers=alice_headers,
            json={"decision": "approve", "expected_contract_revision": "stale-contract-rev"},
        )
        assert r_crev.status_code == 409, r_crev.text
        assert "contract_revision_changed" in r_crev.text
        assert side_effect_counter["count"] == 0

        # 7. Valid human approve -> 200 JSON + SSE resubscribe/replay on same run_id + strictly 1 side effect
        cur_contract_rev = ((sess.state.context_report or {}).get("provider_contract") or {}).get("contract_revision")
        approve_payload: Dict[str, Any] = {
            "decision": "approve",
            "expected_args_hash": pending.args_hash,
            "expected_target_revision": stored_file.revision,
        }
        if cur_contract_rev is not None:
            approve_payload["expected_contract_revision"] = str(cur_contract_rev)
        r_ok = await client.post(
            f"/api/v1/agent/runs/{run_id}/approve",
            headers=alice_headers,
            json=approve_payload,
        )
        assert r_ok.status_code == 200, r_ok.text
        body_ok = r_ok.json()
        assert body_ok["run_id"] == run_id
        assert body_ok["decision"] == "approve"
        assert body_ok["stream_url"] == f"/api/v1/agent/runs/{run_id}/events"

        done = await _wait_for_status(client, run_id, alice_headers, {"completed", "failed"})
        assert done["status"] == "completed", done
        assert side_effect_counter["count"] == 1

        sse_done = await client.get(f"/api/v1/agent/runs/{run_id}/events", headers=alice_headers)
        assert sse_done.status_code == 200
        done_events = [e["event"] for e in _parse_sse_events(sse_done.text)]
        assert "run.awaiting_approval" in done_events
        assert "run.completed" in done_events

        # 8. Duplicate approve on already-completed run -> 409, still strictly 1 side effect
        r_dup = await client.post(
            f"/api/v1/agent/runs/{run_id}/approve",
            headers=alice_headers,
            json={"decision": "approve"},
        )
        assert r_dup.status_code == 409, r_dup.text
        assert side_effect_counter["count"] == 1

        # 9. Deny path: new run pauses -> decision="deny" -> cancelled with 0 additional side effects
        gw_deny = _ScriptedGatewayClient([
            ModelReply(
                content="",
                tool_calls=[
                    ToolCall(
                        id="tc_deny_1",
                        function=FunctionCall(
                            name="custom.dangerous_write",
                            arguments=json.dumps({"file_id": stored_file.file_id, "note": "deny me"}),
                        ),
                    )
                ],
                finish_reason="tool_calls",
                model_label="test-model",
            )
        ])
        _install_gateway(monkeypatch, gw_deny)
        r_start2 = await client.post(
            "/api/v1/agent/runs",
            headers=alice_headers,
            json={"message": "Write note 2", "workspace_id": ws.workspace_id, "stream": False},
        )
        assert r_start2.status_code == 202
        run_id2 = r_start2.json()["run_id"]
        await _wait_for_status(client, run_id2, alice_headers, {"awaiting_approval"})
        r_deny = await client.post(
            f"/api/v1/agent/runs/{run_id2}/approve",
            headers=alice_headers,
            json={"decision": "deny", "reason": "operator_rejected"},
        )
        assert r_deny.status_code == 200, r_deny.text
        assert r_deny.json()["status"] == "cancelled"
        assert side_effect_counter["count"] == 1
        sse_cancel = await client.get(f"/api/v1/agent/runs/{run_id2}/events", headers=alice_headers)
        assert "run.cancelled" in [e["event"] for e in _parse_sse_events(sse_cancel.text)]


# --------------------------------------------------------------------------------------
# A2-04: Real WorkspaceManager iter_file byte read-back + Explicit & Natural-Language
#        required_artifacts + Prior-run rejection + General chat (no forced artifact)
# --------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a2_04_http_real_workspace_artifacts_and_general_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_trusted_proxy(monkeypatch)
    monkeypatch.setattr(settings, "AGTOOLS_ENABLED", False)
    monkeypatch.setattr(settings, "WORKSPACE_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_ALLOWED_SERVICES", "agcore-test")

    from types import SimpleNamespace
    from app.workflow.authorization import RuleEnforcer
    from app.workflow.hooks import HookRegistry
    from app.workflow.ledger import ExecutionLedger
    from app.workspace.runtime import get_runtime as get_ws_runtime

    ws_mgr = get_ws_runtime().manager
    alice_scope = ExecutionScope(
        authenticated=True,
        auth_source="trusted_proxy",
        tenant_id="tenant-a",
        owner_id="alice",
        service_id="agcore-test",
        role="user",
    )
    ws = ws_mgr.create_workspace(alice_scope, "a2-delivery-ws")

    write_mode = {"kind": "valid_docx"}
    reg = UnifiedToolRegistry(bridge_legacy=False)

    async def _ws_write_artifact(**kwargs: Any) -> Dict[str, Any]:
        filename = str(kwargs["filename"])
        if write_mode["kind"] == "valid_docx":
            data = _make_ooxml_docx("Quarterly Summary")
        elif write_mode["kind"] == "corrupt_docx":
            data = b"NOT A REAL ZIP OR DOCX"
        elif write_mode["kind"] == "valid_json":
            data = json.dumps({"ok": True, "metric": 42}).encode("utf-8")
        else:
            data = b"plain text"
        saved = ws_mgr.upload_file(ws.workspace_id, alice_scope, filename, [data], overwrite=True)
        out = {
            "file_id": saved.file_id,
            "path": saved.relative_path or saved.path.lstrip("/"),
            "revision": saved.revision,
            "format": filename.rsplit(".", 1)[-1].lower(),
        }
        if write_mode["kind"] == "wrong_run_id":
            out["run_id"] = "run-prior-other-run"
        return out

    reg.register(
        UnifiedToolSpec(
            name="write_doc",
            namespace="workspace_ops",
            capability="workspace_ops.write_doc",
            description="Write artifact into real WorkspaceManager",
            source="builtin",
            permission="write",
            side_effect="write",
            approval_required=False,
            input_schema={
                "type": "object",
                "properties": {"filename": {"type": "string"}},
                "required": ["filename"],
            },
        ),
        handler=_ws_write_artifact,
        supersede=True,
    )

    class _Svc:
        tool_policy = None
        runtime = SimpleNamespace(
            registry=reg,
            mcp=None,
            hooks=HookRegistry(),
            skills=None,
            rules=RuleEnforcer({}),
            office=None,
            approvals=ApprovalAuthority("test-secret-a2-4"),
            execution_ledger=ExecutionLedger(),
        )

        def office_availability(self) -> Dict[str, Any]:
            return {}

    bridge = OmniRuntimeBridge(_Svc())
    # Allow non-approval-gated write in this A2-04 delivery test
    orig_build = bridge.build_tool_runtime

    def _build_no_side_effect_gate(*args: Any, **kwargs: Any) -> OmniToolRuntime:
        rt = orig_build(*args, **kwargs)
        rt.side_effects_require_approval = False
        return rt

    bridge.build_tool_runtime = _build_no_side_effect_gate  # type: ignore[method-assign]
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)

    alice_headers = _auth_headers(user="alice", tenant="tenant-a")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Explicit required_artifacts + valid OOXML .docx stored in REAL WorkspaceManager -> PASS
        write_mode["kind"] = "valid_docx"
        _install_gateway(
            monkeypatch,
            _ScriptedGatewayClient([
                ModelReply(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc_doc_1",
                            function=FunctionCall(
                                name="workspace_ops.write_doc",
                                arguments=json.dumps({"filename": "report.docx"}),
                            ),
                        )
                    ],
                    finish_reason="tool_calls",
                    model_label="test-model",
                ),
                ModelReply(content="Saved report.docx.", tool_calls=[], finish_reason="stop", model_label="test-model"),
            ]),
        )
        r1 = await client.post(
            "/api/v1/agent/runs",
            headers=alice_headers,
            json={
                "message": "Create report.docx",
                "workspace_id": ws.workspace_id,
                "required_artifacts": [{"path": "report.docx", "format": "docx"}],
                "stream": False,
            },
        )
        assert r1.status_code == 202, r1.text
        run1 = r1.json()["run_id"]
        done1 = await _wait_for_status(client, run1, alice_headers, {"completed", "failed"})
        assert done1["status"] == "completed", done1
        s1 = runner.get_session(run1)
        assert s1 is not None and s1.state.delivery_verdict is not None
        assert len(s1.state.delivery_verdict["verified_artifacts"]) == 1
        assert s1.state.delivery_verdict["verified_artifacts"][0]["run_id"] == run1

        # 2. Explicit required_artifacts + corrupt .docx in REAL WorkspaceManager -> FAIL
        write_mode["kind"] = "corrupt_docx"
        _install_gateway(
            monkeypatch,
            _ScriptedGatewayClient([
                ModelReply(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc_doc_bad",
                            function=FunctionCall(
                                name="workspace_ops.write_doc",
                                arguments=json.dumps({"filename": "broken.docx"}),
                            ),
                        )
                    ],
                    finish_reason="tool_calls",
                    model_label="test-model",
                ),
                ModelReply(content="Saved broken.docx.", tool_calls=[], finish_reason="stop", model_label="test-model"),
            ]),
        )
        r2 = await client.post(
            "/api/v1/agent/runs",
            headers=alice_headers,
            json={
                "message": "Create broken.docx",
                "workspace_id": ws.workspace_id,
                "required_artifacts": [{"path": "broken.docx", "format": "docx"}],
                "stream": False,
            },
        )
        assert r2.status_code == 202
        done2 = await _wait_for_status(client, r2.json()["run_id"], alice_headers, {"completed", "failed"})
        assert done2["status"] == "failed", done2
        assert "artifact_invalid_zip" in (done2.get("error") or {}).get("message", "")

        # 3. Natural-language deliverable request (NO required_artifacts in API payload):
        #    LLM emits structured <delivery_contract> but does NOT write file -> FAIL
        _install_gateway(
            monkeypatch,
            _ScriptedGatewayClient([
                ModelReply(
                    content='I will deliver summary.json. <delivery_contract>{"required_artifacts":[{"path":"summary.json","format":"json"}]}</delivery_contract>',
                    tool_calls=[],
                    finish_reason="stop",
                    model_label="test-model",
                )
            ]),
        )
        r3 = await client.post(
            "/api/v1/agent/runs",
            headers=alice_headers,
            json={"message": "요약 결과를 summary.json 파일로 만들어줘", "workspace_id": ws.workspace_id, "stream": False},
        )
        assert r3.status_code == 202
        done3 = await _wait_for_status(client, r3.json()["run_id"], alice_headers, {"completed", "failed"})
        assert done3["status"] == "failed", done3
        assert "required_artifact_missing:summary.json" in (done3.get("error") or {}).get("message", "")

        # 4. Prior-run artifact (mismatched run_id) cannot satisfy current run -> FAIL
        write_mode["kind"] = "wrong_run_id"
        _install_gateway(
            monkeypatch,
            _ScriptedGatewayClient([
                ModelReply(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc_prior",
                            function=FunctionCall(
                                name="workspace_ops.write_doc",
                                arguments=json.dumps({"filename": "stale.txt"}),
                            ),
                        )
                    ],
                    finish_reason="tool_calls",
                    model_label="test-model",
                ),
                ModelReply(content="Reused old file.", tool_calls=[], finish_reason="stop", model_label="test-model"),
            ]),
        )
        r4 = await client.post(
            "/api/v1/agent/runs",
            headers=alice_headers,
            json={
                "message": "Create stale.txt",
                "workspace_id": ws.workspace_id,
                "required_artifacts": [{"path": "stale.txt", "format": "txt"}],
                "stream": False,
            },
        )
        assert r4.status_code == 202
        done4 = await _wait_for_status(client, r4.json()["run_id"], alice_headers, {"completed", "failed"})
        assert done4["status"] == "failed", done4
        assert "artifact_run_id_mismatch" in (done4.get("error") or {}).get("message", "")

        # 5. General chat (no required_artifacts, no <delivery_contract>) -> PASS without forcing artifact
        _install_gateway(
            monkeypatch,
            _ScriptedGatewayClient([
                ModelReply(
                    content="안녕하세요! 무엇을 도와드릴까요?",
                    tool_calls=[],
                    finish_reason="stop",
                    model_label="test-model",
                )
            ]),
        )
        r5 = await client.post(
            "/api/v1/agent/runs",
            headers=alice_headers,
            json={"message": "안녕하세요, 오늘 날씨 어때요?", "stream": False},
        )
        assert r5.status_code == 202
        done5 = await _wait_for_status(client, r5.json()["run_id"], alice_headers, {"completed", "failed"})
        assert done5["status"] == "completed", done5


# --------------------------------------------------------------------------------------
# RC-01: Actual AGPilot0006 (231197a) r3/office/capabilities contract compatibility &
#        per-group stale isolation (no invented fixture-only manifest schema)
# --------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rc01_actual_agtools_r3_office_manifest_and_group_stale_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RC-01: Load actual AGPilot0006 r3_office PROVIDED contract (capability without name,
    string endpoint + method) and verify HTTP product entrypoint + per-group stale isolation.
    """
    from pathlib import Path
    import importlib.util

    _install_trusted_proxy(monkeypatch)

    # Load actual PROVIDED dict directly from AGPilot0006 source if available in workspace
    import os

    env_agtools = os.environ.get("AGTOOLS_REPO_ROOT")
    agtools_r3_path = (
        Path(env_agtools) / "app" / "api" / "v1" / "r3_office.py"
        if env_agtools
        else Path(__file__).resolve().parents[2] / "AGPilot0006" / "app" / "api" / "v1" / "r3_office.py"
    )
    assert agtools_r3_path.exists(), f"AGPilot0006 r3_office.py not found at {agtools_r3_path}"
    # Parse PROVIDED literal safely via AST (zero side effects or cross-repo runtime import coupling)
    import ast

    tree = ast.parse(agtools_r3_path.read_text(encoding="utf-8"))
    provided_dict: Optional[Dict[str, Any]] = None
    contract_val = "r3-office/v1"
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "PROVIDED":
            # Evaluate constant dict with R3_OFFICE_CONTRACT substituted
            src = ast.unparse(node.value).replace("R3_OFFICE_CONTRACT", repr(contract_val))
            provided_dict = ast.literal_eval(src)
            break
    assert isinstance(provided_dict, dict) and "office.xlsx.analyze" in provided_dict

    actual_r3_office_payload = {
        "contract": contract_val,
        "service": "agtools",
        "capabilities": [{"capability": name, **detail} for name, detail in provided_dict.items()],
        "elsewhere": [
            {"capability": "workspace.rag.search", "service": "agcore"},
            {"capability": "workspace.file.write", "service": "agcore"},
        ],
    }

    recorded: List[Dict[str, Any]] = []
    manifest_mode = {"tools_status": 500}

    class _ActualAGToolsHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/v1/tools/manifest":
                if manifest_mode["tools_status"] != 200:
                    self.send_response(manifest_mode["tools_status"])
                    self.end_headers()
                    return
                body = json.dumps({"version": "1.0.0", "tools": []}).encode("utf-8")
            elif self.path == "/api/v1/r3/office/capabilities":
                body = json.dumps(actual_r3_office_payload).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            recorded.append({"method": "POST", "path": self.path, "json": json.loads(raw.decode("utf-8"))})
            body = json.dumps({"capability": "office.xlsx.analyze", "ok": True, "data": {"row_count": 37}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _ActualAGToolsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(settings, "AGTOOLS_ENABLED", True)
        monkeypatch.setattr(settings, "AGTOOLS_URL", f"http://127.0.0.1:{server.server_port}/api/v1")
        monkeypatch.setattr(settings, "AGTOOLS_TIMEOUT_SECONDS", 5.0)

        reg = UnifiedToolRegistry(bridge_legacy=False)
        gw = _ScriptedGatewayClient([
            ModelReply(
                content="",
                tool_calls=[
                    ToolCall(
                        id="tc_xlsx_1",
                        function=FunctionCall(
                            name="office.xlsx.analyze",
                            arguments=json.dumps({"file_ref": "budget.xlsx", "operations": ["summary"]}),
                        ),
                    )
                ],
                finish_reason="tool_calls",
                model_label="test-model",
            ),
            ModelReply(content="Row count is 37.", tool_calls=[], finish_reason="stop", model_label="test-model"),
        ])
        _install_gateway(monkeypatch, gw)

        from types import SimpleNamespace
        from app.workflow.authorization import RuleEnforcer
        from app.workflow.hooks import HookRegistry
        from app.workflow.ledger import ExecutionLedger

        class _Svc:
            tool_policy = None
            runtime = SimpleNamespace(
                registry=reg,
                mcp=None,
                hooks=HookRegistry(),
                skills=None,
                rules=RuleEnforcer({}),
                office=None,
                approvals=ApprovalAuthority("test-secret-rc01"),
                execution_ledger=ExecutionLedger(),
            )

            def office_availability(self) -> Dict[str, Any]:
                return {}

        bridge = OmniRuntimeBridge(_Svc())
        monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/v1/agent/runs",
                headers=_auth_headers(),
                json={"message": "Analyze budget.xlsx", "stream": False},
            )
            assert resp.status_code == 202, resp.text
            done = await _wait_for_status(client, resp.json()["run_id"], _auth_headers(), {"completed", "failed"})
            assert done["status"] == "completed", done

        # Actual r3/office/capabilities entries normalized & registered cleanly
        assert reg.get("office.xlsx.analyze") is not None
        assert reg.get("office.docx.compare") is not None
        assert reg.get("office.pptx.generate") is not None
        assert reg.endpoint_for("office.xlsx.analyze") == {
            "method": "POST",
            "path": "/api/v1/xlsx/analyze",
            "timeout_seconds": 30.0,
        }
        # Per-group stale isolation: tools_manifest (HTTP 500) stayed stale even after r3_office succeeded!
        assert reg.group_stale_reason("tools_manifest") is not None
        assert reg.group_stale_reason("r3_office") is None
        assert reg.tool_stale_reason("office.xlsx.analyze") is None
        assert len(recorded) == 1 and recorded[0]["path"] == "/api/v1/xlsx/analyze"
    finally:
        server.shutdown()
        server.server_close()


# --------------------------------------------------------------------------------------
# RC-02: Server-side approval revalidation without client fields + cancel while paused
# --------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rc02_server_side_revalidation_without_client_fields_and_cancel_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_trusted_proxy(monkeypatch)
    monkeypatch.setattr(settings, "AGTOOLS_ENABLED", False)
    monkeypatch.setattr(settings, "WORKSPACE_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_ALLOWED_SERVICES", "agcore-test")

    from types import SimpleNamespace
    from app.workflow.authorization import RuleEnforcer
    from app.workflow.hooks import HookRegistry
    from app.workflow.ledger import ExecutionLedger
    from app.workspace.runtime import get_runtime as get_ws_runtime

    ws_mgr = get_ws_runtime().manager
    alice_scope = ExecutionScope(
        authenticated=True,
        auth_source="trusted_proxy",
        tenant_id="tenant-a",
        owner_id="alice",
        service_id="agcore-test",
        role="user",
    )
    ws = ws_mgr.create_workspace(alice_scope, "rc02-ws")
    stored = ws_mgr.upload_file(ws.workspace_id, alice_scope, "target.txt", [b"rev-1"], overwrite=True)
    assert stored.revision == 1

    side_effects = {"count": 0}
    reg = UnifiedToolRegistry(bridge_legacy=False)

    async def _mutating_op(**kwargs: Any) -> Dict[str, Any]:
        side_effects["count"] += 1
        return {"file_id": stored.file_id, "status": "ok"}

    reg.register(
        UnifiedToolSpec(
            name="mutate_file",
            namespace="custom",
            capability="custom.mutate_file",
            description="Approval-gated file mutation",
            source="builtin",
            permission="write",
            side_effect="write",
            approval_required=True,
            input_schema={
                "type": "object",
                "properties": {"file_id": {"type": "string"}},
                "required": ["file_id"],
            },
        ),
        handler=_mutating_op,
        supersede=True,
    )

    class _Svc:
        tool_policy = None
        runtime = SimpleNamespace(
            registry=reg,
            mcp=None,
            hooks=HookRegistry(),
            skills=None,
            rules=RuleEnforcer({}),
            office=None,
            approvals=ApprovalAuthority("test-secret-rc02"),
            execution_ledger=ExecutionLedger(),
        )

        def office_availability(self) -> Dict[str, Any]:
            return {}

    bridge = OmniRuntimeBridge(_Svc())
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)
    _install_gateway(
        monkeypatch,
        _ScriptedGatewayClient([
            ModelReply(
                content="",
                tool_calls=[
                    ToolCall(
                        id="tc_rc02",
                        function=FunctionCall(
                            name="custom.mutate_file",
                            arguments=json.dumps({"file_id": stored.file_id}),
                        ),
                    )
                ],
                finish_reason="tool_calls",
                model_label="test-model",
            ),
        ]),
    )

    alice_headers = _auth_headers(user="alice", tenant="tenant-a")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r = await client.post(
            "/api/v1/agent/runs",
            headers=alice_headers,
            json={"message": "Mutate target", "workspace_id": ws.workspace_id, "stream": False},
        )
        assert r.status_code == 202
        run_id = r.json()["run_id"]
        await _wait_for_status(client, run_id, alice_headers, {"awaiting_approval"})

        # Mutate the workspace file while paused -> revision advances 1 -> 2
        updated_file = ws_mgr.upload_file(ws.workspace_id, alice_scope, "target.txt", [b"rev-2"], overwrite=True)
        assert updated_file.revision == 2

        # Client OMITS all optional expected_* fields -> server MUST STILL block with 409!
        r_bypass = await client.post(
            f"/api/v1/agent/runs/{run_id}/approve",
            headers=alice_headers,
            json={"decision": "approve"},
        )
        assert r_bypass.status_code == 409, r_bypass.text
        assert "target_revision_changed" in r_bypass.text
        assert side_effects["count"] == 0

        # Normal Cancel API while in AWAITING_APPROVAL -> 200 cancelled, 0 side effects!
        r_cancel = await client.post(f"/api/v1/agent/runs/{run_id}/cancel", headers=alice_headers)
        assert r_cancel.status_code == 200, r_cancel.text
        assert r_cancel.json()["status"] == "cancelled"
        assert side_effects["count"] == 0
        sse = await client.get(f"/api/v1/agent/runs/{run_id}/events", headers=alice_headers)
        assert "run.cancelled" in [e["event"] for e in _parse_sse_events(sse.text)]


# --------------------------------------------------------------------------------------
# RC-03: Ordinary product prompt carries delivery_contract instruction, malformed
#        contract fails closed, and same-tool unrelated artifact does NOT count as recovery
# --------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rc03_delivery_contract_malformed_and_requirement_bound_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_trusted_proxy(monkeypatch)
    monkeypatch.setattr(settings, "AGTOOLS_ENABLED", False)
    monkeypatch.setattr(settings, "WORKSPACE_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_ALLOWED_SERVICES", "agcore-test")

    from types import SimpleNamespace
    from app.workflow.authorization import RuleEnforcer
    from app.workflow.hooks import HookRegistry
    from app.workflow.ledger import ExecutionLedger
    from app.workspace.runtime import get_runtime as get_ws_runtime

    ws_mgr = get_ws_runtime().manager
    alice_scope = ExecutionScope(
        authenticated=True,
        auth_source="trusted_proxy",
        tenant_id="tenant-a",
        owner_id="alice",
        service_id="agcore-test",
        role="user",
    )
    ws = ws_mgr.create_workspace(alice_scope, "rc03-ws")

    reg = UnifiedToolRegistry(bridge_legacy=False)

    async def _write_or_fail(**kwargs: Any) -> Dict[str, Any]:
        fn = str(kwargs["filename"])
        if fn == "target.docx":
            raise RuntimeError("disk_write_error")
        saved = ws_mgr.upload_file(ws.workspace_id, alice_scope, fn, [b"unrelated text"], overwrite=True)
        return {
            "file_id": saved.file_id,
            "path": saved.relative_path or saved.path.lstrip("/"),
            "revision": saved.revision,
            "format": fn.rsplit(".", 1)[-1].lower(),
        }

    reg.register(
        UnifiedToolSpec(
            name="write_doc",
            namespace="workspace_ops",
            capability="workspace_ops.write_doc",
            description="Write file into WorkspaceManager",
            source="builtin",
            permission="write",
            side_effect="write",
            approval_required=False,
            input_schema={
                "type": "object",
                "properties": {"filename": {"type": "string"}},
                "required": ["filename"],
            },
        ),
        handler=_write_or_fail,
        supersede=True,
    )

    class _Svc:
        tool_policy = None
        runtime = SimpleNamespace(
            registry=reg,
            mcp=None,
            hooks=HookRegistry(),
            skills=None,
            rules=RuleEnforcer({}),
            office=None,
            approvals=ApprovalAuthority("test-secret-rc03"),
            execution_ledger=ExecutionLedger(),
        )

        def office_availability(self) -> Dict[str, Any]:
            return {}

    bridge = OmniRuntimeBridge(_Svc())
    orig_build = bridge.build_tool_runtime

    def _no_gate(*args: Any, **kwargs: Any) -> OmniToolRuntime:
        rt = orig_build(*args, **kwargs)
        rt.side_effects_require_approval = False
        return rt

    bridge.build_tool_runtime = _no_gate  # type: ignore[method-assign]
    monkeypatch.setattr("app.workflow.omni.get_omni_bridge", lambda create=False: bridge)

    alice_headers = _auth_headers(user="alice", tenant="tenant-a")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Malformed <delivery_contract> MUST fail closed (never silently ignored as normal completion)
        _install_gateway(
            monkeypatch,
            _ScriptedGatewayClient([
                ModelReply(
                    content="Report ready. <delivery_contract>{malformed_json</delivery_contract>",
                    tool_calls=[],
                    finish_reason="stop",
                    model_label="test-model",
                )
            ]),
        )
        r_bad = await client.post(
            "/api/v1/agent/runs",
            headers=alice_headers,
            json={"message": "Create a report", "workspace_id": ws.workspace_id, "stream": False},
        )
        assert r_bad.status_code == 202
        run_bad = r_bad.json()["run_id"]
        done_bad = await _wait_for_status(client, run_bad, alice_headers, {"completed", "failed"})
        assert done_bad["status"] == "failed", done_bad
        assert "delivery_contract_invalid" in (done_bad.get("error") or {}).get("code", "")
        # Also verify ordinary product system prompt includes the <delivery_contract> harness instruction
        sess_bad = runner.get_session(run_bad)
        assert sess_bad is not None
        assert "<delivery_contract>" in (sess_bad.state.messages[0].content or "")

        # 2. Failed write on target.docx followed by same-tool write on unrelated.txt MUST NOT count as recovery
        _install_gateway(
            monkeypatch,
            _ScriptedGatewayClient([
                ModelReply(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc_fail_target",
                            function=FunctionCall(
                                name="workspace_ops.write_doc",
                                arguments=json.dumps({"filename": "target.docx"}),
                            ),
                        )
                    ],
                    finish_reason="tool_calls",
                    model_label="test-model",
                ),
                ModelReply(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc_ok_unrelated",
                            function=FunctionCall(
                                name="workspace_ops.write_doc",
                                arguments=json.dumps({"filename": "unrelated.txt"}),
                            ),
                        )
                    ],
                    finish_reason="tool_calls",
                    model_label="test-model",
                ),
                ModelReply(content="Done.", tool_calls=[], finish_reason="stop", model_label="test-model"),
            ]),
        )
        r_rec = await client.post(
            "/api/v1/agent/runs",
            headers=alice_headers,
            json={"message": "Write target.docx", "workspace_id": ws.workspace_id, "stream": False},
        )
        assert r_rec.status_code == 202
        done_rec = await _wait_for_status(client, r_rec.json()["run_id"], alice_headers, {"completed", "failed"})
        assert done_rec["status"] == "failed", done_rec
        assert (done_rec.get("error") or {}).get("code") == "tool_failed_unrecovered"
