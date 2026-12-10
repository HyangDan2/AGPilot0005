"""Desktop Provider Adapter direct binding, embedding identity, rerank, and launcher tests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.desktop.launcher import DesktopAdapterProcess
from app.gateway.client import AIGatewayClient
from app.workspace.embedding import EmbeddingUnavailable, GatewayEmbeddingProvider


def test_desktop_client_status_separates_health_and_limits(monkeypatch):
    seen_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/internal/provider-adapter/status":
            return httpx.Response(404, json={"detail": "Not Found"})
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/ready":  # DTA d3838bb contract: per-route verdict, 503 while any route is unassigned
            return httpx.Response(503, json={"ready": False, "status": "running", "registered_models": 1,
                                             "configured_routes": 1, "routes": {
                                                 "chat": {"assigned": True, "ready": True, "reason": None},
                                                 "embedding": {"assigned": False, "ready": False,
                                                               "reason": "model_not_assigned"}}})
        if request.url.path == "/internal/provider-adapter/limits":
            assert request.headers.get("Authorization") == "Bearer desk-tok"
            return httpx.Response(
                200,
                json={"model": "test-model", "context_tokens": 32768, "max_output_tokens": 4096},
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = AIGatewayClient(
        base_url="http://127.0.0.1:9999",
        socket_path="/nonexistent/no-gateway.sock",
        token="desk-tok",
        route="provider-adapter",
    )
    monkeypatch.setattr(client, "_get_transport", lambda: transport)
    result = asyncio.run(client.get_route_status())
    assert result["ok"] is True
    assert result["data"]["ready"] is True
    assert result["data"]["health"] == "ok"
    assert result["data"]["model_label"] == "test-model"
    assert result["data"]["context_tokens"] == 32768
    assert "/health" in seen_paths
    assert "/ready" in seen_paths  # model readiness is the adapter's own verdict (HF02-R1, fail closed)
    assert "/internal/provider-adapter/limits" in seen_paths


def test_desktop_client_rerank_calls_adapter_directly(monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"results": [{"index": 1, "relevance_score": 0.91}, {"index": 0, "relevance_score": 0.22}]},
        )

    transport = httpx.MockTransport(handler)
    client = AIGatewayClient(
        base_url="http://127.0.0.1:9999",
        socket_path="/nonexistent/no-gateway.sock",
        token="desk-tok",
        route="provider-adapter",
    )
    monkeypatch.setattr(client, "_get_transport", lambda: transport)
    out = asyncio.run(client.rerank("policy", ["doc a", "doc b"], top_n=2))
    assert captured["path"] == "/internal/provider-adapter/rerank"
    assert captured["auth"] == "Bearer desk-tok"
    assert captured["body"]["top_n"] == 2
    assert out["results"][0]["index"] == 1


def test_gateway_embedding_provider_consumes_and_enforces_identity():
    fingerprints = ["fp-aaa", "fp-bbb"]
    idx = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embedding-profile"):
            return httpx.Response(404)
        fp = fingerprints[min(idx["n"], len(fingerprints) - 1)]
        idx["n"] += 1
        return httpx.Response(
            200,
            json={
                "data": [{"embedding": [0.1, 0.2, 0.3, 0.4]}],
                "embedding_identity": {"fingerprint": fp, "dimensions": 4, "model": "qwen3-embedding:0.6b"},
            },
        )

    from app.workspace.config import WorkspaceSettings

    http = httpx.Client(transport=httpx.MockTransport(handler))
    ws_settings = WorkspaceSettings(
        embedding_gateway_url="http://127.0.0.1:9999",
        embedding_gateway_route="provider-adapter",
        embedding_gateway_token="desk-tok",
        embedding_dimension=4,
    )
    provider = GatewayEmbeddingProvider(
        ws_settings,
        client=http,
        capability={"models": [{"id": "qwen3-embedding:0.6b", "embedding": True}]},
    )
    vecs = provider.embed_documents(["hello"])
    assert len(vecs) == 1 and len(vecs[0]) == 4
    assert provider.embedding_identity["fingerprint"] == "fp-aaa"

    with pytest.raises(EmbeddingUnavailable, match="embedding_identity_mismatch"):
        provider.embed_documents(["world"])


def test_desktop_adapter_process_strips_server_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PROVIDER_ADAPTER_GATEWAY_ROOT", "/forbidden/gateway")
    monkeypatch.setenv("GATEWAY_OLLAMA_URL", "http://192.168.1.9:11434")
    monkeypatch.setenv("AGCORE_GATEWAY_SOCKET", "/run/hd2lab-gateway/gw.sock")
    proc = DesktopAdapterProcess(state_dir=tmp_path / "adapter", port=18767, token="tok-123")
    env = proc._build_env()
    assert "PROVIDER_ADAPTER_GATEWAY_ROOT" not in env
    assert "GATEWAY_OLLAMA_URL" not in env
    assert "AGCORE_GATEWAY_SOCKET" not in env
    assert env["PROVIDER_ADAPTER_TOKEN"] == "tok-123"
    agcore_env = proc.agcore_env()
    assert agcore_env["AGCORE_GATEWAY_URL"] == "http://127.0.0.1:18767"
    assert agcore_env["AGCORE_GATEWAY_ROUTE"] == "provider-adapter"
    assert agcore_env["AGCORE_GATEWAY_TOKEN"] == "tok-123"
