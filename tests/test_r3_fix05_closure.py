"""WO-R3-PREDEV-FIX-05 — Integration Closure (AGCore).

One class per remaining integration item, each asserting the observable contract (error
code, coverage payload, run status) rather than an implementation detail:

    FIX-05-1  Sandbox protected paths   — an ancestor *or* descendant *or* symlinked
                                          declaration is refused (`mcp_resource_path_forbidden`)
    FIX-05-2  Evidence identity         — document_id / source_type / revision and the body
                                          itself decide coverage, exactly
    FIX-05-3  Partial consistency       — REST, SSE, the agent view and the checkpoint carry
                                          the same partial/evidence projection
    FIX-05-4  CP05 replacement          — the two HOTFIX-08B cases that were parked as
                                          `xfail(strict)` now pass as R2.1 contract tests
    FIX-05-5  Office/RAG integration    — real `dk/v1` office adapter, approval gate, cited
                                          evidence, partial result, scope isolation

Run:  /workspace/.venv-r2canvas/bin/python -m pytest tests/test_r3_fix05_closure.py -v
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.auth import ExecutionScope
from app.workflow import PlanStep, WorkflowRunRequest
from app.workflow.checkpoint import WorkflowCheckpointStore
from app.workflow.evidence import WorkflowEvidenceTracker
from app.workflow.isolation import (
    MCPSecurityError,
    sandbox_read_paths,
    validate_resource_root,
    validate_workdir,
)
from app.workflow.mcp import MCPServerConfig
from app.workflow.office_adapter import (
    AdapterCallScope,
    RuntimeOfficeAdapter,
    current_adapter_scope,
)

from tests.test_r3_fix01_hardening import (  # noqa: E402 - shared R3 fixtures
    ctx,
    make_service,
    office,
    runtime_for,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

#: The evidence/partial projection every surface must carry identically (FIX-05-3).
PARTIAL_KEYS = ("partial", "partial_reasons", "missing_references", "evidence_coverage", "sources")


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------
def _client(runtime: Any = None, service_kwargs: Optional[Dict[str, Any]] = None) -> TestClient:
    """Both routers on one app: workflow runs and the `/agent/runs` projection of them."""
    from app.api.agent import router as agent_router
    from app.api.workflow import router as workflow_router
    from app.api.workflow import set_workflow_service

    service = make_service(runtime or runtime_for(), **(service_kwargs or {}))
    set_workflow_service(service)
    app = FastAPI()
    app.include_router(workflow_router, prefix="/api/v1")
    app.include_router(agent_router, prefix="/api/v1")
    client = TestClient(app)
    client._fix05_service = service  # type: ignore[attr-defined]
    return client


def _reset_workflow_service() -> None:
    from app.api.workflow import set_workflow_service

    set_workflow_service(None)


def _parse_journal_frames(text: str) -> List[Dict[str, Any]]:
    """Parse the workflow event stream (`id:` / `event:` / `data:`) into its payloads."""
    frames: List[Dict[str, Any]] = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        payload = None
        for line in block.splitlines():
            if line.startswith("data: "):
                try:
                    payload = json.loads(line[len("data: "):])
                except json.JSONDecodeError:
                    payload = None
        if isinstance(payload, dict):
            frames.append(payload)
    return frames


def _workflow_body(*, sources: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "query": "휴가 정책 검색",
        "execution_mode": "workflow",
        "capabilities": ["workspace.rag.search"],
        "context": {"workspace_id": "ws-1"},
        "plan_steps": [
            {
                "step_id": "s1", "capability": "workspace.rag.search",
                "input_bindings": {"workspace_id": "$scope.workspace_id", "query": "$request.query"},
                "output_key": "research",
            }
        ],
    }
    if sources:
        body["context"]["sources"] = sources
    return body


# ======================================================================================
# FIX-05-1 — sandbox protected paths (ancestor / descendant / symlink)
# ======================================================================================
class TestFix05SandboxProtectedPaths:
    def test_a_parent_directory_of_a_protected_root_is_refused(self):
        """Mounting the repository (or `/`) hands the child `data/*.db` through the parent."""
        for root in (str(REPO_ROOT), "/"):
            with pytest.raises(MCPSecurityError) as excinfo:
                sandbox_read_paths("/usr/bin/python", extra_read=[root])
            assert excinfo.value.code == "mcp_resource_path_forbidden"

    def test_a_protected_root_itself_is_refused(self):
        data_dir = os.path.join(str(REPO_ROOT), "data")
        with pytest.raises(MCPSecurityError) as excinfo:
            sandbox_read_paths("/usr/bin/python", extra_read=[data_dir])
        assert excinfo.value.code == "mcp_resource_path_forbidden"

    def test_a_symlink_that_resolves_to_a_protected_parent_is_refused(self, tmp_path):
        link = tmp_path / "innocent-looking-share"
        os.symlink(str(REPO_ROOT), str(link))
        with pytest.raises(MCPSecurityError) as excinfo:
            sandbox_read_paths("/usr/bin/python", extra_read=[str(link)])
        assert excinfo.value.code == "mcp_resource_path_forbidden"
        # And through the declaration-time check as well.
        with pytest.raises(MCPSecurityError):
            validate_resource_root(str(link))

    def test_the_working_directory_may_not_overlap_a_protected_root(self):
        for path in (str(REPO_ROOT), os.path.join(str(REPO_ROOT), "data")):
            with pytest.raises(MCPSecurityError) as excinfo:
                validate_workdir(path)
            assert excinfo.value.code == "mcp_resource_path_forbidden"

    def test_registration_refuses_a_protected_resource_root(self):
        import sys

        command = f"{os.path.realpath(sys.executable)} server.py"
        for root in (str(REPO_ROOT), "/"):
            with pytest.raises(ValueError) as excinfo:
                MCPServerConfig(
                    server_id="leaky", transport="stdio",
                    command_or_url=command, resource_roots=[root],
                )
            assert "mcp_resource_path_forbidden" in str(excinfo.value)

    def test_registration_refuses_a_protected_working_directory(self):
        import sys

        command = f"{os.path.realpath(sys.executable)} server.py"
        for directory in (str(REPO_ROOT), os.path.join(str(REPO_ROOT), "data")):
            with pytest.raises(ValueError) as excinfo:
                MCPServerConfig(
                    server_id="leaky", transport="stdio",
                    command_or_url=command, working_dir=directory,
                )
            assert "mcp_resource_path_forbidden" in str(excinfo.value)
        with pytest.raises(ValueError) as excinfo:
            MCPServerConfig(
                server_id="leaky", transport="stdio",
                command_or_url=command, working_dir="relative/dir",
            )
        assert "mcp_workdir_relative_forbidden" in str(excinfo.value)
        # A declared, unprotected directory is accepted and reported back.
        config = MCPServerConfig(
            server_id="fine", transport="stdio", command_or_url=command, working_dir="/tmp/agcore-mcp",
        )
        assert config.public_view()["sandbox"]["working_dir"] == "/tmp/agcore-mcp"

    def test_a_legitimate_resource_root_is_still_exposed(self, tmp_path):
        share = tmp_path / "share"
        share.mkdir()
        (share / "readme.txt").write_text("public data", encoding="utf-8")
        exposed = sandbox_read_paths("/usr/bin/python", extra_read=[str(share)])
        assert os.path.realpath(share) in exposed

    async def test_the_transport_refuses_a_protected_working_directory(self):
        import sys

        from app.workflow.transport import MCPTransportError, StdioMCPClient

        client = StdioMCPClient(
            f"{os.path.realpath(sys.executable)} server.py", cwd=str(REPO_ROOT),
            allow_unsandboxed_stdio=True,
        )
        with pytest.raises(MCPTransportError) as excinfo:
            await client.initialize()
        # WO-R3.2: Windows refuses stdio before any path check (fail-closed, no sandbox).
        assert excinfo.value.code == ("mcp_sandbox_unavailable" if os.name == "nt" else "mcp_resource_path_forbidden")
        assert client.pid is None


# ======================================================================================
# FIX-05-2 — exact evidence identity, source type, revision and body
# ======================================================================================
class TestFix05EvidenceIdentity:
    def _entry(self, tracker: WorkflowEvidenceTracker) -> Dict[str, Any]:
        return tracker.report()["entries"][0]

    def test_identity_is_exact_and_never_a_substring(self):
        tracker = WorkflowEvidenceTracker([
            {"kind": "workspace_file", "id": "policy-2024", "title": "policy-2024.md"},
        ])
        tracker.observe_search({"hits": [{
            "document_id": "policy-2024-draft", "name": "policy-2024-draft.md",
            "excerpt": "draft body",
        }]})
        report = tracker.report()
        assert report["covered"] == 0
        assert self._entry(tracker)["status"] == "missing"

    def test_the_declared_source_type_must_match_the_hit_namespace(self):
        tracker = WorkflowEvidenceTracker([
            {"kind": "session_attachment", "id": "doc_1", "title": "a.pdf"},
        ])
        tracker.observe_search({"hits": [{
            "document_id": "doc_1", "namespace": "workspace", "excerpt": "workspace body",
        }]})
        entry = self._entry(tracker)
        assert entry["status"] == "failed"
        assert entry["last_error_code"] == "source_type_mismatch"
        # The same hit does cover a workspace_file declaration of the same document.
        ok = WorkflowEvidenceTracker([
            {"kind": "workspace_file", "id": "doc_1", "title": "a.pdf"},
        ])
        ok.observe_search({"hits": [{
            "document_id": "doc_1", "namespace": "workspace", "excerpt": "workspace body",
        }]})
        assert ok.report()["covered"] == 1

    def test_the_revision_is_preserved_and_must_match(self):
        declared = [{"kind": "workspace_file", "id": "doc_1", "title": "a.pdf", "revision": 2}]
        stale = WorkflowEvidenceTracker(declared)
        stale.observe_search({"hits": [{
            "document": {"document_id": "doc_1", "namespace": "workspace", "revision": 3},
            "excerpt": "a newer revision", "chunk_id": "doc_1#0",
        }]})
        assert stale.report()["covered"] == 0
        assert self._entry(stale)["last_error_code"] == "revision_mismatch"

        fresh = WorkflowEvidenceTracker(declared)
        fresh.observe_search({"hits": [{
            "document": {"document_id": "doc_1", "namespace": "workspace", "revision": 2},
            "excerpt": "the declared revision", "chunk_id": "doc_1#0",
            "citation": {"citation_id": "cit_abc"},
        }]})
        report = fresh.report()
        assert report["covered"] == 1
        entry = report["entries"][0]
        assert entry["reference"]["revision"] == 2
        assert entry["reference"]["citation_ref"] == "workspace_file:doc_1@2"
        assert "cit_abc" in entry["citation_refs"]

    def test_an_identifier_without_a_body_is_not_evidence(self):
        tracker = WorkflowEvidenceTracker([
            {"kind": "workspace_file", "id": "doc_1", "title": "a.pdf"},
        ])
        tracker.observe_search({"hits": [{"document_id": "doc_1", "chunk_id": "doc_1#0"}]})
        entry = self._entry(tracker)
        assert entry["status"] == "failed"
        assert entry["last_error_code"] == "evidence_body_missing"
        assert tracker.report()["complete"] is False

    def test_a_citation_reference_alone_is_never_evidence(self):
        """WO-INT-01 Mandatory #3: an address is not a body.

        FIX-05 accepted ``citation_ref`` in place of an excerpt; that let a hit with no text
        at all complete the coverage and turn a partial run into a complete one.  The
        reference is now only an address: without ``excerpt``/``snippet``/``text``/
        ``content``/``quote`` the source is blocked with ``evidence_body_missing``.
        """

        tracker = WorkflowEvidenceTracker([
            {"kind": "workspace_file", "id": "doc_1", "title": "a.pdf"},
        ])
        tracker.observe_search({"hits": [{
            "document_id": "doc_1", "citation_ref": "workspace_file:doc_1@1#p1",
            "citation_id": "cit_doc_1_1",
        }]})
        report = tracker.report()
        assert report["covered"] == 0
        assert report["failed"] == 1
        assert report["complete"] is False
        entry = report["entries"][0]
        assert entry["status"] == "failed"
        assert entry["last_error_code"] == "evidence_body_missing"
        assert report["missing_references"] == ["workspace_file:doc_1@1"]

        # The same hit with a real body is evidence, and the citation is still recorded.
        with_body = WorkflowEvidenceTracker([
            {"kind": "workspace_file", "id": "doc_1", "title": "a.pdf"},
        ])
        with_body.observe_search({"hits": [{
            "document_id": "doc_1", "citation_ref": "workspace_file:doc_1@1#p1",
            "citation_id": "cit_doc_1_1", "excerpt": "the actual paragraph",
        }]})
        assert with_body.report()["covered"] == 1
        assert "workspace_file:doc_1@1#p1" in with_body.report()["entries"][0]["citation_refs"]


# ======================================================================================
# FIX-05-3 — one partial projection across REST, SSE and the checkpoint
# ======================================================================================
class TestFix05PartialConsistency:
    SOURCES = [
        {"kind": "workspace_file", "id": "policies/leave.md", "title": "policies/leave.md",
         "status": "available", "reason": None},
        {"kind": "session_attachment", "id": "att-42", "title": "계약서.pdf",
         "status": "available", "reason": None},
    ]

    def setup_method(self) -> None:
        _reset_workflow_service()

    def teardown_method(self) -> None:
        _reset_workflow_service()

    def _run(self, tmp_path: Path) -> Dict[str, Any]:
        store = WorkflowCheckpointStore(path=str(tmp_path / "checkpoints"), backend="file")
        client = _client(runtime_for(store=store))
        created = client.post("/api/v1/agent/workflows/runs", json=_workflow_body(sources=self.SOURCES))
        assert created.status_code == 200, created.text
        return {"client": client, "created": created.json(), "tmp_path": tmp_path}

    def test_every_surface_reports_the_same_partial_state(self, tmp_path):
        run = self._run(tmp_path)
        client, created = run["client"], run["created"]
        run_id = created["run_id"]

        assert created["status"] == "completed"
        assert created["partial"] is True
        assert created["partial_reasons"] == {"session_attachment:att-42@1": "missing"}
        assert created["missing_references"] == ["session_attachment:att-42@1"]
        assert created["evidence_coverage"]["covered"] == 1
        assert created["evidence_coverage"]["complete"] is False
        assert [item["id"] for item in created["sources"]] == ["policies/leave.md", "att-42"]

        snapshot = client.get(f"/api/v1/agent/workflows/runs/{run_id}")
        assert snapshot.status_code == 200, snapshot.text
        body = snapshot.json()
        for key in PARTIAL_KEYS:
            assert body[key] == created[key], key
        assert body["checkpoint"]["partial"] is True
        assert body["checkpoint"]["evidence_coverage"] == created["evidence_coverage"]

        # SSE: the terminal workflow.completed frame carries the same projection.
        stream = client.get(f"/api/v1/agent/workflows/runs/{run_id}/events")
        assert stream.status_code == 200, stream.text
        frames = _parse_journal_frames(stream.text)
        terminal = [frame for frame in frames if frame.get("event") == "workflow.completed"]
        assert terminal, stream.text
        end = terminal[-1]
        for key in PARTIAL_KEYS:
            assert end[key] == created[key], key
        assert end["terminal_status"] == "partial"
        assert end["status"] == "completed"

        # The agent vocabulary projects the same run as partial.
        agent_view = client.get(f"/api/v1/agent/runs/{run_id}")
        assert agent_view.status_code == 200, agent_view.text
        agent = agent_view.json()
        assert agent["status"] == "partial"
        assert agent["evidence_coverage"] == created["evidence_coverage"]
        assert agent["partial_reasons"] == created["partial_reasons"]
        assert agent["missing_references"] == created["missing_references"]
        assert agent["sources"] == created["sources"]

    def test_a_restored_checkpoint_reports_the_same_partial_state(self, tmp_path):
        run = self._run(tmp_path)
        client, created = run["client"], run["created"]
        run_id = created["run_id"]

        # A second runtime over the same on-disk store: nothing lives in process memory.
        store = WorkflowCheckpointStore(path=str(tmp_path / "checkpoints"), backend="file")
        restored_client = _client(runtime_for(store=store))
        restored = restored_client.get(f"/api/v1/agent/workflows/runs/{run_id}")
        assert restored.status_code == 200, restored.text
        for key in PARTIAL_KEYS:
            assert restored.json()[key] == created[key], key
        assert restored.json()["checkpoint"]["partial"] is True

        # Resuming a finished run returns the stored result, not a bare ``completed``.
        resumed = client.post(f"/api/v1/agent/workflows/runs/{run_id}/resume", json={})
        assert resumed.status_code == 200, resumed.text
        stored = resumed.json()
        assert stored["reason"] == "already_completed"
        for key in PARTIAL_KEYS:
            assert stored[key] == created[key], key

    def test_a_fully_covered_run_is_not_reported_partial(self, tmp_path):
        client = _client(runtime_for(store=WorkflowCheckpointStore(
            path=str(tmp_path / "checkpoints"), backend="file",
        )))
        created = client.post("/api/v1/agent/workflows/runs", json=_workflow_body(
            sources=[self.SOURCES[0]],
        ))
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["status"] == "completed"
        assert body["partial"] is False
        assert body["partial_reasons"] == {}
        assert body["evidence_coverage"]["complete"] is True
        agent = client.get(f"/api/v1/agent/runs/{body['run_id']}").json()
        assert agent["status"] == "completed"
        frames = _parse_journal_frames(
            client.get(f"/api/v1/agent/workflows/runs/{body['run_id']}/events").text
        )
        end = [frame for frame in frames if frame.get("event") == "workflow.completed"][-1]
        assert end["partial"] is False
        assert end["terminal_status"] == "completed"


# ======================================================================================
# FIX-05-4 — the HOTFIX-08B xfail cases, as passing R2.1 contract tests
# ======================================================================================
@pytest.mark.asyncio
async def test_source_refs_bind_a_real_upload_and_cover_both_documents(monkeypatch, tmp_path):
    """An attachment listed in ``source_refs`` is the uploaded one, bound to the conversation.

    This replaces the 08B case that admitted an *unbound* session attachment: R2.1 only
    honours an attachment this conversation actually uploaded, and reports what it read
    through ``evidence_coverage`` (no ``sources[].reason`` side channel).
    """
    from httpx import ASGITransport, AsyncClient

    from app.main import app as fastapi_app
    from app.schemas.gateway import FunctionCall, ToolCall
    from tests.test_r2_integration_cp05 import ScriptedGateway, _parse_sse, _proxy_headers
    from tests.test_r21_unified_references import (
        ATTACHMENT_MARKER,
        WORKSPACE_MARKER,
        _bind_conversation,
        _setup_mixed_env,
        _upload_attachment,
    )

    gateway = ScriptedGateway([])
    _workspace, folder, workspace_file_id = await _setup_mixed_env(monkeypatch, tmp_path, gateway)
    headers = _proxy_headers(service="hd2ai-beta")
    gateway.script = [
        {"tool_calls": [ToolCall(id="outline-1", function=FunctionCall(
            name="document.get_outline", arguments="{}"))]},
        {"tool_calls": [ToolCall(id="search-1", function=FunctionCall(
            name="document.search", arguments='{"doc_id":"att-doc-1","query":"attachment evidence"}'))]},
        {"content": f"첨부만 확인했습니다. {ATTACHMENT_MARKER}"},
        {"content": f"두 자료를 비교했습니다. Workspace {WORKSPACE_MARKER} · Attachment {ATTACHMENT_MARKER}"},
    ]

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        await _bind_conversation(client, headers, "fix05", folder.workspace_id)
        attachment = await _upload_attachment(client, headers, "fix05")
        response = await client.post(
            "/api/v1/agent/runs",
            headers=headers,
            json={
                "message": f"{WORKSPACE_MARKER}.pdf 와 첨부 PDF를 비교해줘",
                "conversation_id": "fix05",
                "source_refs": [
                    {"kind": "workspace_file", "id": workspace_file_id},
                    {"kind": "session_attachment", "id": attachment},
                ],
                "stream": True,
            },
        )
        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        completed = [event for event in events if event["event"] == "run.completed"][-1]["data"]
        assert completed["status"] == "completed", completed
        assert completed["partial"] is False
        coverage = completed["evidence_coverage"]
        assert coverage["status"] == "covered" and coverage["covered"] == 2
        assert completed["missing_references"] == []
        assert completed["partial_reasons"] == {}
        # The declared identities are preserved exactly, one entry per source type.
        entries = {entry["reference"]["source_type"]: entry for entry in coverage["entries"]}
        assert set(entries) == {"workspace_file", "session_attachment"}
        assert entries["workspace_file"]["reference"]["document_id"] == workspace_file_id
        assert entries["session_attachment"]["reference"]["document_id"] == attachment
        assert all(entry["status"] == "covered" for entry in entries.values())
        assert entries["workspace_file"]["reference"]["citation_ref"].startswith("workspace_file:")
        assert ATTACHMENT_MARKER in completed["answer"]

        run_id = events[0]["data"]["run_id"]
        body = (
            await client.get(f"/api/v1/agent/runs/{run_id}", headers=headers,
                             params={"conversation_id": "fix05"})
        ).json()
        assert body["status"] == "completed"
        assert body["evidence_coverage"] == coverage
        assert body["partial_reasons"] == {}
        # ``source_refs`` (the 08B client field) is still the declaration the run reports.
        assert {item["kind"] for item in body["sources"]} == {"workspace_file", "session_attachment"}
        assert {item["id"] for item in body["sources"]} == {workspace_file_id, attachment}


@pytest.mark.asyncio
async def test_source_refs_keep_partial_reasons_and_refuse_an_unbound_attachment(monkeypatch, tmp_path):
    """A declared source without evidence ends ``partial`` with a reason, per source.

    The 08B engine reported this through ``sources[0].reason``; R2.1 reports it through
    ``evidence_coverage``/``partial_reasons``.  Both the *preserved* behaviour (the run still
    answers, marked partial) and the *replaced* one (an unbound attachment is refused instead
    of being read) are asserted here, so the contract cannot silently regress either way.
    """
    from httpx import ASGITransport, AsyncClient

    from app.adapters.document import document_adapter
    from app.main import app as fastapi_app
    from app.schemas.gateway import FunctionCall, ToolCall
    from tests.test_r2_integration_cp05 import ScriptedGateway, _parse_sse, _proxy_headers
    from tests.test_r21_unified_references import (
        ATTACHMENT_MARKER,
        WORKSPACE_MARKER,
        _bind_conversation,
        _setup_mixed_env,
        _upload_attachment,
    )

    gateway = ScriptedGateway([])
    _workspace, folder, workspace_file_id = await _setup_mixed_env(
        monkeypatch, tmp_path, gateway, search_total=0,
    )
    headers = _proxy_headers(service="hd2ai-beta")
    gateway.script = [
        {"tool_calls": [ToolCall(id="outline-1", function=FunctionCall(
            name="document.get_outline", arguments="{}"))]},
        {"content": f"첨부는 확인했지만 근거가 없습니다. {ATTACHMENT_MARKER}"},
        {"content": f"Workspace {WORKSPACE_MARKER} 만 인용합니다."},
    ]

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        await _bind_conversation(client, headers, "fix05p", folder.workspace_id)
        attachment = await _upload_attachment(client, headers, "fix05p")

        # AGTools answers ``not_found`` for a document this conversation never uploaded; the
        # 08B engine accepted the same id through ``source_refs`` and tried to read it.
        async def _never_uploaded(ref):
            return {"error": True, "code": "not_found"}

        real_outline = document_adapter.get_outline
        monkeypatch.setattr(document_adapter, "get_outline", _never_uploaded)
        try:
            unbound = await client.post(
                "/api/v1/agent/runs",
                headers=headers,
                json={
                    "message": "이 첨부를 읽어줘",
                    "conversation_id": "fix05p",
                    "source_refs": [{"kind": "session_attachment", "id": "att-not-uploaded"}],
                },
            )
            assert unbound.status_code == 422, unbound.text
        finally:
            monkeypatch.setattr(document_adapter, "get_outline", real_outline)

        response = await client.post(
            "/api/v1/agent/runs",
            headers=headers,
            json={
                "message": f"{WORKSPACE_MARKER}.pdf 와 첨부 PDF를 비교해줘",
                "conversation_id": "fix05p",
                "source_refs": [
                    {"kind": "workspace_file", "id": workspace_file_id},
                    {"kind": "session_attachment", "id": attachment},
                ],
                "stream": True,
            },
        )
        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        completed = [event for event in events if event["event"] == "run.completed"][-1]["data"]
        assert completed["status"] == "partial"
        assert completed["terminal_status"] == "partial"
        assert completed["partial"] is True
        assert completed["evidence_coverage"]["covered"] == 1
        assert completed["missing_references"] == [f"session_attachment:{attachment}@1"]
        assert completed["partial_reasons"][f"session_attachment:{attachment}@1"] in (
            "no_matching_evidence", "empty_result",
        )
        assert completed["answer"]

        run_id = events[0]["data"]["run_id"]
        body = (
            await client.get(f"/api/v1/agent/runs/{run_id}", headers=headers,
                             params={"conversation_id": "fix05p"})
        ).json()
        assert body["status"] == "partial"
        assert body["partial_reasons"] == completed["partial_reasons"]
        assert body["missing_references"] == completed["missing_references"]
        assert body["evidence_coverage"] == completed["evidence_coverage"]


# ======================================================================================
# FIX-05-5 — real Office/RAG capability (dk/v1) and the integration scenario
# ======================================================================================
def _dk_v1_response(*, document_id: str = "clm_001", revision: int = 2, excerpt: str = "연차 15일") -> Dict[str, Any]:
    """A real ``SearchResponse`` as AGTools (dk/v1) serialises it."""
    from app.knowledge.contracts import SearchResponse

    return SearchResponse.model_validate({
        "contract_version": "dk/v1",
        "query": "휴가 정책",
        "mode_requested": "hybrid",
        "mode_effective": "keyword",
        "degraded": True,
        "degradation_reason": "embedding_unavailable",
        "total_matches": 1,
        "results": [{
            "hit_id": "hit_1",
            "document": {
                "namespace": "workspace",
                "document_id": document_id,
                "name": "휴가정책.pdf",
                "revision": revision,
                "mime_type": "application/pdf",
                "metadata": {"path": "policies/leave.md"},
            },
            "locator": {"page": 1},
            "excerpt": excerpt,
            "score": 0.91,
            "citation": {
                "citation_id": f"cit_{document_id}",
                "document": {
                    "namespace": "workspace",
                    "document_id": document_id,
                    "revision": revision,
                },
                "quote": excerpt,
            },
            "chunk_id": f"{document_id}#0",
        }],
    }).model_dump(mode="json")


class TestFix05OfficeRagIntegration:
    def _adapter(self, calls: List[Dict[str, Any]], *, response: Optional[Dict[str, Any]] = None):
        async def transport(method, url, headers, payload, timeout):
            calls.append({"method": method, "url": url, "payload": payload, "headers": headers})
            if url.endswith("/api/v1/knowledge/search"):
                return 200, response if response is not None else _dk_v1_response()
            if url.endswith("/api/v1/workspace/files"):
                return 200, {"ok": True, "data": {"path": payload.get("path"), "sha256": "a" * 64}}
            return 200, {"ok": True, "data": {}}

        return RuntimeOfficeAdapter(
            "https://agtools.internal", transport=transport,
            workspace_enabled=lambda _service: True,
            workspace_verifier=lambda _workspace, _scope: None,
            provided_capabilities=("workspace.rag.search", "workspace.file.write"),
        )

    def test_the_search_body_is_a_valid_dk_v1_federated_request(self):
        """AGPilot0006 `98113bc`/`1dd46f2` (dk/v1): what R3 sends must validate there."""
        from app.knowledge.contracts import ProviderKind, SearchMode, FederatedSearchRequest

        adapter = self._adapter([])
        scope = AdapterCallScope(
            tenant_id="tenant-a", owner_id="user-1", service_id="agcore",
            workspace_id="ws-1", conversation_id="conv-1",
        )
        token = current_adapter_scope.set(scope)
        try:
            body = adapter._knowledge_search_body({
                "workspace_id": "ws-1", "query": "휴가 정책", "limit": 3,
                "filters": {"path_prefix": "policies/"},
            })
        finally:
            current_adapter_scope.reset(token)
        assert adapter.endpoint_for("workspace.rag.search") == "/api/v1/knowledge/search"
        assert adapter.KNOWLEDGE_CONTRACT == "dk/v1"
        assert "capability" not in body
        parsed = FederatedSearchRequest.model_validate(body)
        assert parsed.query == "휴가 정책" and parsed.mode is SearchMode.HYBRID
        assert parsed.top_k == 3 and parsed.workspace_id == "ws-1"
        assert parsed.conversation_id == "conv-1"
        assert parsed.filters.path_prefix == "policies/"
        assert ProviderKind.WORKSPACE in parsed.sources

    def test_scope_discovery_lists_only_the_capabilities_the_adapter_provides(self):
        """`capability_scope.py` sees the real adapter: what it does not serve is not offered."""
        from app.workflow.capability_scope import ScopedCapabilityIndex

        adapter = self._adapter([])
        runtime = runtime_for(adapter)
        index = ScopedCapabilityIndex(registry=runtime.registry, office=adapter)
        offered = index.office_capabilities(ctx())
        assert "workspace.rag.search" in offered
        assert "office.xlsx.analyze" not in offered
        assert adapter.availability("office.xlsx.analyze").detail == "capability_not_provided_by_runtime"

    @pytest.mark.asyncio
    async def test_a_real_dk_v1_response_covers_only_the_declared_revision(self):
        calls: List[Dict[str, Any]] = []
        adapter = self._adapter(calls)
        scope = AdapterCallScope(
            tenant_id="tenant-a", owner_id="user-1", service_id="agcore", workspace_id="ws-1",
        )
        result = await adapter.invoke(
            "workspace.rag.search",
            {"workspace_id": "ws-1", "query": "휴가 정책", "limit": 3},
            call_scope=scope,
        )
        assert calls[0]["url"].endswith("/api/v1/knowledge/search")
        assert result.data["contract_version"] == "dk/v1"
        assert calls[0]["payload"]["workspace_id"] == "ws-1"

        matches = WorkflowEvidenceTracker([
            {"kind": "workspace_file", "id": "clm_001", "title": "휴가정책.pdf", "revision": 2},
            {"kind": "session_attachment", "id": "att_999", "title": "첨부.pdf"},
        ])
        matches.observe_search(result.data)
        report = matches.report()
        assert report["covered"] == 1 and report["missing"] == 1
        entry = report["entries"][0]
        assert entry["reference"]["document_id"] == "clm_001"
        assert entry["reference"]["revision"] == 2
        assert entry["reference"]["citation_ref"] == "workspace_file:clm_001@2"
        assert entry["citation_refs"] == ["cit_clm_001"]

        stale = WorkflowEvidenceTracker([
            {"kind": "workspace_file", "id": "clm_001", "title": "휴가정책.pdf", "revision": 1},
        ])
        stale.observe_search(result.data)
        assert stale.report()["covered"] == 0
        assert stale.report()["entries"][0]["last_error_code"] == "revision_mismatch"

    @pytest.mark.asyncio
    async def test_a_real_office_workflow_cites_evidence_and_gates_the_write(self):
        """Office Workflow -> human approval -> cited evidence -> scope isolation."""
        from app.workflow.scope import WorkspaceToolPolicy

        calls: List[Dict[str, Any]] = []
        adapter = self._adapter(calls)
        runtime = runtime_for(adapter)
        # The deployment serves this workspace (FIX-03 gates the adapter calls on the flag).
        runtime.workspace_policy = WorkspaceToolPolicy(
            workspace_enabled=lambda _service: True, verifier=lambda _context: None,
        )
        client = _client(runtime)
        try:
            body = {
                "query": "휴가 정책 요약본 저장",
                "execution_mode": "workflow",
                "capabilities": ["workspace.rag.search", "workspace.file.write"],
                "context": {
                    "workspace_id": "ws-1",
                    "sources": [
                        {"kind": "workspace_file", "id": "clm_001", "title": "휴가정책.pdf",
                         "status": "available", "reason": None},
                    ],
                    "params": {"workspace.file.write": {
                        "path": "reports/leave.md", "content": "연차 15일",
                        "overwrite": True, "approval_required": True,
                    }},
                },
                "plan_steps": [
                    {"step_id": "s1", "capability": "workspace.rag.search",
                     "input_bindings": {"workspace_id": "$scope.workspace_id", "query": "$request.query"},
                     "output_key": "research"},
                    {"step_id": "s2", "capability": "workspace.file.write",
                     "approval_required": True,
                     "input_bindings": {"workspace_id": "$scope.workspace_id", "path": "reports/leave.md",
                                        "content": "연차 15일", "overwrite": True},
                     "output_key": "write"},
                ],
            }
            created = client.post("/api/v1/agent/workflows/runs", json=body)
            assert created.status_code == 202, created.text
            paused = created.json()
            run_id = paused["run_id"]
            assert paused["status"] == "awaiting_approval"
            # Evidence was retrieved before the gate; nothing was written yet.
            assert paused["evidence_coverage"]["covered"] == 1
            assert paused["evidence_coverage"]["entries"][0]["reference"]["citation_ref"] == (
                "workspace_file:clm_001@2"
            )
            assert paused["partial"] is False
            assert not any(call["url"].endswith("/api/v1/workspace/files") for call in calls)

            approved = client.post(f"/api/v1/agent/workflows/runs/{run_id}/approve", json={})
            assert approved.status_code == 200, approved.text
            token = approved.json()["approval"]
            resumed = client.post(f"/api/v1/agent/workflows/runs/{run_id}/resume", json={"approval": token})
            assert resumed.status_code == 200, resumed.text
            done = resumed.json()
            assert done["status"] == "completed"
            assert any(call["url"].endswith("/api/v1/workspace/files") for call in calls)
            # The completed run still reports the same evidence it cited.
            assert done["evidence_coverage"] == paused["evidence_coverage"]
            assert done["partial"] is False

            snapshot = client.get(f"/api/v1/agent/workflows/runs/{run_id}").json()
            assert snapshot["evidence_coverage"]["covered"] == 1
            assert snapshot["partial"] is False

            # Permission isolation: another tenant/owner sees the run as not existing, and
            # cannot read it out of the store either.
            from fastapi import HTTPException

            service = client._fix05_service  # type: ignore[attr-defined]
            intruder = ExecutionScope(
                tenant_id="tenant-b", owner_id="mallory", service_id="agcore", role="admin",
                authenticated=True, auth_source="credential_scope:intruder",
            )
            with pytest.raises(HTTPException) as excinfo:
                service.authorize_run(run_id, intruder)
            assert excinfo.value.status_code == 404
            from app.workflow.safety import ScopeViolation

            with pytest.raises(ScopeViolation):
                runtime.get(run_id, context=ctx(tenant_id="tenant-b", owner_id="mallory"))
        finally:
            _reset_workflow_service()
