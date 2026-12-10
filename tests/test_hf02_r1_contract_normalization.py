"""WO-B01-INT04-HF02-R1: model identifier contract (C1) and agent-execution readiness (C2).

All model runtimes are httpx MockTransport doubles: no provider or network call.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import agent as agent_api
from app.gateway.client import AIGatewayClient
from app.schemas.gateway import GatewayMessage

HEADERS = {
    "X-HD2Lab-Service": "agcore-test",
    "X-HD2Lab-Tenant": "default_tenant",
    "X-HD2Lab-User": "default_user",
    "X-HD2Lab-Role": "user",
}


def _client(route: str, handler, monkeypatch, *, mock_mode: bool = False) -> AIGatewayClient:
    client = AIGatewayClient(
        base_url="http://127.0.0.1:9999",
        socket_path="/nonexistent/no-gateway.sock",
        token="tok",
        route=route,
        mock_mode=mock_mode,
    )
    monkeypatch.setattr(client, "_get_transport", lambda: httpx.MockTransport(handler))
    return client


def _completion() -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}


# -- C1: the route id is never sent as a model id -------------------------------------------------

@pytest.mark.parametrize("route", ["provider-adapter", "hd2ai-beta"])
def test_chat_body_carries_no_model_identifier(route, monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=_completion())

    client = _client(route, handler, monkeypatch)
    content, _calls, _finish = asyncio.run(client.execute([GatewayMessage(role="user", content="hi")]))
    assert content == "ok"
    path, body = seen[0]
    assert path == f"/internal/{route}/chat/completions"  # route travels in the URL only
    assert "model" not in body  # runtime applies the route's assigned model
    assert body["messages"][0]["content"] == "hi"


# -- C2: Desktop adapter readiness comes from the adapter's own /ready verdict --------------------

def _adapter(chat_route: dict | None, *, limits_status: int = 200, ready_status: int | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/internal/provider-adapter/status":
            return httpx.Response(404, json={"detail": "Not Found"})
        if path == "/health":
            return httpx.Response(200, json={"ok": True})
        if path == "/ready":
            if chat_route is None:
                return httpx.Response(404)
            ok = chat_route.get("ready", False)
            return httpx.Response(ready_status or (200 if ok else 503),
                                  json={"ready": ok, "routes": {"chat": chat_route,
                                                                "embedding": {"assigned": False, "ready": False,
                                                                              "reason": "model_not_assigned"}}})
        if path == "/internal/provider-adapter/limits":
            if limits_status != 200:
                return httpx.Response(limits_status, json={"detail": "model_not_assigned"})
            return httpx.Response(200, json={"model": "up-model", "model_label": "chat-a",
                                             "context_tokens": 32768, "max_output_tokens": 4096,
                                             "reasoning_effort": "off", "reasoning_available": True})
        return httpx.Response(404)
    return handler


def test_adapter_status_ready_ignores_unassigned_embedding(monkeypatch):
    client = _client("provider-adapter", _adapter({"assigned": True, "ready": True, "reason": None}), monkeypatch)
    data = asyncio.run(client.get_route_status())["data"]
    assert data["ready"] is True and data["reason"] is None
    assert data["readiness_source"] == "adapter_ready"
    assert data["reasoning_available"] is True and data["model_label"] == "chat-a"


@pytest.mark.parametrize("reason", ["credential_not_configured", "external_transfer_not_authorized", "model_disabled"])
def test_adapter_status_follows_adapter_verdict(reason, monkeypatch):
    # /limits alone would answer 200 here; the adapter's /ready verdict wins.
    client = _client("provider-adapter", _adapter({"assigned": True, "ready": False, "reason": reason}), monkeypatch)
    data = asyncio.run(client.get_route_status())["data"]
    assert data["ready"] is False and data["reason"] == reason


def test_adapter_status_unassigned_chat(monkeypatch):
    handler = _adapter({"assigned": False, "ready": False, "reason": "model_not_assigned"}, limits_status=409)
    data = asyncio.run(_client("provider-adapter", handler, monkeypatch).get_route_status())["data"]
    assert data["ready"] is False and data["reason"] == "model_not_assigned"


def test_adapter_label_with_spaces_uses_model_id(monkeypatch):
    def handler(request):
        if request.url.path == "/internal/provider-adapter/limits":
            return httpx.Response(200, json={"model": "nv/llama-3", "model_label": "My Chat Model",
                                             "context_tokens": 1, "max_output_tokens": 1})
        return _adapter({"assigned": True, "ready": True})(request)
    data = asyncio.run(_client("provider-adapter", handler, monkeypatch).get_route_status())["data"]
    assert data["model_label"] == "nv/llama-3"


def test_adapter_without_ready_falls_back_to_limits(monkeypatch):
    data = asyncio.run(_client("provider-adapter", _adapter(None), monkeypatch).get_route_status())["data"]
    assert data["ready"] is True and data["readiness_source"] == "adapter_limits"


# -- C2: GET /api/v1/agent/status -------------------------------------------------------------------

@pytest.fixture
def status_app(monkeypatch):
    holder = {}
    monkeypatch.setattr(agent_api, "gateway_for_service", lambda service_id, default=None: holder["client"])
    app = FastAPI()
    app.include_router(agent_api.router, prefix="/api/v1")
    return holder, TestClient(app)


def test_agent_status_desktop_ready(status_app, monkeypatch):
    holder, http = status_app
    holder["client"] = _client("provider-adapter", _adapter({"assigned": True, "ready": True}), monkeypatch)
    body = http.get("/api/v1/agent/status", headers=HEADERS).json()
    assert body["ready"] is True and body["reason"] is None
    assert body["model_label"] == "chat-a" and body["reasoning_available"] is True
    assert body["checks"]["health"]["ok"] is True
    assert body["checks"]["model"] == {"ready": True, "reason": None, "source": "adapter_ready"}
    assert body["checks"]["agent"] == {"ready": True, "reason": None}


def test_agent_status_desktop_not_ready(status_app, monkeypatch):
    holder, http = status_app
    holder["client"] = _client("provider-adapter",
                               _adapter({"assigned": False, "ready": False, "reason": "model_not_assigned"},
                                        limits_status=409), monkeypatch)
    body = http.get("/api/v1/agent/status", headers=HEADERS).json()
    assert body["ready"] is False and body["reason"] == "model_not_assigned"
    assert body["checks"]["model"]["ready"] is False


def test_agent_status_server_gateway_contract_unchanged(status_app, monkeypatch):
    def gateway(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/internal/hd2ai-beta/status"
        return httpx.Response(200, json={"ready": True, "model_label": "gateway-chat", "revision": 7, "version": 3,
                                         "context_tokens": 65536, "max_output_tokens": 8192,
                                         "reasoning_effort": "medium"})

    holder, http = status_app
    holder["client"] = _client("hd2ai-beta", gateway, monkeypatch)
    body = http.get("/api/v1/agent/status", headers=HEADERS).json()
    assert body["ready"] is True and body["model_label"] == "gateway-chat"
    assert body["reasoning_effort"] == "medium" and body["revision"] == 7
    assert "reasoning_available" not in body  # the Gateway does not declare it


def test_agent_status_model_runtime_down(status_app, monkeypatch):
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    holder, http = status_app
    holder["client"] = _client("provider-adapter", down, monkeypatch)
    body = http.get("/api/v1/agent/status", headers=HEADERS).json()
    assert body["ready"] is False and body["reason"] == "model_runtime_unavailable"
    assert body["checks"]["health"]["ok"] is True


def test_agent_status_route_not_configured(status_app, monkeypatch):
    holder, http = status_app
    holder["client"] = _client("x", lambda r: httpx.Response(500), monkeypatch)
    holder["client"].route = ""
    body = http.get("/api/v1/agent/status", headers=HEADERS).json()
    assert body["ready"] is False and body["reason"] == "gateway_route_not_configured"


def test_agent_status_requires_authenticated_caller(status_app, monkeypatch):
    holder, http = status_app
    holder["client"] = _client("provider-adapter", _adapter({"assigned": True, "ready": True}), monkeypatch)
    monkeypatch.setattr(agent_api, "require_authenticated_caller",
                        lambda request: (_ for _ in ()).throw(agent_api.HTTPException(401, "authentication_required")))
    assert http.get("/api/v1/agent/status").status_code == 401
