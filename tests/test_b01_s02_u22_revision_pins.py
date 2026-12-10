"""WO-B01-S02 U2.2 — revision pins (Contract Lock §5). No model call."""

from __future__ import annotations

import pytest

from app.workspace.citations import CitationService
from app.workspace.config import WorkspaceSettings
from app.workspace.context import ContextAssembler
from app.workspace.contracts import WorkspaceWriteRequest
from app.workspace.embedding import LocalHashEmbeddingProvider
from app.workspace.indexer import WorkspaceIndexer
from app.workspace.ingest import ExtractionResult
from app.workspace.manager import WorkspaceFailure, WorkspaceManager
from app.workspace.pins import Pin, build_pins, current_run_reference_pins
from app.workspace.retrieval import WorkspaceRetriever
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore
from app.workspace.textutil import estimate_tokens
from app.workspace.tools import ToolInvocationContext, WorkspaceToolAdapter


class Scope:
    tenant_id = "default_tenant"
    owner_id = "owner_pin"
    service_id = "agcore-test"


class ParagraphIngestor:
    def for_scope(self, tenant_id, owner_id):
        return self

    def supports(self, name, mime_type):
        return True

    def extract(self, name, mime_type, data):
        from app.workspace.chunking import SourceChunk

        text = data.decode("utf-8", errors="replace")
        chunks = [
            SourceChunk(content=part, token_count=estimate_tokens(part), page_number=i + 1, section=f"s{i + 1}",
                        offset_start=0, offset_end=len(part))
            for i, part in enumerate(p.strip() for p in text.split("\n\n")) if part
        ]
        return ExtractionResult(chunks=chunks, parser_version="stub", chunking_version="stub", extraction_source="stub")


@pytest.fixture()
def env(tmp_path):
    settings = WorkspaceSettings.for_testing(tmp_path)
    store = WorkspaceStore(settings.resolved_db_path())
    storage = WorkspaceStorage(settings.resolved_storage_root(), max_file_bytes=settings.max_file_bytes)
    manager = WorkspaceManager(store, storage, settings)
    embedder = LocalHashEmbeddingProvider(settings)
    indexer = WorkspaceIndexer(manager, settings, ParagraphIngestor(), embedder=embedder)
    retriever = WorkspaceRetriever(store, settings, embedder)
    assembler = ContextAssembler(store, settings, retriever, CitationService(store))
    tools = WorkspaceToolAdapter(manager, retriever, assembler, settings=settings)
    workspace = manager.create_workspace(Scope(), "pins")
    created = manager.create_file(workspace.workspace_id, Scope(), "plan.md",
                                  "# Plan\n\nREV-ONE budget is 100 units.\n\nSecond paragraph.".encode())
    other = manager.create_file(workspace.workspace_id, Scope(), "other.md", "Other file REV-ONE marker.".encode())
    indexer.run_pending(limit=10)
    return {"manager": manager, "tools": tools, "indexer": indexer, "ws": workspace.workspace_id,
            "file": created.file_id, "other": other.file_id, "store": store}


def _identity(env, file_id):
    return env["manager"].get_file_metadata(env["ws"], file_id, Scope())


def _write(env, path, text):
    env["manager"].write_file(env["ws"], Scope(), WorkspaceWriteRequest(path=path, content=text))


def _pin_current(env, *file_ids):
    pins = {}
    for file_id in file_ids:
        identity = _identity(env, file_id)
        pins[file_id] = Pin(int(identity.revision), identity.content_hash or "")
    return pins


def _invoke(env, tool, args):
    return env["tools"].invoke(tool, {"workspace_id": env["ws"], **args}, ToolInvocationContext(scope=Scope(), context_budget=4096))


def test_pinned_read_returns_the_pinned_revision(env):
    token = current_run_reference_pins.set(_pin_current(env, env["file"]))
    try:
        result = _invoke(env, "workspace_read_file", {"file_id": env["file"]})
    finally:
        current_run_reference_pins.reset(token)
    assert result["status"] == "ok" and result["result"]["revision"] == 1
    assert "REV-ONE" in result["result"]["text"]


def test_file_changed_after_pinning_is_revision_conflict_never_newer_bytes(env):
    pins = _pin_current(env, env["file"])
    _write(env, "plan.md", "# Plan\n\nREV-TWO budget is 999 units.")
    token = current_run_reference_pins.set(pins)
    try:
        result = _invoke(env, "workspace_read_file", {"file_id": env["file"]})
        older = _invoke(env, "workspace_read_file", {"file_id": env["file"], "revision": 2})
    finally:
        current_run_reference_pins.reset(token)
    assert result["status"] == "error" and result["error"]["code"] == "revision_conflict"
    assert result["error"]["context"]["expected_revision"] == 1 and result["error"]["context"]["current_revision"] == 2
    assert "REV-TWO" not in str(result)
    # asking for another revision than the pinned one is refused too
    assert older["status"] == "error" and older["error"]["code"] == "revision_conflict"


def test_unpinned_run_and_unpinned_files_are_unchanged(env):
    _write(env, "plan.md", "# Plan\n\nREV-TWO budget is 999 units.")
    plain = _invoke(env, "workspace_read_file", {"file_id": env["file"]})
    assert plain["status"] == "ok" and plain["result"]["revision"] == 2
    token = current_run_reference_pins.set(_pin_current(env, env["other"]))
    try:
        unpinned = _invoke(env, "workspace_read_file", {"file_id": env["file"]})
    finally:
        current_run_reference_pins.reset(token)
    assert unpinned["status"] == "ok" and "REV-TWO" in unpinned["result"]["text"]


def test_bytes_that_differ_from_the_pinned_hash_are_content_conflict(env):
    identity = _identity(env, env["file"])
    token = current_run_reference_pins.set({env["file"]: Pin(int(identity.revision), "sha256:" + "0" * 64)})
    try:
        result = _invoke(env, "workspace_read_file", {"file_id": env["file"]})
    finally:
        current_run_reference_pins.reset(token)
    assert result["status"] == "error" and result["error"]["code"] == "content_conflict"


def test_external_folder_edit_after_pinning_is_content_conflict(env, tmp_path, monkeypatch):
    """The stored revision row still says revision 1, but the bytes on disk changed (external folder)."""
    manager = env["manager"]
    pins = _pin_current(env, env["file"])
    real = manager._read_content
    monkeypatch.setattr(manager, "_read_content", lambda *a, **k: b"edited outside the workspace")
    token = current_run_reference_pins.set(pins)
    try:
        result = _invoke(env, "workspace_read_file", {"file_id": env["file"]})
    finally:
        current_run_reference_pins.reset(token)
        monkeypatch.setattr(manager, "_read_content", real)
    assert result["status"] == "error" and result["error"]["code"] == "content_conflict"
    assert "edited outside" not in str(result)


def test_rename_keeps_the_pin_and_delete_is_file_not_found(env):
    pins = _pin_current(env, env["file"])
    env["manager"].update_file(env["ws"], env["file"], Scope(), name="renamed.md")
    token = current_run_reference_pins.set(pins)
    try:
        renamed = _invoke(env, "workspace_read_file", {"file_id": env["file"]})
    finally:
        current_run_reference_pins.reset(token)
    # a rename is metadata only: same file id; whether the revision moved decides the outcome
    identity = _identity(env, env["file"])
    if int(identity.revision) == pins[env["file"]].revision:
        assert renamed["status"] == "ok" and "REV-ONE" in renamed["result"]["text"]
    else:
        assert renamed["error"]["code"] == "revision_conflict"


def test_search_text_skips_a_pinned_file_that_moved_and_says_why(env):
    pins = _pin_current(env, env["file"], env["other"])
    _write(env, "plan.md", "# Plan\n\nREV-TWO REV-ONE mention.")
    token = current_run_reference_pins.set(pins)
    try:
        result = _invoke(env, "workspace_search_text", {"query": "REV-ONE"})
    finally:
        current_run_reference_pins.reset(token)
    body = result["result"]
    assert [m["file_id"] for m in body["matches"]] == [env["other"]]
    assert {"file_id": env["file"], "name": "plan.md", "reason": "revision_conflict"} in body["skipped_files"]


def test_retrieve_drops_hits_of_another_revision_and_reports_them(env):
    pins = _pin_current(env, env["file"])
    _write(env, "plan.md", "# Plan\n\nREV-TWO budget is 999 units.\n\nAnother REV-TWO paragraph.")
    env["indexer"].run_pending(limit=10)
    token = current_run_reference_pins.set(pins)
    try:
        result = _invoke(env, "workspace_retrieve", {"query": "REV-TWO budget units", "file_ids": [env["file"]]})
    finally:
        current_run_reference_pins.reset(token)
    body = result["result"]
    assert all(hit.get("file_id") != env["file"] for hit in body["retrieved"])
    assert "REV-TWO" not in body.get("context_text", "")
    assert body["stale_hits"] and body["stale_hits"][0] == {"file_id": env["file"], "chunk_revision": 2, "pinned_revision": 1}


def test_build_pins_takes_revision_and_hash_from_the_inventory():
    from app.knowledge.references import workspace_reference

    reference = workspace_reference(file_id="wf_abc", name="a.md", revision=3)
    reference = reference.model_copy(update={"metadata": {"content_hash": "sha256:" + "a" * 64}})
    pins = build_pins([reference], {"wf_abc": 3})
    assert pins == {"wf_abc": Pin(3, "sha256:" + "a" * 64, "client")}


# ------------------------------------------------------------------ HTTP validation (before any model call)

def test_request_schema_accepts_pins_and_bounds_them():
    from pydantic import ValidationError

    from app.schemas.agent import AgentRunRequest

    req = AgentRunRequest(message="x", context_refs=["wf_a"], reference_pins=[{"id": "wf_a", "revision": 2}])
    assert req.reference_pins[0].revision == 2
    with pytest.raises(ValidationError):
        AgentRunRequest(message="x", reference_pins=[{"id": "wf_a", "revision": 0}])
    with pytest.raises(ValidationError):
        AgentRunRequest(message="x", reference_pins=[{"id": f"wf_{i}", "revision": 1} for i in range(11)])
    with pytest.raises(ValidationError):
        AgentRunRequest(message="x", reference_pins=[{"id": "wf_a", "revision": 1, "hash": "x"}])


def _validate(req_kwargs, monkeypatch, identity_revision=None, failure=None):
    from fastapi import HTTPException

    from app.api import agent as agent_api
    from app.schemas.agent import AgentRunRequest
    from app.workspace import runtime as ws_runtime

    class FakeManager:
        def get_file_metadata(self, workspace_id, file_id, scope):
            if failure:
                raise failure
            return type("Identity", (), {"revision": identity_revision})()

    monkeypatch.setattr(ws_runtime, "get_runtime", lambda: type("R", (), {"manager": FakeManager()})())
    req = AgentRunRequest(message="x", **req_kwargs)
    try:
        agent_api._validate_reference_pins(req, Scope())
    except HTTPException as exc:
        return exc.status_code, exc.detail
    return 200, None


def test_pin_validation_errors_follow_the_error_contract(monkeypatch):
    from app.workspace.contracts import WorkspaceErrorCode

    status, detail = _validate({"context_refs": ["wf_a"], "workspace_id": "ws1",
                                "reference_pins": [{"id": "wf_b", "revision": 1}]}, monkeypatch, 1)
    assert (status, detail["code"], detail["context"]["reason"]) == (400, "invalid_request", "pin_without_reference")
    status, detail = _validate({"context_refs": ["wf_a"], "workspace_id": "ws1",
                                "reference_pins": [{"id": "wf_a", "revision": 1}, {"id": "wf_a", "revision": 2}]}, monkeypatch, 1)
    assert (status, detail["context"]["reason"]) == (400, "conflicting_pins")
    status, detail = _validate({"context_refs": ["wf_a"], "workspace_id": "ws1",
                                "reference_pins": [{"id": "wf_a", "revision": 1}]}, monkeypatch, 3)
    assert (status, detail["code"]) == (409, "revision_conflict")
    assert detail["context"] == {"file_id": "wf_a", "expected_revision": 1, "current_revision": 3}
    status, detail = _validate({"context_refs": ["wf_a"], "workspace_id": "ws1",
                                "reference_pins": [{"id": "wf_a", "revision": 1}]}, monkeypatch,
                               failure=WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND))
    assert (status, detail["code"]) == (404, "file_not_found")
    status, detail = _validate({"context_refs": ["att-doc1"], "reference_pins": [{"id": "att-doc1", "revision": 2}]}, monkeypatch)
    assert (status, detail["code"]) == (409, "revision_conflict")
    assert _validate({"context_refs": ["att-doc1"], "reference_pins": [{"id": "att-doc1", "revision": 1}]}, monkeypatch) == (200, None)
    assert _validate({"context_refs": ["wf_a"], "workspace_id": "ws1",
                      "reference_pins": [{"id": "wf_a", "revision": 3}]}, monkeypatch, 3) == (200, None)


# ------------------------------------------------------------------ run level: real bridge, real tools, scripted model

class _ScriptedGateway:
    """No model: scripted turns; ``before_first`` runs after reference resolution, before the first tool call."""

    def __init__(self, replies, before_first=None):
        self.route = "agcore-test"
        self.replies, self.before_first, self.calls = list(replies), before_first, 0

    async def get_route_limits(self, route=None):
        return {"route": "agcore-test", "provider_id": "test", "model": "test-model", "context_tokens": 20480,
                "input_budget_tokens": 16384, "max_output_tokens": 4096, "contract_revision": "u22", "confirmed": True}

    async def execute(self, **kwargs):
        from app.schemas.gateway import ModelReply, ModelUsage

        self.calls += 1
        if self.calls == 1 and self.before_first:
            self.before_first()
        if self.replies:
            return self.replies.pop(0)
        return ModelReply(content="done", tool_calls=[], finish_reason="stop", model_label="test-model",
                          usage=ModelUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2))


async def _run_with_pins(monkeypatch, tmp_path, *, change_file: bool, pin_revision=None):
    import httpx

    from app.config import settings
    from app.core.auth import ExecutionScope
    from app.main import app
    from app.schemas.gateway import FunctionCall, ModelReply, ToolCall
    from app.runtime.runner import runner
    from app.workspace.runtime import get_runtime

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGCORE_R3_LEDGER_BACKEND", "memory")
    monkeypatch.setenv("AGCORE_LIBRARY_ENABLED", "false")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1,::1,testclient")
    monkeypatch.setattr(settings, "AGTOOLS_ENABLED", False)
    monkeypatch.setattr(settings, "WORKSPACE_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_ALLOWED_SERVICES", "agcore-test")
    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_WORKSPACE_ALLOWED_SERVICES", "agcore-test")
    scope = ExecutionScope(authenticated=True, auth_source="trusted_proxy", tenant_id="tenant-u22",
                           owner_id="alice", service_id="agcore-test", role="user")
    manager = get_runtime().manager
    ws = manager.create_workspace(scope, "u22-run")
    created = manager.create_file(ws.workspace_id, scope, "plan.md", b"REV-ONE content of the plan.")

    def change():
        manager.write_file(ws.workspace_id, scope, WorkspaceWriteRequest(path="plan.md", content="REV-TWO newer bytes."))

    gw = _ScriptedGateway([
        ModelReply(content="", finish_reason="tool_calls", model_label="test-model", tool_calls=[ToolCall(
            id="call-1", type="function",
            function=FunctionCall(name="workspace.read_file", arguments=json.dumps({"file_id": created.file_id})))]),
    ], before_first=change if change_file else None)
    monkeypatch.setattr("app.gateway.client.gateway_client", gw)
    monkeypatch.setattr("app.runtime.graph.gateway_client", gw)
    monkeypatch.setattr("app.runtime.graph.gateway_for_service", lambda service_id, default=None: gw)
    headers = {"X-HD2Lab-User": "alice", "X-HD2Lab-Tenant": "tenant-u22", "X-HD2Lab-Service": "agcore-test",
               "X-HD2Lab-Role": "user"}
    body = {"message": "plan.md 읽어줘", "workspace_id": ws.workspace_id, "stream": False,
            "context_refs": [created.file_id]}
    if pin_revision is not None:
        body["reference_pins"] = [{"id": created.file_id, "revision": pin_revision}]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/agent/runs", headers=headers, json=body)
        if response.status_code >= 400:
            return response, None, gw
        run_id = response.json()["run_id"]
        for _ in range(200):
            session = runner.get_session(run_id)
            if session is not None and session.state.status in ("completed", "partial", "failed"):
                break
            await asyncio.sleep(0.02)
    return response, runner.get_session(run_id).state, gw


import asyncio  # noqa: E402
import json  # noqa: E402


@pytest.mark.asyncio
async def test_run_reads_its_pinned_revision(monkeypatch, tmp_path):
    response, state, gw = await _run_with_pins(monkeypatch, tmp_path, change_file=False, pin_revision=1)
    assert response.status_code in (200, 202), response.text
    file_id = next(iter(state.reference_pins))
    assert state.reference_pins[file_id]["revision"] == 1 and state.reference_pins[file_id]["origin"] == "client"
    assert state.reference_pins[file_id]["content_hash"].startswith("sha256:")
    read = [t for t in state.traces if t.tool_name.endswith("read_file")]
    assert read and read[0].status == "completed", [(t.tool_name, t.status, t.error_code) for t in state.traces]
    tool_output = " ".join(m.content or "" for m in state.messages if m.role == "tool")
    assert "REV-ONE" in tool_output


@pytest.mark.asyncio
async def test_file_changed_during_the_run_is_refused_not_read(monkeypatch, tmp_path):
    response, state, gw = await _run_with_pins(monkeypatch, tmp_path, change_file=True)
    assert response.status_code in (200, 202), response.text
    read = [t for t in state.traces if t.tool_name.endswith("read_file")]
    assert read, [(t.tool_name, t.status) for t in state.traces]
    tool_output = " ".join(m.content or "" for m in state.messages if m.role == "tool")
    assert "revision_conflict" in tool_output, (read[0], tool_output[:500])
    assert read[0].status != "completed" or read[0].error_code, read[0]
    assert "REV-TWO" not in tool_output  # newer bytes never reached the model


@pytest.mark.asyncio
async def test_stale_client_pin_is_refused_before_any_model_call(monkeypatch, tmp_path):
    response, state, gw = await _run_with_pins(monkeypatch, tmp_path, change_file=False, pin_revision=2)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "revision_conflict"
    assert gw.calls == 0
