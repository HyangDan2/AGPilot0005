"""WO-B01-S02 U2.3 — attachment reference & conversation state (Contract Lock §3.3, §6, §12 U2.3).

AGTools is the U2.1 in-process fake; the model is a scripted stub. No provider is called.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.schemas.gateway import GatewayMessage, ModelReply, ModelUsage
from tests.test_b01_s02_u21_attachment_registry import (  # noqa: F401 - pytest fixture
    _bind, _client, _headers, _upload, agtools,
)

CONV = "conv-u21"


class _Gateway:
    route = "agcore-test"

    def __init__(self):
        self.requests = []

    async def get_route_limits(self, route=None):
        return {"route": "agcore-test", "provider_id": "test", "model": "test-model", "context_tokens": 20480,
                "input_budget_tokens": 16384, "max_output_tokens": 4096, "contract_revision": "u23", "confirmed": True}

    async def execute(self, **kwargs):
        self.requests.append(kwargs)
        return ModelReply(content="done", tool_calls=[], finish_reason="stop", model_label="test-model",
                          usage=ModelUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2))


def _install_gateway(monkeypatch):
    gw = _Gateway()
    monkeypatch.setattr("app.gateway.client.gateway_client", gw)
    monkeypatch.setattr("app.runtime.graph.gateway_client", gw)
    monkeypatch.setattr("app.runtime.graph.gateway_for_service", lambda service_id, default=None: gw)
    return gw


async def _run(client, body):
    from app.runtime.runner import runner

    response = await client.post("/api/v1/agent/runs", headers=_headers(), json={
        "conversation_id": CONV, "bind_workspace": True, "stream": False, **body})
    assert response.status_code in (200, 202), response.text
    run_id = response.json()["run_id"]
    for _ in range(200):
        session = runner.get_session(run_id)
        if session and session.state.status in ("completed", "partial", "failed"):
            return session.state
        await asyncio.sleep(0.02)
    raise AssertionError("run did not finish")


def _system_text(state):
    return "\n".join(m.content or "" for m in state.messages if m.role == "system")


async def _three_attachments(client, agtools):
    a = (await _upload(client, name="report.pdf")).json()["document_id"]
    b = (await _upload(client, name="report.pdf", data=b"%PDF-1.7 other")).json()["document_id"]
    c = (await _upload(client, name="notes.pdf", data=b"%PDF-1.7 notes")).json()["document_id"]
    for att in (a, b):
        agtools.docs[att.removeprefix("att-")]["status"] = "completed"
    return a, b, c


@pytest.mark.asyncio
async def test_inventory_comes_from_the_registry_without_resent_ids(agtools, monkeypatch):
    _install_gateway(monkeypatch)
    async with await _client() as client:
        await _bind(client)
        a, b, c = await _three_attachments(client, agtools)
        await client.patch(f"/api/v1/conversations/{CONV}/attachments/{c}", headers=_headers(), json={"lifecycle": "detached"})
        state = await _run(client, {"message": "안녕"})
    assert state.available_attachment_ids == [a, b]          # detached c is not listed
    assert state.context_refs == []                          # nothing was resent
    assert not state.references.has_requested                # available, never requested
    text = _system_text(state)
    assert f"id={a}" in text and f"id={b}" in text and c not in text
    assert "attachment body" not in text                      # metadata only, never the body
    assert {ref.document_id for ref in state.references.available_refs} >= {a, b}


@pytest.mark.asyncio
async def test_same_name_different_ids_stay_distinct_and_a_name_does_not_request(agtools, monkeypatch):
    _install_gateway(monkeypatch)
    async with await _client() as client:
        await _bind(client)
        a, b, _ = await _three_attachments(client, agtools)
        state = await _run(client, {"message": "report.pdf 요약해줘"})
    entries = [ref for ref in state.references.available_refs if ref.document_id in (a, b)]
    assert len(entries) == 2 and {ref.name for ref in entries} == {"report.pdf"}
    assert not state.references.has_requested                # a file name never forces a read (F01)
    assert state.enrichment_attempts == 0 and state.tool_call_count == 0


@pytest.mark.asyncio
async def test_deleted_rejected_and_other_conversation_rows_are_not_available(agtools, monkeypatch):
    _install_gateway(monkeypatch)
    async with await _client() as client:
        await _bind(client)
        await _bind(client, conversation="conv-other")
        mine = (await _upload(client)).json()["document_id"]
        other = (await _upload(client, conversation="conv-other")).json()["document_id"]
        await client.delete(f"/api/v1/conversations/{CONV}/attachments/{mine}", headers=_headers())
        agtools.upload_mode = "reject"
        await _upload(client, name="bad.pdf")
        state = await _run(client, {"message": "자료 있어?"})
    assert state.available_attachment_ids == []
    assert other not in _system_text(state) and mine not in _system_text(state)


async def _adapter_call(att, conversation=CONV):
    from app.adapters.document import AGToolsHttpAdapter
    from app.core.auth import ExecutionScope, current_execution_scope, current_run_conversation_id

    scope = ExecutionScope(authenticated=True, auth_source="trusted_proxy", tenant_id="u21-tenant",
                           owner_id="u21-owner", service_id="hd2ai-beta", role="user")
    s, c = current_execution_scope.set(scope), current_run_conversation_id.set(conversation)
    try:
        return await AGToolsHttpAdapter().get_outline(att)
    finally:
        current_run_conversation_id.reset(c)
        current_execution_scope.reset(s)


@pytest.mark.asyncio
async def test_detach_or_delete_mid_run_blocks_the_next_tool_call(agtools):
    from app.core.attachment_registry import AttachmentUnavailable

    async with await _client() as client:
        await _bind(client)
        att = (await _upload(client)).json()["document_id"]
        agtools.docs[att.removeprefix("att-")]["status"] = "completed"
        first = await _adapter_call(att)
        assert first.get("outline") and not first.get("error")
        await client.patch(f"/api/v1/conversations/{CONV}/attachments/{att}", headers=_headers(), json={"lifecycle": "detached"})
        with pytest.raises(AttachmentUnavailable) as detached:
            await _adapter_call(att)
        assert detached.value.reason == "attachment_detached"
        await client.patch(f"/api/v1/conversations/{CONV}/attachments/{att}", headers=_headers(), json={"lifecycle": "active"})
        assert (await _adapter_call(att)).get("outline")
        await client.delete(f"/api/v1/conversations/{CONV}/attachments/{att}", headers=_headers())
        with pytest.raises(AttachmentUnavailable) as deleted:
            await _adapter_call(att)
        assert deleted.value.reason == "attachment_deleted"


@pytest.mark.asyncio
async def test_cross_conversation_id_is_refused_never_read(agtools):
    async with await _client() as client:
        await _bind(client)
        await _bind(client, conversation="conv-other")
        att = (await _upload(client, conversation="conv-other")).json()["document_id"]
        agtools.docs[att.removeprefix("att-")]["status"] = "completed"
        result = await _adapter_call(att, conversation=CONV)
    assert result.get("error") and not result.get("outline")
    assert "attachment body" not in json.dumps(result)


@pytest.mark.asyncio
async def test_incomplete_upload_reads_as_index_not_ready_and_never_as_empty_content(agtools, monkeypatch):
    _install_gateway(monkeypatch)
    async with await _client() as client:
        await _bind(client)
        att = (await _upload(client)).json()["document_id"]
        state = await _run(client, {"message": "x"})
        assert state.available_attachment_ids == [att]
        assert "처리상태=queued" in _system_text(state)
        text = await client.get(f"/api/v1/conversations/{CONV}/attachments/{att}/text", headers=_headers())
        assert text.status_code == 409 and text.json()["detail"]["code"] == "index_not_ready"
        outline = await _adapter_call(att)
        assert outline.get("error") and not outline.get("outline"), outline


def test_tool_enum_and_dispatcher_allow_registry_ids_but_step0_overwrite_stays_explicit():
    from app.runtime.graph import attachment_refs, document_tool_refs, explicit_document_refs
    from app.runtime.state import AgentState

    state = AgentState(run_id="r", service_id="s", owner_id="o", tenant_id="t", authenticated=True,
                       context_refs=["att-x", "wf_abc"], available_attachment_ids=["att-y", "att-x"])
    assert attachment_refs(state) == ["att-x", "att-y"]
    assert document_tool_refs(state) == ["att-x", "att-y"]
    assert explicit_document_refs(state) == ["att-x"]


def test_b4_continuation_records_reads_under_the_canonical_name():
    from app.runtime import conversation_state as cs

    payload = {"status": "ok", "result": {"file_id": "wf_1", "name": "a.pdf", "revision": 1,
                                           "range": {"unit": "pages", "start": 1, "end": 2}, "total": {"pages": 5}}}
    for name in ("workspace.read_file", "workspace_read_file"):
        message = GatewayMessage(role="tool", name=name, content=json.dumps(payload), tool_call_id="c1")
        results = cs._tool_results([message])
        assert results and results[0]["file_id"] == "wf_1", name
    other = GatewayMessage(role="tool", name="workspace.search_text", content=json.dumps(payload), tool_call_id="c2")
    assert cs._tool_results([other]) == []


# ------------------------------------------------------------------ manifest document.* tools (autonomous path)

@pytest.mark.asyncio
async def test_manifest_document_tool_fills_id_and_takes_the_attachment_guard(agtools, monkeypatch):
    """Autonomous runs call ``document.*`` through the AGTools manifest invoker, not the adapter's
    methods. That path must fill ``/documents/{id}``, strip ``att-``, use the conversation's
    attachment tenant and refuse a detached attachment before any HTTP call."""
    import httpx as real_httpx

    from app.core.auth import ExecutionScope, current_execution_scope, current_run_conversation_id
    from app.core.session_attachments import attachment_tenant
    from app.tools import dynamic_discovery
    from app.tools.dynamic_discovery import DynamicCapabilityDiscovery
    from app.workflow.registry import UnifiedToolRegistry

    manifest = {"tools": [{
        "name": "document.get_outline", "namespace": "agtools", "version": "1.0.0", "description": "outline",
        "permission": "read", "side_effect": "read", "approval_required": False,
        "input_schema": {"type": "object", "properties": {"doc_id": {"type": "string"}, "limit": {"type": "integer"}},
                         "required": ["doc_id"]},
        "output_schema": {"type": "object"},
        "endpoint": {"method": "GET", "path": "/api/v1/documents/{id}/outline", "timeout_seconds": 5},
    }]}
    seen = []

    def handler(request):
        if request.url.path.endswith("/tools/manifest"):
            return real_httpx.Response(200, json=manifest)
        seen.append(request)
        return real_httpx.Response(200, json={"document_id": request.url.path.split("/")[-2], "sections": []})

    transport = real_httpx.MockTransport(handler)
    real_client = real_httpx.AsyncClient
    monkeypatch.setattr(dynamic_discovery.httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))
    registry = UnifiedToolRegistry()
    await DynamicCapabilityDiscovery(registry, agtools_base_url="http://agtools.test", service_token="t").sync_agtools_from_http()
    tool = registry._handlers["agtools.document.get_outline"] if "agtools.document.get_outline" in registry._handlers \
        else next(h for n, h in registry._handlers.items() if n.endswith("get_outline"))

    async with await _client() as client:
        await _bind(client)
        att = (await _upload(client)).json()["document_id"]
        agtools.docs[att.removeprefix("att-")]["status"] = "completed"
        scope = ExecutionScope(authenticated=True, auth_source="trusted_proxy", tenant_id="u21-tenant",
                               owner_id="u21-owner", service_id="hd2ai-beta", role="user")
        s, c = current_execution_scope.set(scope), current_run_conversation_id.set(CONV)
        try:
            await tool(doc_id=att, limit=5)
            request = seen[-1]
            assert request.url.path == f"/api/v1/documents/{att.removeprefix('att-')}/outline"
            assert dict(request.url.params) == {"limit": "5"}
            assert request.headers["X-Tenant-Id"] == attachment_tenant(scope, CONV)
            await tool(doc_id="doc_legacy_1")
            assert seen[-1].url.path == "/api/v1/documents/doc_legacy_1/outline"
            await client.patch(f"/api/v1/conversations/{CONV}/attachments/{att}", headers=_headers(),
                               json={"lifecycle": "detached"})
            calls = len(seen)
            from app.workflow.omni_tools import OmniToolError

            with pytest.raises(OmniToolError) as refused:
                await tool(doc_id=att)
            assert len(seen) == calls          # refused before any request reached AGTools
            # U2.4 (§7.2): canonical code and reason, not a generic execution failure
            assert refused.value.code == "stale_reference" and refused.value.retryable is False
            assert refused.value.context == {"reason": "attachment_detached", "document_id": att}
        finally:
            current_run_conversation_id.reset(c)
            current_execution_scope.reset(s)
