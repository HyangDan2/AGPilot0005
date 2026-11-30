"""WO-UAT-01 WP-02/WP-05: the unified workspace reader (UAT-01, UAT-03, UAT-08 at unit level).

The AGTools read-inline call is replaced by a deterministic fake that behaves like the real PDF
engine (page nodes carrying page identity, a resumable cursor). The live three-process path is
covered by the Pi qualification run.
"""

from __future__ import annotations

import pytest

from app.knowledge.contracts import DocNode, DocumentRef, Locator, NodeKind, ReadResponse, ReadStats
from app.workspace.config import WorkspaceSettings
from app.workspace.embedding import LocalHashEmbeddingProvider
from app.workspace.indexer import WorkspaceIndexer
from app.workspace.manager import WorkspaceManager
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore
from app.workspace.tools import ToolInvocationContext, WorkspaceToolAdapter
from tests.test_r2_workspace_api import ParagraphIngestor

PAGES = {1: "Cover page", 2: "Contents", 3: "평가 항목 A: 안전성 " * 40, 4: "평가 항목 B: 성능 " * 40}
LABELS = {1: "i", 2: "ii", 3: "1", 4: "2"}


class Scope:
    tenant_id, owner_id, service_id, authenticated = "default_tenant", "owner_a", "hd2ai-beta", True


class FakeAgtools:
    """Mimics AGTools PdfEngine: pages in order, ``page:<n>`` cursor when max_chars is reached."""

    def __init__(self, pages=PAGES, fail=None):
        self.pages, self.fail, self.calls = pages, fail, []

    def read_inline(self, *, name, mime_type, data, request):
        self.calls.append(request)
        if self.fail:
            raise self.fail
        wanted = request.pages or sorted(self.pages)
        if request.cursor:
            start = int(request.cursor.split(":")[1])
            wanted = [p for p in wanted if p >= start]
        nodes, used, cursor = [], 0, None
        for number in wanted:
            text = self.pages[number]
            if nodes and used + len(text) > request.max_chars:
                cursor = f"page:{number}"
                break
            used += len(text)
            nodes.append(DocNode(
                node_id=f"p{number}", kind=NodeKind.PARAGRAPH, text=text, locator=Locator(kind="page", page=number),
                meta={"pdf_page_index": number - 1, "pdf_page_number": number, "printed_page_label": LABELS.get(number)},
            ))
        return ReadResponse(
            document=DocumentRef(document_id="ws-inline-read", name=name, mime_type=mime_type),
            nodes=nodes, truncated=cursor is not None, next_cursor=cursor, stats=ReadStats(pages=len(self.pages)),
        )


@pytest.fixture()
def env(tmp_path):
    settings = WorkspaceSettings.for_testing(tmp_path)
    store = WorkspaceStore(settings.resolved_db_path())
    storage = WorkspaceStorage(settings.resolved_storage_root(), max_file_bytes=settings.max_file_bytes)
    manager = WorkspaceManager(store, storage, settings)
    fake = FakeAgtools()
    tools = WorkspaceToolAdapter(manager, None, None, agtools=fake)
    workspace = manager.create_workspace(Scope(), "reader")
    indexer = WorkspaceIndexer(manager, settings, ParagraphIngestor(), embedder=LocalHashEmbeddingProvider(settings))
    return manager, tools, workspace.workspace_id, fake, indexer


def _upload(manager, workspace_id, name, data=b"%PDF-1.7 fake bytes"):
    return manager.upload_file(workspace_id, Scope(), name, [data]).file_id


def _read(tools, workspace_id, **arguments):
    out = tools.invoke("workspace_read_file", {"workspace_id": workspace_id, **arguments},
                       ToolInvocationContext(scope=Scope(), context_budget=32000))
    return out


def test_uat03_unindexed_pdf_is_read_directly_with_page_identity(env):
    manager, tools, ws, fake, _ = env
    file_id = _upload(manager, ws, "report.pdf")

    out = _read(tools, ws, file_id=file_id, page_range="3")

    assert out["status"] == "ok", out
    result = out["result"]
    assert result["reader_mode"] == "direct_parse" and result["index_status"] != "READY"
    assert "안전성" in result["text"] and "성능" not in result["text"]
    assert result["pages"] == [{"pdf_page_index": 2, "pdf_page_number": 3, "printed_page_label": "1", "chars": len(PAGES[3].strip())}]
    assert fake.calls[-1].pages == [3]


def test_uat08_cursor_reads_every_page_once_in_order(env):
    manager, tools, ws, fake, _ = env
    file_id = _upload(manager, ws, "long.pdf")
    seen, cursor = [], None
    for _ in range(10):
        args = {"file_id": file_id, "max_tokens": 300}
        if cursor:
            args["cursor"] = cursor
        result = _read(tools, ws, **args)["result"]
        seen.extend(page["pdf_page_number"] for page in result["pages"])
        cursor = result["next_cursor"]
        if not result["has_more"]:
            break
    assert seen == [1, 2, 3, 4]  # no page skipped, none repeated


def test_cursor_from_an_older_revision_is_stale(env):
    manager, tools, ws, fake, _ = env
    file_id = _upload(manager, ws, "edit.pdf")
    cursor = _read(tools, ws, file_id=file_id, max_tokens=300)["result"]["next_cursor"]
    assert cursor
    manager.upload_file(ws, Scope(), "edit.pdf", [b"%PDF-1.7 changed"], overwrite=True)

    out = _read(tools, ws, file_id=file_id, cursor=cursor)

    assert out["status"] == "error" and out["error"]["code"] == "stale_reference"


def test_forged_or_foreign_cursor_is_refused(env):
    manager, tools, ws, fake, _ = env
    first = _upload(manager, ws, "a.pdf")
    second = _upload(manager, ws, "b.pdf", b"%PDF-1.7 other")
    cursor = _read(tools, ws, file_id=first, max_tokens=300)["result"]["next_cursor"]
    assert _read(tools, ws, file_id=second, cursor=cursor)["error"]["code"] == "cursor_invalid"
    assert _read(tools, ws, file_id=first, cursor="not-a-cursor")["error"]["code"] == "cursor_invalid"


def test_start_chunk_uses_the_index_when_ready_and_the_original_when_not(env):
    manager, tools, ws, fake, indexer = env
    text_id = _upload(manager, ws, "notes.md", "첫째 단락\n\n둘째 단락\n\n셋째 단락".encode())
    indexer.run_pending(limit=10, workspace_id=ws)
    pending_pdf = _upload(manager, ws, "pending.pdf")  # uploaded after the indexer ran: PENDING

    indexed = _read(tools, ws, file_id=text_id, mode="indexed_chunks", start_chunk=1, max_chunks=1)["result"]
    assert indexed["reader_mode"] == "indexed_chunks"
    assert [c["chunk_index"] for c in indexed["chunks"]] == [1] and indexed["has_more"] is True
    following = _read(tools, ws, file_id=text_id, cursor=indexed["next_cursor"])["result"]
    assert [c["chunk_index"] for c in following["chunks"]][0] == 2

    # the pending PDF has no index: auto with start_chunk falls back to the original
    fallback = _read(tools, ws, file_id=pending_pdf, start_chunk=0)["result"]
    assert fallback["reader_mode"] == "direct_parse"


def test_explicit_indexed_mode_on_unindexed_file_reports_index_not_ready_with_recovery(env):
    manager, tools, ws, fake, _ = env
    file_id = _upload(manager, ws, "fresh.pdf")
    out = _read(tools, ws, file_id=file_id, mode="indexed_chunks")
    assert out["error"]["code"] == "index_not_ready"
    assert out["error"]["context"]["recovery"] == "direct_parse"


def test_image_and_scanned_pages_say_text_not_available_with_vision_recovery(env):
    manager, tools, ws, fake, _ = env
    image = _upload(manager, ws, "figure.png", b"\x89PNG\r\n\x1a\nfake")
    out = _read(tools, ws, file_id=image)
    assert out["error"]["code"] == "text_not_available" and out["error"]["context"]["recovery"] == "vision"

    fake.pages = {1: ""}
    scanned = _upload(manager, ws, "scan.pdf", b"%PDF-1.7 scan")
    out = _read(tools, ws, file_id=scanned)
    assert out["error"]["code"] == "text_not_available"


def test_parser_outage_is_parser_failed_not_file_not_found(env):
    manager, tools, ws, fake, _ = env
    file_id = _upload(manager, ws, "x.pdf")
    fake.fail = ConnectionError("agtools down")
    out = _read(tools, ws, file_id=file_id)
    assert out["error"]["code"] == "parser_failed" and out["error"]["context"].get("retryable") is True


def test_text_file_raw_cursor_has_no_gap_and_no_overlap(env):
    manager, tools, ws, fake, _ = env
    body = "".join(f"line-{i:04d}\n" for i in range(400))
    file_id = _upload(manager, ws, "log.txt", body.encode())
    pieces, cursor = [], None
    for _ in range(50):
        args = {"file_id": file_id, "max_tokens": 64}
        if cursor:
            args["cursor"] = cursor
        result = _read(tools, ws, **args)["result"]
        assert result["reader_mode"] == "raw_text"
        pieces.append(result["text"])
        cursor = result["next_cursor"]
        if not result["has_more"]:
            break
    assert "".join(pieces) == body


def test_unknown_mode_and_bad_page_range_are_invalid_request(env):
    manager, tools, ws, fake, _ = env
    file_id = _upload(manager, ws, "y.pdf")
    assert _read(tools, ws, file_id=file_id, mode="magic")["error"]["code"] == "invalid_request"
    assert _read(tools, ws, file_id=file_id, page_range="5-2")["error"]["code"] == "invalid_request"


def _retrieval_tools(manager, settings_root):
    from app.workspace.citations import CitationService
    from app.workspace.context import ContextAssembler
    from app.workspace.retrieval import WorkspaceRetriever

    settings = manager.settings
    embedder = LocalHashEmbeddingProvider(settings)
    retriever = WorkspaceRetriever(manager.store, settings, embedder)
    assembler = ContextAssembler(manager.store, settings, retriever, CitationService(manager.store))
    return WorkspaceToolAdapter(manager, retriever, assembler, agtools=FakeAgtools())


def test_uat04_search_hit_is_read_through_its_cursor_with_neighbours(env, tmp_path):
    manager, _, ws, _, indexer = env
    tools = _retrieval_tools(manager, tmp_path)
    paragraphs = [f"일반 설명 단락 {i}" for i in range(6)]
    paragraphs[3] = "평가 항목 안전성 기준: 누설 전류 0.5mA 이하"
    file_id = _upload(manager, ws, "spec.md", "\n\n".join(paragraphs).encode())
    indexer.run_pending(limit=10, workspace_id=ws)
    ctx = ToolInvocationContext(scope=Scope(), context_budget=32000)

    found = tools.invoke("workspace_retrieve", {"workspace_id": ws, "query": "안전성 기준 누설 전류",
                                                "mode": "keyword", "file_id": file_id, "neighbor_chunks": 1}, ctx)
    assert found["status"] == "ok", found
    hit = found["result"]["retrieved"][0]
    assert hit["chunk_index"] == 3 and hit["document_ref"].startswith(f"workspace:{file_id}@")
    assert hit["citation_ref"] and hit["read_cursor"]
    assert {n["chunk_index"] for n in hit["neighbor_chunks"]} == {2, 4}
    assert found["result"]["coverage_note"] == "search_results_are_excerpts"

    read = tools.invoke("workspace_read_file", {"workspace_id": ws, "file_id": file_id, "cursor": hit["read_cursor"]}, ctx)
    result = read["result"]
    assert result["reader_mode"] == "indexed_chunks"
    assert result["chunks"][0]["chunk_index"] == 2 and "누설 전류" in result["text"]


def test_search_with_no_hits_is_flagged_not_reported_as_absent_content(env, tmp_path):
    manager, _, ws, _, indexer = env
    tools = _retrieval_tools(manager, tmp_path)
    _upload(manager, ws, "a.md", "전혀 관계없는 내용".encode())
    indexer.run_pending(limit=10, workspace_id=ws)
    out = tools.invoke("workspace_retrieve", {"workspace_id": ws, "query": "존재하지않는토큰xyz", "mode": "keyword"},
                       ToolInvocationContext(scope=Scope(), context_budget=32000))
    assert out["result"]["no_search_results"] is True
    assert out["result"]["coverage_note"] == "search_results_are_excerpts"


class VisionAgtools(FakeAgtools):
    def __init__(self, analysed=True):
        super().__init__()
        self.analysed, self.vision_calls = analysed, []

    def vision_analyze_page(self, *, name, mime_type, data, page, region, prompt, tenant=None):
        self.vision_calls.append((name, mime_type, page, region, prompt))
        source = {"pdf_page_index": (page or 1) - 1, "pdf_page_number": page, "printed_page_label": LABELS.get(page)}
        if not self.analysed:
            return {"available": False, "analysed": False, "text": "", "error": "vision_unavailable", "source": source}
        return {"available": True, "analysed": True, "text": "막대그래프: 2024년 매출 증가", "engine": "gateway",
                "model": "vision", "source": source}


def test_uat05_page_figure_is_analysed_with_document_and_page_evidence(env):
    manager, _, ws, _, _ = env
    vision = VisionAgtools()
    tools = WorkspaceToolAdapter(manager, None, None, agtools=vision)
    file_id = _upload(manager, ws, "report.pdf")
    out = tools.invoke("workspace_view_page", {"workspace_id": ws, "file_id": file_id, "page": 3,
                                               "region": [0, 0.5, 1, 1], "question": "그림을 설명해"},
                       ToolInvocationContext(scope=Scope(), context_budget=32000))
    assert out["status"] == "ok", out
    result = out["result"]
    assert result["analysed"] is True and "막대그래프" in result["text"]
    assert result["source"]["document_ref"].startswith(f"workspace:{file_id}@")
    assert result["source"]["pdf_page_number"] == 3 and result["source"]["printed_page_label"] == "1"
    assert vision.vision_calls == [("report.pdf", "application/pdf", 3, [0, 0.5, 1, 1], "그림을 설명해")]


def test_uat05_without_vision_the_tool_fails_explicitly(env):
    manager, _, ws, _, _ = env
    tools = WorkspaceToolAdapter(manager, None, None, agtools=VisionAgtools(analysed=False))
    file_id = _upload(manager, ws, "scan.png", b"\x89PNG\r\n\x1a\nfake")
    out = tools.invoke("workspace_view_page", {"workspace_id": ws, "file_id": file_id},
                       ToolInvocationContext(scope=Scope(), context_budget=32000))
    assert out["status"] == "error" and out["error"]["code"] == "vision_unavailable"
    assert "do not describe" in out["error"]["message"]


def test_vision_is_never_called_for_a_file_outside_the_callers_scope(env):
    manager, _, ws, _, _ = env
    vision = VisionAgtools()
    tools = WorkspaceToolAdapter(manager, None, None, agtools=vision)
    file_id = _upload(manager, ws, "private.pdf")

    class Intruder(Scope):
        owner_id = "mallory"

    out = tools.invoke("workspace_view_page", {"workspace_id": ws, "file_id": file_id, "page": 1},
                       ToolInvocationContext(scope=Intruder(), context_budget=32000))
    assert out["status"] == "error" and vision.vision_calls == []
