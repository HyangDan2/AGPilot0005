"""WO-R3.1 WO-04: the artifact lifecycle against a real AGTools process (skipped without one).

    AGTOOLS_LIVE_URL=http://127.0.0.1:18866/api/v1 AGTOOLS_LIVE_TOKEN=... pytest tests/test_r31_wo04_live_engine.py
"""

from __future__ import annotations

import io
import os

import pytest
from openpyxl import Workbook, load_workbook

from app.workspace.tools import ToolInvocationContext

from tests.test_wo_uat01_reader import Scope, _upload, env  # noqa: F401  (fixture)

LIVE = os.environ.get("AGTOOLS_LIVE_URL")
pytestmark = pytest.mark.skipif(not LIVE, reason="set AGTOOLS_LIVE_URL to a running AGTools")


@pytest.fixture()
def live(env):
    from app.knowledge.providers import AgtoolsProvider

    manager, tools, ws, _, indexer = env
    tools._agtools = AgtoolsProvider(base_url=LIVE, token=os.environ["AGTOOLS_LIVE_TOKEN"])
    return manager, tools, ws


def _call(tools, name, **arguments):
    return tools.invoke(name, arguments, ToolInvocationContext(scope=Scope(), context_budget=32000))


def _bytes(manager, ws, file_id):
    record = manager.store.get_file(ws, file_id)
    return manager.read_revision_bytes(manager.store.get_workspace(ws), record, int(record["revision"]))[0]


def test_xlsx_update_to_a_new_file_with_the_real_engine(live):
    manager, tools, ws = live
    wb = Workbook()
    sheet = wb.active
    sheet.title = "분기매출"
    sheet.append(["분기", "매출", "목표", "달성률"])
    sheet.append(["Q4", 180, 250, "=B2/C2"])
    buf = io.BytesIO()
    wb.save(buf)
    file_id = _upload(manager, ws, "sales.xlsx", buf.getvalue())
    out = _call(tools, "workspace_update_document", workspace_id=ws, file_id=file_id, output_path="sales-v2.xlsx",
                operations=[{"op": "set_cell", "sheet": "분기매출", "cell": "C2", "value": 200}])
    assert out["status"] == "ok", out
    edited = load_workbook(io.BytesIO(_bytes(manager, ws, out["result"]["file_id"])))
    assert edited.sheetnames == ["분기매출"]
    cells = edited["분기매출"]
    assert cells["C2"].value == 200 and cells["B2"].value == 180 and cells["D2"].value == "=B2/C2"


def test_docx_and_pptx_create_then_edit_with_the_real_engine(live):
    from docx import Document

    manager, tools, ws = live
    report = _call(
        tools, "workspace_create_document", workspace_id=ws, path="report.docx",
        blocks=[{"kind": "heading", "text": "Quarterly review"},
                {"kind": "paragraph", "text": "Approved quantity: eight."}],
    )
    assert report["status"] == "ok", report
    report_id = report["result"]["file_id"]
    report_content = _bytes(manager, ws, report_id)
    assert any("Approved quantity: eight." in p.text for p in Document(io.BytesIO(report_content)).paragraphs)

    made = _call(tools, "workspace_create_document", workspace_id=ws, path="deck.pptx",
                 blocks=[{"kind": "heading", "text": "R3.1 개요"}, {"kind": "paragraph", "text": "요약"},
                         {"kind": "heading", "text": "다음 단계"}, {"kind": "paragraph", "text": "R4"}])
    assert made["status"] == "ok", made
    edit = _call(tools, "workspace_update_document", workspace_id=ws, file_id=made["result"]["file_id"],
                 output_path="deck-v2.pptx", operations=[{"op": "replace_text", "find": "다음 단계", "replace": "결론"}])
    assert edit["status"] == "ok", edit
    from pptx import Presentation

    prs = Presentation(io.BytesIO(_bytes(manager, ws, edit["result"]["file_id"])))
    texts = [shape.text_frame.text for slide in prs.slides for shape in slide.shapes if shape.has_text_frame]
    assert any("R3.1 개요" in t for t in texts) and any("결론" in t for t in texts)
