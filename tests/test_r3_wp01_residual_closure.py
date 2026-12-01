"""WO-INT-02 / WP-01 — residual defects closed (AGCore).

Two things this module proves, at the contract level:

3.1 **Evidence coverage.**  Every coverage verdict runs the same four checks — document id,
    source type, revision and a real body — and none of them can be skipped.  In particular
    the last early return (a declared ``citation_ref`` that happened to equal a hit identity
    short-circuited the whole verdict) is gone: a hit that only *addresses* a document is
    never evidence for it.  The verdicts then aggregate into the requested/covered/missing/
    failed counts, and the same projection is served by REST, the SSE terminal frame, the
    checkpoint and the agent view.

3.2 **Office adapter authentication.**  AGCore and AGTools own different capabilities, are
    authenticated by different secrets and read a different identity vocabulary.  Every call
    carries the profile and the credential of the service that owns it, a missing/expired/
    revoked credential fails closed *before* anything leaves the process, and neither the
    request body nor a model-produced argument can restate the authenticated scope.

Run:  /workspace/.venv-r2canvas/bin/python -m pytest tests/test_r3_wp01_residual_closure.py -v
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Mapping, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.workflow.evidence import WorkflowEvidenceTracker
from app.workflow.office_adapter import (
    AdapterCallScope,
    MockOfficeAdapter,
    OfficeAdapterError,
    OfficeResult,
    RuntimeOfficeAdapter,
)

from tests.test_r3_fix01_hardening import make_service, runtime_for  # noqa: E402 - shared R3 fixtures

AGCORE_ROOT = "https://agcore.internal"
AGTOOLS_ROOT = "https://agtools.internal"


# ======================================================================================
# 3.1 — evidence verdicts
# ======================================================================================
class TestWp01EvidenceVerdicts:
    @staticmethod
    def _verdict(declared: Mapping[str, Any], hit: Mapping[str, Any]) -> Dict[str, Any]:
        tracker = WorkflowEvidenceTracker([dict(declared)])
        tracker.observe_search({"hits": [dict(hit)]})
        return tracker.report()["entries"][0]

    def test_a_declared_citation_ref_never_short_circuits_the_verdict(self):
        """The removed branch: ``citation_ref`` equal to an identity used to return covered."""
        entry = self._verdict(
            {"kind": "workspace_file", "id": "doc_1", "citation_ref": "workspace_file:doc_1@1"},
            {"id": "workspace_file:doc_1@1"},
        )
        assert entry["status"] == "missing"
        assert entry["reads"] == 0

        # The same shape with a real body and the declared revision is evidence.
        covered = self._verdict(
            {"kind": "workspace_file", "id": "doc_1", "revision": 1},
            {"document_id": "doc_1", "revision": 1, "excerpt": "the paragraph"},
        )
        assert covered["status"] == "covered"

    def test_a_same_named_file_is_a_different_document(self):
        entry = self._verdict(
            {"kind": "workspace_file", "id": "doc_1", "title": "report.pdf"},
            {"document_id": "doc_9", "name": "report.pdf", "path": "report.pdf", "excerpt": "body"},
        )
        assert entry["status"] == "missing"
        assert entry["reads"] == 0

    def test_a_declaration_without_an_id_may_match_its_exact_name(self):
        entry = self._verdict(
            {"kind": "session_attachment", "title": "계약서.pdf"},
            {"name": "계약서.pdf", "excerpt": "body"},
        )
        assert entry["status"] == "covered"

    def test_a_pinned_revision_is_not_credited_by_a_hit_that_names_none(self):
        unnamed = self._verdict(
            {"kind": "workspace_file", "id": "doc_1", "revision": 2},
            {"document_id": "doc_1", "excerpt": "some body"},
        )
        assert unnamed["status"] == "failed"
        assert unnamed["last_error_code"] == "revision_unverified"

        another = self._verdict(
            {"kind": "workspace_file", "id": "doc_1", "revision": 2},
            {"document_id": "doc_1", "revision": 3, "excerpt": "newer body"},
        )
        assert another["status"] == "failed"
        assert another["last_error_code"] == "revision_mismatch"

        same = self._verdict(
            {"kind": "workspace_file", "id": "doc_1", "revision": 2},
            {"document_id": "doc_1", "revision": 2, "excerpt": "the declared revision"},
        )
        assert same["status"] == "covered"

    @pytest.mark.parametrize("hit", [
        {"document_id": "doc_1"},                                   # identifier only
        {"document_id": "doc_1", "citation_ref": "cit_1"},          # citation address only
        {"document_id": "doc_1", "excerpt": "   "},                 # whitespace body
        {"document_id": "doc_1", "metadata": {"bytes": 42}},        # metadata only
    ])
    def test_no_body_is_never_evidence(self, hit):
        entry = self._verdict({"kind": "workspace_file", "id": "doc_1"}, hit)
        assert entry["status"] == "failed"
        assert entry["last_error_code"] == "evidence_body_missing"

    def test_the_counts_describe_every_requested_source(self):
        tracker = WorkflowEvidenceTracker([
            {"kind": "workspace_file", "id": "doc_ok", "title": "policy.md"},
            {"kind": "workspace_file", "id": "doc_nobody", "title": "empty.md"},
            {"kind": "session_attachment", "id": "att-9", "title": "contract.pdf"},
        ])
        tracker.observe_search({"hits": [
            {"document_id": "doc_ok", "name": "policy.md", "revision": 1, "excerpt": "연차 15일"},
            {"document_id": "doc_nobody", "name": "empty.md", "revision": 1},
        ]})
        report = tracker.report()
        assert (report["requested"], report["covered"], report["failed"], report["missing"]) == (3, 1, 1, 1)
        assert report["status"] == "partial"
        assert report["complete"] is False
        assert report["declared"] == 3
        assert report["reasons"] == {
            "workspace_file:doc_nobody@1": "evidence_body_missing",
            "session_attachment:att-9@1": "missing",
        }


# ======================================================================================
# 3.1 — one projection across REST, SSE, checkpoint, agent view and the trajectory
# ======================================================================================
class _HitsAdapter(MockOfficeAdapter):
    """A search adapter with a fixed hit list, so each verdict can be observed end to end."""

    def __init__(self, hits: List[Dict[str, Any]]) -> None:
        super().__init__()
        self._hits = [dict(hit) for hit in hits]

    async def workspace_rag_search(  # type: ignore[override]
        self, *, workspace_id: str, query: str, limit: int = 5,
        filters: Optional[Dict[str, Any]] = None, document_id: Optional[str] = None,
        doc_id: Optional[str] = None,
    ) -> OfficeResult:
        self._record("workspace.rag.search", {"workspace_id": workspace_id, "query": query})
        return OfficeResult(
            capability="workspace.rag.search", ok=True, adapter=self.name, untrusted=True,
            data={"hits": list(self._hits), "hit_count": len(self._hits)},
        )


SOURCES = [
    {"kind": "workspace_file", "id": "doc-ok", "title": "policy.md",
     "status": "available", "reason": None},
    {"kind": "workspace_file", "id": "doc-nobody", "title": "empty.md",
     "status": "available", "reason": None},
    {"kind": "session_attachment", "id": "att-9", "title": "contract.pdf",
     "status": "available", "reason": None},
]
PARTIAL_KEYS = ("partial", "partial_reasons", "missing_references", "evidence_coverage", "sources")


def _client(adapter: MockOfficeAdapter) -> TestClient:
    from app.api.agent import router as agent_router
    from app.api.workflow import router as workflow_router
    from app.api.workflow import set_workflow_service

    runtime = runtime_for(adapter)
    set_workflow_service(make_service(runtime))
    app = FastAPI()
    app.include_router(workflow_router, prefix="/api/v1")
    app.include_router(agent_router, prefix="/api/v1")
    return TestClient(app)


def _frames(text: str) -> List[Dict[str, Any]]:
    import json

    out: List[Dict[str, Any]] = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                try:
                    payload = json.loads(line[len("data: "):])
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    out.append(payload)
    return out


class TestWp01CoverageSurfaces:
    def teardown_method(self) -> None:
        from app.api.workflow import set_workflow_service

        set_workflow_service(None)

    def _run(self) -> TestClient:
        adapter = _HitsAdapter([
            {"document_id": "doc-ok", "name": "policy.md", "revision": 1, "excerpt": "연차는 15일"},
            {"document_id": "doc-nobody", "name": "empty.md", "revision": 1},
        ])
        client = _client(adapter)
        created = client.post("/api/v1/agent/workflows/runs", json={
            "query": "휴가 정책 검색",
            "execution_mode": "workflow",
            "capabilities": ["workspace.rag.search"],
            "context": {"workspace_id": "ws-1", "sources": SOURCES},
            "plan_steps": [{
                "step_id": "s1", "capability": "workspace.rag.search",
                "input_bindings": {"workspace_id": "$scope.workspace_id", "query": "$request.query"},
                "output_key": "research",
            }],
        })
        assert created.status_code == 200, created.text
        client._created = created.json()  # type: ignore[attr-defined]
        return client

    def test_every_surface_reports_the_same_verdicts(self):
        client = self._run()
        created = client._created  # type: ignore[attr-defined]
        run_id = created["run_id"]

        assert created["status"] == "completed"
        assert created["partial"] is True
        coverage = created["evidence_coverage"]
        assert (coverage["requested"], coverage["covered"], coverage["failed"], coverage["missing"]) == (3, 1, 1, 1)
        assert created["partial_reasons"] == {
            "workspace_file:doc-nobody@1": "evidence_body_missing",
            "session_attachment:att-9@1": "missing",
        }

        snapshot = client.get(f"/api/v1/agent/workflows/runs/{run_id}").json()
        for key in PARTIAL_KEYS:
            assert snapshot[key] == created[key], key
        assert snapshot["checkpoint"]["evidence_coverage"] == coverage
        # The trajectory carries the very same report (the run's own record).
        assert snapshot["trajectory"]["metadata"]["evidence_coverage"] == coverage

        terminal = [frame for frame in _frames(
            client.get(f"/api/v1/agent/workflows/runs/{run_id}/events").text
        ) if frame.get("event") == "workflow.completed"][-1]
        for key in PARTIAL_KEYS:
            assert terminal[key] == created[key], key
        assert terminal["terminal_status"] == "partial"

        agent = client.get(f"/api/v1/agent/runs/{run_id}").json()
        for key in ("partial_reasons", "missing_references", "evidence_coverage", "sources"):
            assert agent[key] == created[key], key
        assert agent["status"] == "partial"


# ======================================================================================
# 3.2 — per-service authentication of the office adapter
# ======================================================================================
class _Wire:
    """Records every outbound call and answers with a per-path status."""

    def __init__(self, statuses: Optional[Mapping[str, int]] = None) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.statuses = {path: int(code) for path, code in (statuses or {}).items()}

    async def __call__(self, method, url, headers, payload, timeout):
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "payload": payload})
        for marker, status in self.statuses.items():
            if marker in url:
                return status, {"detail": {"code": "denied"}}
        if url.endswith("/api/v1/r3/office/capabilities"):
            service = "agtools" if url.startswith(AGTOOLS_ROOT) else "agcore"
            provided = (
                ["office.xlsx.analyze"] if service == "agtools"
                else ["workspace.rag.search", "workspace.file.write"]
            )
            return 200, {"contract": "r3-office/v1", "service": service, "capabilities": [
                {"capability": name, "status": "provided"} for name in provided
            ]}
        return 200, {"ok": True, "capability": "office.xlsx.analyze", "data": {"rows": 1}}


def _adapter(wire: _Wire, **overrides: Any) -> RuntimeOfficeAdapter:
    options: Dict[str, Any] = {
        "service_roots": {"agcore": AGCORE_ROOT, "agtools": AGTOOLS_ROOT},
        "service_tokens": {"agcore": "agcore-credential", "agtools": "agtools-credential"},
        "transport": wire,
        "workspace_enabled": lambda _service: True,
        "workspace_verifier": lambda _ws, _scope: None,
    }
    options.update(overrides)
    return RuntimeOfficeAdapter(None, **options)


def _scope(**overrides: Any) -> AdapterCallScope:
    values: Dict[str, Any] = {
        "tenant_id": "tenant-a", "owner_id": "user-1", "service_id": "hd2ai-beta",
        "workspace_id": "ws-1", "conversation_id": "conv-1",
    }
    values.update(overrides)
    return AdapterCallScope(**values)


def _identity(headers: Mapping[str, str]) -> Dict[str, str]:
    return {
        key: value for key, value in headers.items()
        if key.lower() not in ("content-type", "accept", "content-length", "host")
    }


class TestWp01ServiceAuthentication:
    def test_each_service_is_called_with_its_own_profile_and_credential(self):
        wire = _Wire()
        adapter = _adapter(wire)

        asyncio.run(adapter.invoke(
            "office.xlsx.analyze", {"file_ref": "tbl_001"}, call_scope=_scope(),
        ))
        asyncio.run(adapter.invoke(
            "workspace.rag.search", {"workspace_id": "ws-1", "query": "연차"}, call_scope=_scope(),
        ))

        agtools = _identity(wire.calls[0]["headers"])
        assert wire.calls[0]["url"].startswith(AGTOOLS_ROOT)
        assert agtools["X-Owner-Id"] == "user-1"
        assert agtools["X-Tenant-Id"] == "tenant-a"
        assert agtools["X-HD2Lab-User"] == "user-1"      # R3 alias, same verified caller
        assert agtools["X-HD2Lab-Tenant"] == "tenant-a"
        assert agtools["X-Service-Token"] == "agtools-credential"
        assert "X-HD2Lab-Service" not in agtools         # AGTools has no service axis

        agcore = _identity(wire.calls[1]["headers"])
        assert wire.calls[1]["url"].startswith(AGCORE_ROOT)
        assert agcore["X-HD2Lab-User"] == "user-1"
        assert agcore["X-HD2Lab-Tenant"] == "tenant-a"
        assert agcore["X-HD2Lab-Service"] == "hd2ai-beta"
        assert agcore["X-HD2Lab-Workspace"] == "ws-1"
        assert agcore["X-Service-Token"] == "agcore-credential"
        assert "X-Owner-Id" not in agcore                # AGCore does not read AGTools' spelling

        # A credential never crosses to the other service.
        assert agtools["X-Service-Token"] != agcore["X-Service-Token"]

    def test_a_missing_credential_fails_closed_before_the_call_leaves(self):
        wire = _Wire()
        adapter = _adapter(wire, service_tokens={"agcore": "agcore-credential"})
        with pytest.raises(OfficeAdapterError) as excinfo:
            asyncio.run(adapter.invoke("office.xlsx.analyze", {"file_ref": "tbl_001"}, call_scope=_scope()))
        assert excinfo.value.code == "credential_missing"
        assert wire.calls == []

    def test_an_expired_credential_fails_closed_on_the_next_call(self):
        wire = _Wire()
        state = {"issued": 0}

        def expiring() -> Optional[str]:
            state["issued"] += 1
            return "agtools-credential" if state["issued"] == 1 else None

        adapter = _adapter(wire, service_tokens={"agcore": "agcore-credential", "agtools": expiring})
        first = asyncio.run(adapter.invoke("office.xlsx.analyze", {"file_ref": "tbl_001"}, call_scope=_scope()))
        assert first.ok is True
        assert len(wire.calls) == 1

        with pytest.raises(OfficeAdapterError) as excinfo:
            asyncio.run(adapter.invoke("office.xlsx.analyze", {"file_ref": "tbl_001"}, call_scope=_scope()))
        assert excinfo.value.code == "credential_missing"
        assert len(wire.calls) == 1, "an expired credential must not produce a request"

    def test_a_revoked_credential_is_not_retried_and_not_rerouted(self):
        wire = _Wire(statuses={"/xlsx/analyze": 403})
        adapter = _adapter(wire, max_retries=3)
        with pytest.raises(OfficeAdapterError) as excinfo:
            asyncio.run(adapter.invoke("office.xlsx.analyze", {"file_ref": "tbl_001"}, call_scope=_scope()))
        assert excinfo.value.code == "credential_rejected"
        assert len(wire.calls) == 1
        assert all(call["url"].startswith(AGTOOLS_ROOT) for call in wire.calls)

    def test_a_revoked_credential_is_refused_for_an_agcore_capability_too(self):
        wire = _Wire(statuses={"/workspace/files": 401})
        adapter = _adapter(wire, max_retries=3)
        with pytest.raises(OfficeAdapterError) as excinfo:
            asyncio.run(adapter.invoke(
                "workspace.file.write",
                {"workspace_id": "ws-1", "path": "a.md", "content": "x"},
                call_scope=_scope(),
            ))
        assert excinfo.value.code == "credential_rejected"
        assert len(wire.calls) == 1

    @pytest.mark.parametrize("payload", [
        {"file_ref": "tbl_001", "tenant_id": "tenant-b"},
        {"file_ref": "tbl_001", "owner_id": "user-2"},
        {"file_ref": "tbl_001", "service_id": "agcore-test"},
        {"file_ref": "tbl_001", "access_token": "forged"},
        {"file_ref": "tbl_001", "headers": {"X-Owner-Id": "user-2"}},
        {"workspace_id": "ws-1", "query": "x", "X-HD2Lab-User": "user-2"},
    ])
    def test_a_body_or_model_argument_cannot_restate_the_scope(self, payload):
        wire = _Wire()
        adapter = _adapter(wire)
        with pytest.raises(OfficeAdapterError) as excinfo:
            asyncio.run(adapter.invoke("office.xlsx.analyze", payload, call_scope=_scope()))
        assert excinfo.value.code == "scope_override_rejected"
        assert wire.calls == []

    def test_transport_extras_cannot_override_a_verified_identity_header(self):
        wire = _Wire()
        adapter = _adapter(wire)
        scope = _scope(extra_headers={"X-Owner-Id": "user-2", "X-HD2Lab-Tenant": "tenant-b",
                                      "X-Correlation-Id": "corr-1"})
        asyncio.run(adapter.invoke("office.xlsx.analyze", {"file_ref": "tbl_001"}, call_scope=scope))
        headers = _identity(wire.calls[0]["headers"])
        assert headers["X-Owner-Id"] == "user-1"
        assert headers["X-HD2Lab-Tenant"] == "tenant-a"
        assert headers["X-Correlation-Id"] == "corr-1"

    def test_an_unauthenticated_scope_still_cannot_be_widened(self):
        """No verified scope: the call is refused for a workspace capability, unchanged by body."""
        wire = _Wire()
        adapter = _adapter(wire)
        mine = _scope(workspace_id="ws-1")
        with pytest.raises(OfficeAdapterError) as excinfo:
            asyncio.run(adapter.invoke(
                "workspace.rag.search",
                {"workspace_id": "ws-2", "query": "x"},
                call_scope=mine,
            ))
        assert excinfo.value.code == "workspace_scope_mismatch"
        assert wire.calls == []


class TestWp01DiscoveryMatchesExecution:
    def test_only_a_confirmed_capability_runs(self):
        wire = _Wire()
        adapter = _adapter(wire)
        report = asyncio.run(adapter.discover_capabilities(call_scope=_scope()))
        assert report["errors"] == {}
        assert report["services"]["agtools"]["accepted"] == ["office.xlsx.analyze"]
        assert report["services"]["agcore"]["accepted"] == ["workspace.file.write", "workspace.rag.search"]

        asyncio.run(adapter.refresh_capabilities(call_scope=_scope()))
        before = len(wire.calls)
        # Confirmed by discovery: it runs.
        assert asyncio.run(adapter.invoke(
            "office.xlsx.analyze", {"file_ref": "tbl_001"}, call_scope=_scope(),
        )).ok is True
        # Not confirmed by discovery: it is refused, and nothing is sent for it.
        with pytest.raises(OfficeAdapterError) as excinfo:
            asyncio.run(adapter.invoke(
                "office.pptx.generate", {"title": "t", "slides": []}, call_scope=_scope(),
            ))
        assert excinfo.value.code == "capability_unavailable"
        # The refused call sent nothing; only the confirmed xlsx call went out.
        assert len(wire.calls) == before + 1

    def test_a_failed_discovery_never_widens_execution(self):
        wire = _Wire(statuses={"/r3/office/capabilities": 401})
        adapter = _adapter(wire)
        report = asyncio.run(adapter.refresh_capabilities(call_scope=_scope()))
        assert report["provided"] == []
        assert set(report["errors"]) == {"agcore", "agtools"}
        for capability in ("workspace.rag.search", "office.xlsx.analyze"):
            assert adapter.availability(capability).status == "unavailable"
        before = len(wire.calls)
        with pytest.raises(OfficeAdapterError):
            asyncio.run(adapter.invoke("office.xlsx.analyze", {"file_ref": "tbl_001"}, call_scope=_scope()))
        assert len(wire.calls) == before


class TestWp01RuntimeWiring:
    def test_the_api_wiring_hands_each_service_its_own_credential(self, monkeypatch):
        """The per-service path is actually wired, not merely available in the class."""
        from app.api import workflow as workflow_api

        monkeypatch.setenv("AGCORE_R3_OFFICE_ADAPTER", "runtime")
        monkeypatch.setenv("AGCORE_R3_OFFICE_AGCORE_URL", AGCORE_ROOT)
        monkeypatch.setenv("AGCORE_R3_OFFICE_AGTOOLS_URL", AGTOOLS_ROOT)
        monkeypatch.setenv("AGCORE_R3_OFFICE_AGCORE_TOKEN", "agcore-credential")
        monkeypatch.setenv("AGCORE_R3_OFFICE_AGTOOLS_TOKEN", "agtools-credential")

        adapter = workflow_api._default_office_adapter()
        assert isinstance(adapter, RuntimeOfficeAdapter)
        assert adapter._credential_for("agcore") == "agcore-credential"
        assert adapter._credential_for("agtools") == "agtools-credential"

        # Each service's profile is rendered for its own capability.
        token = adapter._service_tokens  # noqa: SLF001 - asserting the wiring, not internals
        assert set(token) == {"agcore", "agtools"}
