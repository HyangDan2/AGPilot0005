"""WO-R3.1 WO-01/WO-03: production UAT "처리량" search miss.

Root cause: workspace_search_text read only raw text, so a PDF was skipped silently and the model got
"no match" for a file that was never searched. Binary documents are now searched in their indexed
text (with page locator), and files that could not be searched are reported as such.
"""

from __future__ import annotations

from app.workspace.tools import ToolInvocationContext

from tests.test_wo_uat01_reader import Scope, _upload, env  # noqa: F401  (fixture)


BINARY = b"%PDF-1.7\n\xff\xfe\x00\n\n"  # not decodable as text, like a real PDF


def _search(tools, ws, query):
    out = tools.invoke("workspace_search_text", {"workspace_id": ws, "query": query},
                       ToolInvocationContext(scope=Scope(), context_budget=32000))
    assert out["status"] == "ok", out
    return out["result"]


def test_indexed_pdf_is_searched_in_its_indexed_text_with_a_page_locator(env):
    manager, tools, ws, _, indexer = env
    body = "표지\n\n평가 항목 A 안전성\n\n평가 항목 B 성능. 처리량 1,250건/분, 지연 시간 p95 180ms."
    file_id = _upload(manager, ws, "spec.pdf", BINARY + body.encode())
    indexer.run_pending(limit=10, workspace_id=ws)

    result = _search(tools, ws, "처리량")
    assert result["result"] == "matches" and result["skipped_files"] == []
    match = result["matches"][0]
    assert match["file_id"] == file_id and match["searched"] == "indexed_text"
    assert match["occurrences"] == 1 and match["hits"][0]["page"] == 4  # header paragraph is page 1
    assert "1,250건/분" in match["hits"][0]["text"]


def test_an_unindexed_pdf_is_reported_as_not_searched_not_as_no_match(env):
    manager, tools, ws, _, _ = env
    _upload(manager, ws, "pending.pdf", BINARY + "처리량 1,250건".encode())  # indexer never ran

    result = _search(tools, ws, "처리량")
    assert result["matches"] == [] and result["result"] == "not_searched"
    assert result["skipped_files"][0]["name"] == "pending.pdf"
    assert result["skipped_files"][0]["reason"] == "text_index_pending"


def test_plain_text_search_is_unchanged(env):
    manager, tools, ws, _, _ = env
    _upload(manager, ws, "notes.md", "회의: 처리량 목표 확인".encode())
    result = _search(tools, ws, "처리량")
    assert result["result"] == "matches" and result["matches"][0]["hits"][0]["line"] == 1
