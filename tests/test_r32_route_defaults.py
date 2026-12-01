"""WO-R3.2 item 1: the runtime has no built-in product route, service or tool-policy binding.

The suite's identities (``tests/conftest.py`` TEST_ROUTE) are fixtures. These tests start a fresh
interpreter with the fixture variables removed and check what a real deployment would get.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_VARS = ("AGCORE_GATEWAY_ROUTE", "AGCORE_DEFAULT_SERVICE", "AGCORE_TOOL_POLICY_SERVICE_BINDINGS",
                "EMBEDDING_GATEWAY_ROUTE", "AGCORE_EMBEDDING_GATEWAY_ROUTE")

PROBE = r'''
import asyncio, json
from app.config import settings
from app.gateway.client import AIGatewayClient, GatewayRouteNotConfigured
from app.runtime.public_errors import public_error
from app.tools.policy import DEFAULT_POLICY
from app.workspace.config import WorkspaceSettings
from app.workspace.embedding import GatewayEmbeddingProvider

out = {"route": settings.GATEWAY_ROUTE, "service": settings.DEFAULT_SERVICE,
       "bindings": DEFAULT_POLICY["service_bindings"]}
try:
    asyncio.run(AIGatewayClient().execute(messages=[]))
except GatewayRouteNotConfigured as exc:
    out["call"] = public_error(exc)
ws = WorkspaceSettings()
ws.embedding_gateway_url, ws.embedding_gateway_token = "http://127.0.0.1:9", "t"
out["embedding_route"] = ws.embedding_gateway_route
out["embedding"] = GatewayEmbeddingProvider(ws, capability={"models": []}).unavailable_reason
print(json.dumps(out, ensure_ascii=False))
'''


def _probe(extra=None):
    env = {k: v for k, v in os.environ.items() if k not in FIXTURE_VARS}
    env.update(extra or {})
    done = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_runtime_has_no_builtin_route_service_or_binding():
    out = _probe()
    assert out["route"] == "" and out["service"] == "" and out["bindings"] == {}
    assert out["call"]["code"] == "gateway_route_not_configured"
    assert out["embedding_route"] == ""
    assert out["embedding"] == "gateway_route_not_configured"


def test_deployment_supplies_route_service_and_bindings():
    out = _probe({"AGCORE_GATEWAY_ROUTE": "desk-route", "AGCORE_DEFAULT_SERVICE": "desk",
                  "AGCORE_TOOL_POLICY_SERVICE_BINDINGS": "desk=admin-full, kiosk = public-safe,broken"})
    assert out["route"] == "desk-route" and out["service"] == "desk"
    assert out["bindings"] == {"desk": "admin-full", "kiosk": "public-safe"}
    assert out["embedding_route"] == "desk-route"
    assert "call" not in out  # a configured route reaches the transport (unreachable here)


def test_no_retired_admin_route_in_runtime_sources():
    hits = [str(p.relative_to(ROOT)) for p in (ROOT / "app").rglob("*.py")
            if "hd2ai-admin" in p.read_text(encoding="utf-8") and p.name != "document.py"]
    assert hits == []  # app/adapters/document.py only quotes it inside mock sample text


def test_proxy_caller_without_service_is_unauthenticated_when_no_default(monkeypatch):
    from fastapi import Request

    from app.config import settings
    from app.core.auth import resolve_caller_scope

    monkeypatch.setattr(settings, "DEFAULT_SERVICE", "")
    request = Request({"type": "http", "headers": [(b"x-hd2lab-user", b"u1")], "client": ("testclient", 1),
                       "method": "GET", "path": "/"})
    assert resolve_caller_scope(request).authenticated is False
    monkeypatch.setattr(settings, "DEFAULT_SERVICE", "desk")
    scope = resolve_caller_scope(request)
    assert scope.authenticated and scope.service_id == "desk"
