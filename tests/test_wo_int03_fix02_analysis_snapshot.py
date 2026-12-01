"""WO-INT-03 FIX-02 (KI-05): the analysis snapshot carries evidence coverage and partial reasons,
identically over REST, SSE and after a restart (fresh orchestrator over the same repository)."""

from __future__ import annotations

import json

import pytest

from tests.test_task_orchestrator import Documents, Model, setup


class _FailingSecondDocument(Documents):
    """``doc_two`` cannot be listed: the analysis must say so per document."""

    async def list_chunks(self, doc_id, cursor=None, limit=100):
        if doc_id == "doc_two":
            raise RuntimeError("document_unavailable")
        return await super().list_chunks(doc_id, cursor, limit)


@pytest.mark.asyncio
async def test_completed_analysis_reports_full_coverage(tmp_path):
    repo, model, docs, orchestrator = setup(tmp_path)
    job = await orchestrator.create("a", "hd2ai-beta", "모든 함수 설명", ["doc_sdk"])
    await orchestrator.tasks[job["job_id"]]

    snapshot = orchestrator.get(job["job_id"], "a", "hd2ai-beta")

    assert snapshot["status"] == "completed"
    coverage = snapshot["evidence_coverage"]
    assert coverage["status"] == "covered" and coverage["requested"] == 1 and coverage["covered"] == 1
    assert coverage["entries"][0]["reference"]["source_type"] == "agtools_document"
    assert coverage["entries"][0]["reads"] == 17
    assert snapshot["missing_references"] == [] and snapshot["partial_reasons"] == {}
    (source,) = snapshot["sources"]
    assert source["kind"] == "agtools_document" and source["id"] == "doc_sdk"
    assert source["title"]  # the task's recorded document title, never empty
    assert source["status"] == "available" and source["reason"] is None
    json.dumps(snapshot)  # SSE frames are json.dumps(snapshot)


@pytest.mark.asyncio
async def test_partial_reasons_survive_a_restart(tmp_path):
    repo, model, docs, orchestrator = setup(tmp_path, Model(reject=True))
    job = await orchestrator.create("a", "hd2ai-beta", "전체 요약", ["doc_sdk"])
    await orchestrator.tasks[job["job_id"]]
    before = orchestrator.get(job["job_id"], "a", "hd2ai-beta")
    assert before["status"] == "partial"

    # "Restart": a brand new orchestrator over the same on-disk repository.
    _, _, _, restarted = setup(tmp_path)
    after = restarted.get(job["job_id"], "a", "hd2ai-beta")

    for field in ("evidence_coverage", "missing_references", "partial_reasons", "sources", "status"):
        assert after[field] == before[field], field


@pytest.mark.asyncio
async def test_unreadable_document_is_named_with_its_reason(tmp_path):
    repo, model, docs, orchestrator = setup(tmp_path, docs=_FailingSecondDocument())
    job = await orchestrator.create("a", "hd2ai-beta", "두 문서 비교", ["doc_one", "doc_two"])
    try:
        await orchestrator.tasks[job["job_id"]]
    except Exception:
        pass

    snapshot = orchestrator.get(job["job_id"], "a", "hd2ai-beta")

    assert snapshot["status"] in ("partial", "failed")
    missing = {entry["reference"]["document_id"]: entry for entry in snapshot["evidence_coverage"]["entries"]
               if entry["status"] != "covered"}
    assert "doc_two" in missing and missing["doc_two"]["missing_reason"]
    assert any("doc_two" in ref for ref in snapshot["missing_references"])
    assert snapshot["partial_reasons"]


@pytest.mark.asyncio
async def test_no_documents_means_no_coverage_fields(tmp_path):
    repo, model, docs, orchestrator = setup(tmp_path, Model(intent="conversation", scope="none"))
    job = await orchestrator.create("a", "hd2ai-beta", "안녕", [])
    await orchestrator.tasks[job["job_id"]]
    snapshot = orchestrator.get(job["job_id"], "a", "hd2ai-beta")
    assert "evidence_coverage" not in snapshot
