"""WO-R3.1 WO-01: XLSX/image indexing through the existing AGTools parser, and per-file capability state.

Production UAT (2026-12-01): sales.xlsx and chart.png showed FAILED ("no parser for ...") although
both files were valid and readable. XLSX is indexed by AGTools' sheet parser; an image is indexed
only through a vision description, and without one it is SKIPPED (text index not applicable).
"""

from __future__ import annotations

import httpx

from app.workspace.capabilities import file_capabilities
from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import IndexState
from app.workspace.ingest import AGToolsIngestor, CompositeIngestor, ExtractionError

from tests.test_r2_workspace_indexing import StubIngestor, _upload, env  # noqa: F401  (fixture)


def _agtools(handler, tmp_path):
    settings = WorkspaceSettings.for_testing(tmp_path, agtools_enabled=True)
    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://agtools.local/api/v1")
    return settings, AGToolsIngestor(settings, tenant_id="t", owner_id="o", client=client)


def test_xlsx_and_images_are_routed_to_the_agtools_parser(tmp_path):
    settings = WorkspaceSettings.for_testing(tmp_path, agtools_enabled=True)
    composite = CompositeIngestor(settings).for_scope("t", "o")
    for name in ("sales.xlsx", "chart.png", "photo.jpg", "scan.webp", "spec.pdf", "deck.pptx", "minutes.docx"):
        assert composite.supports(name, None), name


def test_xlsx_chunks_keep_the_sheet_name_as_their_locator(tmp_path):
    def handler(request):
        path = request.url.path
        if request.method == "POST":
            return httpx.Response(202, json={"document_id": "d1"})
        if path.endswith("/status"):
            return httpx.Response(200, json={"status": "completed"})
        if path.endswith("/outline"):
            return httpx.Response(200, json={"sections": [{"section_id": "sec_0001", "title": "분기매출"}]})
        if path.endswith("/chunks"):
            return httpx.Response(200, json={"chunks": [{"chunk_id": "c1", "section_id": "sec_0001"}]})
        if path.endswith("/chunks/c1"):
            return httpx.Response(200, json={
                "content": "[분기매출] rows 2-5\n분기\t매출\nQ4\t180", "token_count": 9,
                "source": {"type": "xlsx", "page": 1, "sheet": "분기매출", "row_start": 2, "row_end": 5},
            })
        return httpx.Response(404)

    _, ingestor = _agtools(handler, tmp_path)
    result = ingestor.extract("sales.xlsx", None, b"PK..")
    assert result.chunks[0].section == "분기매출" and result.chunks[0].page_number == 1


def test_image_without_a_vision_description_has_no_extractable_text(tmp_path):
    def handler(request):
        path = request.url.path
        if request.method == "POST":
            return httpx.Response(202, json={"document_id": "d1"})
        if path.endswith("/status"):
            return httpx.Response(200, json={"status": "completed"})
        if path.endswith("/outline"):
            return httpx.Response(200, json={"sections": []})
        if path.endswith("/chunks"):
            return httpx.Response(200, json={"chunks": []})
        if path.endswith("/text"):
            return httpx.Response(200, json={"text": ""})
        return httpx.Response(404)

    _, ingestor = _agtools(handler, tmp_path)
    try:
        ingestor.extract("chart.png", "image/png", b"\x89PNG")
    except ExtractionError as exc:
        assert exc.code == "no_extractable_text"
    else:  # pragma: no cover
        raise AssertionError("expected no_extractable_text")


def test_a_valid_file_without_indexable_text_is_skipped_not_failed(env):
    env.stub.error = ExtractionError("no_extractable_text", "image has no text without a vision description")
    uploaded = _upload(env, name="chart.png", content=b"\x89PNG fake")
    env.indexer.run_pending(limit=5)
    record = env.store.get_file(env.workspace_id, uploaded.file_id)
    assert record["index_status"] == IndexState.SKIPPED.value
    job = env.store.list_jobs(env.workspace_id, file_id=uploaded.file_id)[0]
    assert job["state"] == IndexState.SKIPPED.value and job["attempts"] == 1  # not retried

    identity = env.manager.file_identity(record)
    assert identity.capabilities["text_index"] == "not_applicable"
    assert identity.capabilities["text_index_reason"] == "no_extractable_text"
    assert identity.capabilities["direct_read"] == "vision_only"
    assert identity.capabilities["vision"] == "supported"

    summary = env.indexer.status(env.workspace_id, env.scope)
    assert summary.skipped == 1 and summary.failed == 0


def test_capabilities_are_reported_independently():
    pdf = file_capabilities("spec.pdf", None, "READY", None, textual=False, embeddings_enabled=True)
    assert pdf == {"direct_read": "supported", "text_index": "ready", "vector_index": "ready",
                   "vision": "supported", "ocr": "unavailable"}

    # Text index fine, embeddings failed: only the vector capability is failed.
    sheet = file_capabilities("sales.xlsx", None, "READY", "embedding_timeout", textual=False, embeddings_enabled=True)
    assert sheet["text_index"] == "ready" and sheet["vector_index"] == "failed" and sheet["vision"] == "not_applicable"

    code = file_capabilities("app.py", "text/x-python", "FAILED", "storage_unavailable", textual=True, embeddings_enabled=True)
    assert code["direct_read"] == "supported" and code["text_index"] == "failed"
    assert code["text_index_error"] == "storage_unavailable" and code["ocr"] == "not_applicable"

    blob = file_capabilities("archive.bin", None, "SKIPPED", "unsupported_media_type", textual=False, embeddings_enabled=False)
    assert blob["direct_read"] == "unsupported" and blob["text_index"] == "not_applicable"
    assert blob["vector_index"] == "not_applicable"


def test_ocr_capability_follows_the_deployment(monkeypatch):
    monkeypatch.setenv("AGCORE_OCR_AVAILABLE", "true")
    assert file_capabilities("scan.pdf", None, None, None, textual=False, embeddings_enabled=True)["ocr"] == "available"
