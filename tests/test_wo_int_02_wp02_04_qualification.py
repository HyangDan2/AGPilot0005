"""WO-INT-02 / WP-02 — the real integration environment, and WP-03 §5.1 RAG qualification.

Every assertion here is made against three ``uvicorn`` processes talking over HTTP: the AI
Gateway, AGTools and AGCore.  Nothing is patched, injected or mocked inside the product; the
only stand-in is the model provider at the far end of the Gateway (no external LLM credential
exists in this container).
"""

from __future__ import annotations

import json
import time

import httpx
import pytest

pytest_plugins = ("qualification.plugin",)

from qualification.live_stack import EMBEDDING_DIMENSION, TENANT, OWNER, SERVICE
from qualification.helpers import build_pdf, raise_for_status


# ---------------------------------------------------------------------------------------
# WP-02 — the environment itself
# ---------------------------------------------------------------------------------------
class TestWp02LiveEnvironment:
    def test_three_processes_are_really_running(self, live_stack):
        """Gateway, AGTools and AGCore are three separate OS processes on three ports."""

        assert set(live_stack.processes) == {"gateway", "agtools", "agcore"}
        pids = {name: process.pid for name, process in live_stack.processes.items()}
        assert len(set(pids.values())) == 3
        assert all(process.poll() is None for process in live_stack.processes.values())
        assert len(set(live_stack.ports.values())) == 3

        gateway = httpx.get(f"{live_stack.url('gateway')}/health", timeout=10)
        assert gateway.status_code == 200 and gateway.json() == {"ready": True}
        agtools = httpx.get(
            f"{live_stack.url('agtools')}/api/v1/r3/office/capabilities",
            headers=live_stack.agtools_headers(),
            timeout=10,
        )
        assert agtools.status_code == 200 and agtools.json()["service"] == "agtools"
        agcore = httpx.get(f"{live_stack.url('agcore')}/api/v1/health", headers=live_stack.user_headers(), timeout=10)
        assert agcore.status_code == 200 and agcore.json()["service"] == "AGCore"

    def test_each_service_owns_an_independent_store(self, live_stack, agcore):
        """Workspace, checkpoint, ledger and trajectory stores are configured as this stack's own files."""

        root = live_stack.root
        env = live_stack._agcore_env()
        for key in (
            "AGCORE_WORKSPACE_DB_PATH",
            "AGCORE_WORKSPACE_STORAGE_ROOT",
            "AGCORE_R3_CHECKPOINT_DB",
            "AGCORE_R3_LEDGER_DB",
            "AGCORE_TRAJECTORY_DB_PATH",
        ):
            assert env[key].startswith(str(root)), (key, env[key])
            assert not env[key].startswith("/var/lib"), key
        assert (root / "agcore" / "workspace.db").exists()
        assert (root / "agcore" / "workspace-storage").is_dir()
        assert (root / "agtools" / "knowledge").is_dir()

        # The checkpoint and execution-ledger databases are created by the first run.
        workspace_id = agcore.create_workspace("store-probe")
        run = agcore.workflow(
            {
                "query": "store probe",
                "execution_mode": "workflow",
                "capabilities": ["workspace.rag.search"],
                "context": {"workspace_id": workspace_id, "params": {}},
                "plan_steps": [
                    {
                        "step_id": "s1",
                        "capability": "workspace.rag.search",
                        "input_bindings": {"workspace_id": "$scope.workspace_id", "query": "probe"},
                    }
                ],
            }
        )
        assert run.status_code == 200, run.text
        assert (root / "agcore" / "workflow_checkpoints.db").exists()
        assert (root / "agcore" / "workflow_ledger.db").exists()

    def test_gateway_refuses_callers_without_its_route_token(self, live_stack):
        url = f"{live_stack.url('gateway')}/internal/{SERVICE}/embeddings"
        anonymous = httpx.post(url, json={"input": ["x"]}, timeout=10)
        assert anonymous.status_code == 403
        borrowed = httpx.post(
            url,
            json={"input": ["x"]},
            headers={"Authorization": f"Bearer {live_stack.credentials['agtools_service_token']}"},
            timeout=10,
        )
        assert borrowed.status_code == 403

    def test_agcore_refuses_anonymous_and_borrowed_credentials(self, live_stack):
        anonymous = httpx.get(f"{live_stack.url('agcore')}/api/v1/workspaces", timeout=10)
        assert anonymous.status_code == 401
        borrowed = httpx.get(
            f"{live_stack.url('agcore')}/api/v1/workspaces",
            headers={"X-Service-Token": live_stack.credentials["agtools_service_token"]},
            timeout=10,
        )
        assert borrowed.status_code == 401

    def test_agtools_refuses_the_other_services_credential(self, live_stack):
        url = f"{live_stack.url('agtools')}/api/v1/knowledge/manifest"
        ok = httpx.get(url, headers=live_stack.agtools_headers(), timeout=10)
        assert ok.status_code == 200
        wrong = httpx.get(
            url, headers={"Authorization": f"Bearer {live_stack.credentials['agcore_office_token']}"}, timeout=10
        )
        assert wrong.status_code == 401

    def test_office_capabilities_resolve_to_their_owning_service(self, live_stack, agcore):
        tools = raise_for_status(
            agcore.get("/api/v1/agent/workflows/tools"), "workflow tools"
        ).json()
        availability = tools["office_availability"]
        assert set(availability) == {
            "workspace.rag.search", "workspace.file.write",
            "office.xlsx.analyze", "office.docx.compare", "office.pptx.generate",
        }
        assert availability["workspace.rag.search"]["service"] == "agcore"
        assert availability["workspace.file.write"]["service"] == "agcore"
        for capability in ("office.xlsx.analyze", "office.docx.compare", "office.pptx.generate"):
            assert availability[capability]["service"] == "agtools"
            assert availability[capability]["status"] == "available"
            assert availability[capability]["adapter"] == "runtime"

    def test_the_provider_hop_carries_the_provider_key_not_the_route_token(self, live_stack):
        """The Gateway authenticates to its provider with the provider key, never a caller token."""

        before = len(live_stack.provider.requests)
        response = httpx.post(
            f"{live_stack.url('gateway')}/internal/{SERVICE}/chat/completions",
            json={"model": "custom/fakechat", "messages": [{"role": "user", "content": "ping"}]},
            headers=live_stack.gateway_headers(),
            timeout=20,
        )
        assert response.status_code == 200
        forwarded = live_stack.provider.requests[before:]
        assert forwarded and forwarded[-1]["path"].endswith("/chat/completions")
        assert forwarded[-1]["authorization"] == "Bearer provider-key-chat"
        assert live_stack.credentials["gateway_route_token"] not in (forwarded[-1]["authorization"] or "")

    def test_the_embedding_model_is_the_gateways_declaration(self, live_stack, agcore):
        response = httpx.post(
            f"{live_stack.url('gateway')}/internal/{SERVICE}/embeddings",
            json={"model": "custom/fakeembed", "input": ["alpha beta", "gamma"]},
            headers=live_stack.gateway_headers(),
            timeout=20,
        )
        assert response.status_code == 200
        payload = response.json()
        assert len(payload["embeddings"]) == 2
        assert {len(vector) for vector in payload["embeddings"]} == {EMBEDDING_DIMENSION}
        manifest = raise_for_status(agcore.get("/api/v1/knowledge/capabilities"), "knowledge manifest").json()
        workspace_provider = next(
            item for item in manifest["providers"] if item["provider"] == "workspace"
        )
        assert "vector" in workspace_provider["search_modes"]
        assert "hybrid" in workspace_provider["search_modes"]


# ---------------------------------------------------------------------------------------
# WP-03 §5.1 — RAG
# ---------------------------------------------------------------------------------------
TEXT_ALPHA = (
    "Solar inverter efficiency degrades by 0.5 percent per year. "
    "The maintenance crew inspects string voltages every quarter.\n"
)
TEXT_BETA = (
    "Wind turbine gearbox oil is sampled every six months. "
    "Blade erosion inspections follow the offshore schedule.\n"
)


@pytest.fixture(scope="module")
def rag_workspace(agcore):
    workspace_id = agcore.create_workspace("rag-qualification")
    alpha = agcore.upload(workspace_id, "solar-notes.md", TEXT_ALPHA.encode(), "text/markdown")
    beta = agcore.upload(workspace_id, "wind-notes.md", TEXT_BETA.encode(), "text/markdown")
    agcore.wait_indexed(workspace_id, alpha["file_id"])
    agcore.wait_indexed(workspace_id, beta["file_id"])
    return {"workspace_id": workspace_id, "alpha": alpha, "beta": beta}


class TestWp03Rag:
    def test_workspace_files_are_indexed_with_chunks_and_vectors(self, rag_workspace, agcore):
        workspace_id = rag_workspace["workspace_id"]
        state = agcore.file_metadata(workspace_id, rag_workspace["alpha"]["file_id"])
        assert state["index_status"] == "READY"
        result = agcore.search(query="inverter efficiency", workspace_id=workspace_id, top_k=5)
        assert result["total_matches"] >= 1
        hit = result["results"][0]
        assert hit["document"]["name"] == "solar-notes.md"
        assert hit["excerpt"]
        assert hit["citation"]["citation_id"]
        assert hit["vector_score"] is not None or "vector" in hit["matched_by"]

    def test_keyword_search_matches_the_exact_term(self, rag_workspace, agcore):
        result = agcore.search(query="gearbox", workspace_id=rag_workspace["workspace_id"], mode="keyword")
        assert result["mode_effective"] == "keyword"
        assert [hit["document"]["name"] for hit in result["results"]] == ["wind-notes.md"]

    def test_vector_search_uses_the_embedding_provider(self, rag_workspace, agcore):
        result = agcore.search(query="gearbox oil sampling", workspace_id=rag_workspace["workspace_id"], mode="vector")
        assert result["provider_status"]["embedding"] == "ok"
        assert result["results"], result
        assert any("vector" in hit["matched_by"] for hit in result["results"])

    def test_hybrid_search_ranks_with_rrf(self, rag_workspace, agcore):
        result = agcore.search(query="quarterly inverter inspection", workspace_id=rag_workspace["workspace_id"], mode="hybrid")
        assert result["mode_effective"] == "hybrid"
        assert result["results"]
        top = result["results"][0]
        assert top["document"]["name"] == "solar-notes.md"
        assert {"keyword", "vector"} & set(top["matched_by"])

    def test_incremental_indexing_picks_up_a_new_document(self, rag_workspace, agcore):
        workspace_id = rag_workspace["workspace_id"]
        extra = agcore.upload(
            workspace_id,
            "hydro-notes.md",
            b"Hydro plant turbine cavitation is monitored monthly.\n",
            "text/markdown",
        )
        agcore.wait_indexed(workspace_id, extra["file_id"])
        result = agcore.search(query="cavitation", workspace_id=workspace_id, mode="keyword")
        assert [hit["document"]["name"] for hit in result["results"]] == ["hydro-notes.md"]

    def test_editing_a_file_re_indexes_only_that_file(self, rag_workspace, agcore):
        workspace_id = rag_workspace["workspace_id"]
        beta_id = rag_workspace["beta"]["file_id"]
        replaced = (
            "Wind turbine gearbox oil is sampled every six months. "
            "A new remote sensor flag monitors yaw misalignment continuously.\n"
        )
        update = agcore.write_file(workspace_id, "wind-notes.md", replaced)
        assert update.status_code in (200, 201), update.text
        revision = update.json()["revision"]
        assert revision >= 2
        agcore.wait_indexed(workspace_id, beta_id)
        found = agcore.search(query="yaw misalignment", workspace_id=workspace_id, mode="keyword")
        assert [hit["document"]["name"] for hit in found["results"]] == ["wind-notes.md"]
        assert found["results"][0]["document"]["revision"] == revision
        stale = agcore.search(query="blade erosion", workspace_id=workspace_id, mode="keyword")
        assert all(hit["document"]["name"] != "wind-notes.md" for hit in stale["results"])

    def test_renaming_a_document_keeps_it_searchable(self, rag_workspace, agcore):
        workspace_id = rag_workspace["workspace_id"]
        beta_id = rag_workspace["beta"]["file_id"]
        response = agcore.client.patch(
            f"/api/v1/workspaces/{workspace_id}/files/{beta_id}",
            json={"name": "wind-notes-renamed.md"},
            headers=agcore.stack.user_headers(),
        )
        assert response.status_code == 200, response.text
        found = agcore.search(query="gearbox", workspace_id=workspace_id, mode="keyword")
        assert any(hit["document"]["name"] == "wind-notes-renamed.md" for hit in found["results"])

    def test_deleting_a_document_removes_it_from_search(self, rag_workspace, agcore):
        workspace_id = rag_workspace["workspace_id"]
        beta_id = rag_workspace["beta"]["file_id"]
        response = agcore.delete(f"/api/v1/workspaces/{workspace_id}/files/{beta_id}")
        assert response.status_code in (200, 204), response.text
        found = agcore.search(query="gearbox", workspace_id=workspace_id, mode="keyword")
        assert all(hit["document"]["document_id"] != beta_id for hit in found["results"])

    def test_same_name_different_revision_is_distinguished(self, agcore):
        workspace_id = agcore.create_workspace("revision-qualification")
        first = agcore.upload(workspace_id, "policy.md", b"Revision one policy: alpha rule.\n", "text/markdown")
        agcore.wait_indexed(workspace_id, first["file_id"])
        second = agcore.upload(
            workspace_id, "policy.md", b"Revision two policy: beta rule.\n", "text/markdown", overwrite=True
        )
        agcore.wait_indexed(workspace_id, second["file_id"])
        hits = agcore.search(query="beta rule", workspace_id=workspace_id, mode="keyword")["results"]
        assert hits and hits[0]["document"]["name"] == "policy.md"
        assert hits[0]["document"]["revision"] == second["revision"] >= 2
        old = agcore.search(query="alpha rule", workspace_id=workspace_id, mode="keyword")["results"]
        assert all(hit["document"]["revision"] >= 2 for hit in old) or not old

    def test_embedding_dimension_change_is_absorbed_by_a_reindex(self, rag_workspace, agcore, live_stack):
        """A provider that changes vector width must not mix two index keys."""

        workspace_id = rag_workspace["workspace_id"]
        provider = live_stack.provider
        original = provider.dimension
        provider.dimension = 32
        try:
            changed = agcore.upload(
                workspace_id,
                "dimension-change.md",
                b"Dimension change probe: capacitor bank telemetry.\n",
                "text/markdown",
            )
            state = agcore.wait_indexed(workspace_id, changed["file_id"])
            assert state["index_status"] == "READY"
            result = agcore.search(query="capacitor bank", workspace_id=workspace_id, mode="hybrid")
            assert any(hit["document"]["name"] == "dimension-change.md" for hit in result["results"])
            assert result["provider_status"]["embedding"] == "ok"
        finally:
            provider.dimension = original

    def test_embedding_provider_failure_degrades_to_keyword(self, rag_workspace, agcore, live_stack):
        workspace_id = rag_workspace["workspace_id"]
        live_stack.provider.fail_embeddings = True
        try:
            result = agcore.search(query="inverter efficiency", workspace_id=workspace_id, mode="hybrid")
        finally:
            live_stack.provider.fail_embeddings = False
        assert result["results"], "keyword fallback must still answer"
        assert result["mode_effective"] == "keyword"
        assert result["degraded"] is True
        assert result["provider_status"]["embedding"] in ("failed", "unavailable")
        assert result["degradation_reason"]

    def test_multi_document_large_corpus_respects_top_k(self, agcore):
        workspace_id = agcore.create_workspace("corpus-qualification")
        long_text = "\n".join(
            f"Section {index}: pump station {index} reports pressure drop value {index * 7} kilopascal."
            for index in range(400)
        )
        files = [agcore.upload(workspace_id, "long-manual.md", long_text.encode(), "text/markdown")]
        for index in range(10):
            files.append(
                agcore.upload(
                    workspace_id,
                    f"note-{index}.md",
                    f"Note {index}: pump station maintenance log entry {index}.\n".encode(),
                    "text/markdown",
                )
            )
        for item in files:
            agcore.wait_indexed(workspace_id, item["file_id"], timeout=120)
        result = agcore.search(query="pump station pressure", workspace_id=workspace_id, top_k=5)
        assert 1 <= len(result["results"]) <= 5
        assert all(hit["excerpt"] for hit in result["results"])
        assert all(hit["locator"] for hit in result["results"])


class TestWp03PdfThroughWorkspace:
    """A PDF uploaded to the workspace is parsed by AGTools and cited page by page."""

    def test_pdf_pages_are_indexed_and_cited_by_page(self, agcore):
        workspace_id = agcore.create_workspace("pdf-qualification")
        pages = [
            f"Chapter one, page {number}: district heating pipeline pressure guideline {number}."
            for number in range(1, 5)
        ]
        uploaded = agcore.upload(workspace_id, "grid-manual.pdf", build_pdf(pages), "application/pdf")
        state = agcore.wait_indexed(workspace_id, uploaded["file_id"], timeout=180)
        assert state["index_status"] == "READY", state
        result = agcore.search(query="district heating pipeline pressure", workspace_id=workspace_id, top_k=5)
        assert result["results"]
        pages_cited = {hit["locator"].get("page") for hit in result["results"]}
        assert any(page is not None for page in pages_cited), result["results"]
        assert all(hit["citation"]["citation_id"] for hit in result["results"])
