"""WO-INT-03 UAT: the Execution Console never answers a refused run with HTTP 500."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import demo as demo_api
from app.main import app

BODY = {"mode": "agent", "model_mode": "direct", "base_url": "mock", "model": "mock-model",
        "api_key": "mock_key", "message": "안녕", "stream": True}


@pytest.mark.asyncio
async def test_console_passes_the_verified_caller_scope(monkeypatch):
    seen = {}

    async def fake_create_run(req, **kwargs):
        seen.update(kwargs)
        raise PermissionError("caller_scope_required_in_production")

    monkeypatch.setattr(demo_api.runner, "create_run", fake_create_run)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/v1/demo/run", json=BODY)
    assert seen.get("caller_scope") is not None and seen["caller_scope"].authenticated
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "caller_scope_required_in_production"
