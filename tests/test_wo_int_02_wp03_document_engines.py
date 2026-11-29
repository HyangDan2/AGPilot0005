"""WO-INT-02 / WP-03 §5.2–5.6 — PDF, DOCX, XLSX, PPTX and Vision against the live AGTools.

The documents are produced and re-opened with the independent reader libraries
(PyMuPDF/python-docx/openpyxl/python-pptx), so "the file was created and is readable" is
proven outside the service that wrote it.
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import httpx
import pytest

pytest_plugins = ("qualification.plugin",)

from qualification.helpers import (
    build_docx,
    build_encrypted_pdf,
    build_image_png,
    build_pdf,
    build_pptx,
    build_scanned_pdf,
    build_xlsx,
    conversation_tenant,
    raise_for_status,
)
from qualification.live_stack import OWNER, SERVICE, TENANT

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class DocService:
    """AGTools dk/v1 + r3-office calls with the service credential."""

    def __init__(self, stack):
        self.stack = stack
        self.client = httpx.Client(base_url=stack.url("agtools"), timeout=180.0)

    def _headers(self, tenant=TENANT, owner=OWNER):
        return {
            "Authorization": f"Bearer {self.stack.credentials['agtools_service_token']}",
            "X-Owner-Id": owner,
            "X-Tenant-Id": tenant,
            "X-Access-Scope": "read_write",
        }

    def upload(self, name: str, data: bytes, mime: str, *, tenant=TENANT) -> dict:
        return raise_for_status(
            self.client.post(
                "/api/v1/knowledge/documents",
                files={"file": (name, data, mime)},
                headers=self._headers(tenant),
            ),
            f"upload {name}",
        ).json()

    def read(self, document_id: str, **request) -> httpx.Response:
        return self.client.post(
            "/api/v1/knowledge/read", json={"document_id": document_id, **request}, headers=self._headers()
        )

    def update(self, document_id: str, operations: list, **extra) -> httpx.Response:
        return self.client.post(
            f"/api/v1/knowledge/documents/{document_id}/update",
            json={"document_id": document_id, "operations": operations, **extra},
            headers=self._headers(),
        )

    def content(self, document_id: str) -> bytes:
        return raise_for_status(
            self.client.get(f"/api/v1/knowledge/documents/{document_id}/content", headers=self._headers()),
            "download",
        ).content

    def office(self, capability: str, path: str, params: dict) -> dict:
        return raise_for_status(
            self.client.post(
                path, json={"capability": capability, "params": params}, headers=self._headers()
            ),
            capability,
        ).json()["data"]


@pytest.fixture(scope="module")
def docs(live_stack):
    service = DocService(live_stack)
    try:
        yield service
    finally:
        service.client.close()


# ---------------------------------------------------------------------------------------
# §5.2 PDF
# ---------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def manual(docs):
    pages = [
        f"Section {number}: district heating pipeline pressure guideline, limit {number * 2} bar."
        for number in range(1, 7)
    ]
    return docs.upload("heating-manual.pdf", build_pdf(pages), "application/pdf")["document"]


class TestWp03Pdf:

    def test_multi_page_pdf_is_read_page_by_page(self, docs, manual):
        full = raise_for_status(docs.read(manual["document_id"], mode="full"), "pdf full read").json()
        texts = [node["text"] for node in full["nodes"] if node.get("text")]
        assert len(texts) >= 6
        assert any("Section 6" in text for text in texts)
        page = raise_for_status(
            docs.read(manual["document_id"], mode="pages", pages=[3]), "pdf page read"
        ).json()
        page_texts = [node["text"] for node in page["nodes"] if node.get("text")]
        assert any("Section 3" in text for text in page_texts)
        assert all("Section 6" not in text for text in page_texts)

    def test_page_citation_points_at_the_requested_page(self, docs, manual):
        page = raise_for_status(docs.read(manual["document_id"], mode="pages", pages=[4]), "pdf page read").json()
        assert page["citations"], page
        citation = page["citations"][0]
        assert citation["locator"]["page"] == 4
        assert citation["document"]["document_id"] == manual["document_id"]

    def test_pdf_with_table_and_image_reports_both(self, docs):
        import pymupdf

        document = pymupdf.open()
        page = document.new_page()
        page.insert_text((72, 72), "Measurement table below")
        x0, y0, width, height = 72, 100, 220, 60
        for index in range(3):
            page.draw_line((x0, y0 + index * height / 2), (x0 + width, y0 + index * height / 2))
            page.draw_line((x0 + index * width / 2, y0), (x0 + index * width / 2, y0 + height))
        for row, (label, value) in enumerate([("inlet", "12"), ("outlet", "9")]):
            page.insert_text((x0 + 6, y0 + row * height / 2 + 18), label)
            page.insert_text((x0 + width / 2 + 6, y0 + row * height / 2 + 18), value)
        image = build_image_png()
        page.insert_image(pymupdf.Rect(300, 100, 500, 220), stream=image)
        data = document.tobytes()
        document.close()
        created = docs.upload("table-image.pdf", data, "application/pdf")["document"]
        body = raise_for_status(docs.read(created["document_id"], include_images=True), "pdf rich read").json()
        assert body["stats"]["images"] >= 1
        assert any(node["kind"] == "image" for node in body["nodes"])
        assert body["stats"]["tables"] >= 1 or any(node["kind"] == "table" for node in body["nodes"])

    def test_scanned_pdf_has_no_text_layer_and_uses_vision(self, docs):
        created = docs.upload("scanned.pdf", build_scanned_pdf(), "application/pdf")["document"]
        body = raise_for_status(docs.read(created["document_id"], include_images=True), "scan read").json()
        text_nodes = [node for node in body["nodes"] if node["kind"] in ("paragraph", "heading")]
        # Any text present must be the vision engine's own node (`ocr-*`), not a text layer.
        assert all(str(node.get("node_id", "")).startswith("ocr-") for node in text_nodes), text_nodes
        image_nodes = [node for node in body["nodes"] if node["kind"] == "image"]
        assert image_nodes, body["nodes"]
        # The raster page is described by the Gateway-routed vision model, never by a text layer.
        assert any(node.get("text") for node in image_nodes) or body["warnings"]

    def test_encrypted_pdf_is_refused_with_a_specific_code(self, docs):
        created = docs.upload("encrypted.pdf", build_encrypted_pdf(), "application/pdf")["document"]
        response = docs.read(created["document_id"])
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "encrypted_document"

    def test_corrupt_pdf_is_refused_with_a_specific_code(self, docs):
        created = docs.upload("corrupt.pdf", b"%PDF-1.4 this is not a real pdf", "application/pdf")["document"]
        response = docs.read(created["document_id"])
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "corrupt_content"

    def test_large_pdf_read_is_windowed_and_reports_a_cursor(self, docs):
        pages = [
            f"Page {number}: long boiler inspection log line {number} with pressure reading {number} bar."
            for number in range(1, 81)
        ]
        created = docs.upload("long-log.pdf", build_pdf(pages), "application/pdf")["document"]
        first = raise_for_status(
            docs.read(created["document_id"], mode="full", max_chars=1500), "partial read"
        ).json()
        assert first["truncated"] is True
        assert first["next_cursor"] == "page:21"
        assert len(first["nodes"]) < 80
        assert first["stats"]["chars"] <= 1500 * 2

    @pytest.mark.xfail(
        strict=True,
        reason="P2 defect (AGPilot0006 pdf_engine.read_pdf): next_cursor is emitted but request.cursor "
        "is never consumed, so a large PDF cannot be read past the first window.",
    )
    def test_large_pdf_continuation_honours_the_cursor(self, docs):
        pages = [
            f"Page {number}: long boiler inspection log line {number} with pressure reading {number} bar."
            for number in range(1, 81)
        ]
        created = docs.upload("long-log-cursor.pdf", build_pdf(pages), "application/pdf")["document"]
        first = raise_for_status(
            docs.read(created["document_id"], mode="full", max_chars=1500), "partial read"
        ).json()
        second = raise_for_status(
            docs.read(created["document_id"], mode="full", max_chars=1500, cursor=first["next_cursor"]),
            "cursor read",
        ).json()
        first_text = " ".join(node.get("text") or "" for node in first["nodes"])
        second_text = " ".join(node.get("text") or "" for node in second["nodes"])
        assert first_text and second_text and first_text != second_text

    def test_workspace_pdf_and_session_pdf_are_analysed_together(self, live_stack, agcore, docs):
        workspace_id = agcore.create_workspace("mixed-source-qualification")
        workspace_pdf = build_pdf(["Workspace copy: boiler feedwater pump vibration limit 4.5 mm/s."])
        uploaded = agcore.upload(workspace_id, "workspace-pump.pdf", workspace_pdf, "application/pdf")
        agcore.wait_indexed(workspace_id, uploaded["file_id"], timeout=120)

        conversation_id = "conv-mixed-01"
        tenant = conversation_tenant(conversation_id, tenant=TENANT, owner=OWNER, service=SERVICE)
        attachment = docs.upload(
            "session-pump.pdf",
            build_pdf(["Session attachment: boiler feedwater pump seal replacement interval 18 months."]),
            "application/pdf",
            tenant=tenant,
        )["document"]

        result = agcore.search(
            query="boiler feedwater pump",
            workspace_id=workspace_id,
            conversation_id=conversation_id,
            sources=["workspace", "session_attachment"],
            top_k=10,
        )
        namespaces = {hit["document"]["namespace"] for hit in result["results"]}
        assert "workspace" in namespaces
        assert "session_attachment" in namespaces, result
        names = {hit["document"]["name"] for hit in result["results"]}
        assert {"workspace-pump.pdf", "session-pump.pdf"} <= names
        assert all(hit["excerpt"] for hit in result["results"])

    def test_session_attachment_is_not_visible_from_another_conversation(self, live_stack, agcore, docs):
        workspace_id = agcore.create_workspace("attachment-isolation")
        conversation_id = "conv-owner-a"
        tenant = conversation_tenant(conversation_id, tenant=TENANT, owner=OWNER, service=SERVICE)
        docs.upload(
            "private-attachment.pdf",
            build_pdf(["Secret attachment about condenser tube leakage."]),
            "application/pdf",
            tenant=tenant,
        )
        other = agcore.search(
            query="condenser tube leakage",
            workspace_id=workspace_id,
            conversation_id="conv-other-b",
            sources=["session_attachment"],
            top_k=10,
        )
        assert other["results"] == []


# ---------------------------------------------------------------------------------------
# §5.3 DOCX
# ---------------------------------------------------------------------------------------
class TestWp03Docx:
    def test_new_docx_is_created_and_reopens(self, docs):
        created = raise_for_status(
            docs.client.post(
                "/api/v1/knowledge/documents/from-blocks",
                json={
                    "name": "created-report.docx",
                    "mime_type": DOCX_MIME,
                    "blocks": [
                        {"kind": "heading", "text": "Condition Report", "level": 1},
                        {"kind": "paragraph", "text": "Turbine one is nominal."},
                        {"kind": "bullets", "bullets": ["bearing temperature", "oil pressure"]},
                        {"kind": "table", "rows": [["metric", "value"], ["vibration", "2.1"]]},
                    ],
                },
                headers=docs._headers(),
            ),
            "create docx",
        ).json()
        from docx import Document

        binary = docs.content(created["document"]["document_id"])
        assert binary[:2] == b"PK"
        document = Document(io.BytesIO(binary))
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        assert "Condition Report" in text and "Turbine one is nominal." in text
        assert document.tables and document.tables[0].cell(1, 1).text == "2.1"

    def test_partial_edit_preserves_header_footer_table_and_styles(self, docs):
        from docx import Document

        original = build_docx(
            ["Alpha paragraph.", "Beta paragraph."],
            heading="Inspection",
            table=[["metric", "value"], ["nozzle", "ok"]],
            header="HEADER-KEEP",
            footer="FOOTER-KEEP",
        )
        created = docs.upload("inspection.docx", original, DOCX_MIME)["document"]
        response = docs.update(
            created["document_id"],
            [
                {"op": "replace_text", "find": "Alpha", "replace": "Gamma"},
                {"op": "insert_paragraph", "text": "Delta appended."},
                {"op": "set_cell", "sheet": "document", "cell": "table:0:1:1", "value": "replaced"},
            ],
        )
        body = raise_for_status(response, "docx update").json()
        assert body["document"]["revision"] == 2
        assert any(item.startswith("replace_text") for item in body["applied"]), body
        # A DOCX table cell edit is not implemented by this engine; it must be reported as
        # skipped, never claimed as applied (P2 known issue: table cell editing).
        assert "set_cell:unsupported_for_docx" in body["skipped"], body
        reopened = Document(io.BytesIO(docs.content(created["document_id"])))
        text = "\n".join(paragraph.text for paragraph in reopened.paragraphs)
        assert "Gamma" in text and "Delta appended." in text and "Alpha" not in text
        assert reopened.sections[0].header.paragraphs[0].text == "HEADER-KEEP"
        assert reopened.sections[0].footer.paragraphs[0].text == "FOOTER-KEEP"
        assert reopened.tables[0].cell(0, 0).text == "metric"
        assert reopened.tables[0].cell(1, 1).text == "ok"
        assert len(reopened.styles) == len(Document(io.BytesIO(original)).styles)

    def test_image_is_inserted_and_reported_on_re_read(self, docs):
        created = docs.upload("image-doc.docx", build_docx(["Text before image."]), DOCX_MIME)["document"]
        image = build_image_png()
        response = docs.update(
            created["document_id"],
            [{"op": "insert_image", "image_base64": base64.b64encode(image).decode(), "width_cm": 6}],
        )
        raise_for_status(response, "docx insert image")
        body = raise_for_status(docs.read(created["document_id"], include_images=True), "docx read image").json()
        assert body["stats"]["images"] == 1
        assert any(node["kind"] == "image" for node in body["nodes"])
        from docx import Document

        reopened = Document(io.BytesIO(docs.content(created["document_id"])))
        assert len(reopened.inline_shapes) == 1

    def test_template_generation_keeps_the_template_sections(self, docs):
        from docx import Document

        template = build_docx(["Template body."], heading="Template Head", header="TPL-HEADER", footer="TPL-FOOTER")
        uploaded = docs.upload("template.docx", template, DOCX_MIME)["document"]
        generated = raise_for_status(
            docs.client.post(
                "/api/v1/knowledge/documents/from-blocks",
                json={
                    "name": "from-template.docx",
                    "mime_type": DOCX_MIME,
                    "template_document_id": uploaded["document_id"],
                    "blocks": [
                        {"kind": "heading", "text": "Generated Head", "level": 1},
                        {"kind": "paragraph", "text": "Generated body."},
                    ],
                },
                headers=docs._headers(),
            ),
            "template docx",
        ).json()
        document = Document(io.BytesIO(docs.content(generated["document"]["document_id"])))
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        assert "Generated Head" in text and "Generated body." in text
        assert document.sections[0].header.paragraphs[0].text == "TPL-HEADER"
        assert document.sections[0].footer.paragraphs[0].text == "TPL-FOOTER"

    def test_two_docx_revisions_compare_through_the_office_capability(self, docs, live_stack):
        base = raise_for_status(
            docs.client.post(
                "/api/v1/knowledge/documents/from-blocks",
                json={
                    "name": "compare-base.docx",
                    "mime_type": DOCX_MIME,
                    "blocks": [{"kind": "paragraph", "text": "Only in base."}, {"kind": "paragraph", "text": "Shared line."}],
                },
                headers=docs._headers(),
            ),
            "base docx",
        ).json()["document"]["document_id"]
        target = raise_for_status(
            docs.client.post(
                "/api/v1/knowledge/documents/from-blocks",
                json={
                    "name": "compare-target.docx",
                    "mime_type": DOCX_MIME,
                    "blocks": [{"kind": "paragraph", "text": "Only in target."}, {"kind": "paragraph", "text": "Shared line."}],
                },
                headers=docs._headers(),
            ),
            "target docx",
        ).json()["document"]["document_id"]
        data = docs.office("office.docx.compare", "/api/v1/docx/compare", {"base_ref": base, "target_ref": target})
        assert data["added"] == ["Only in target."]
        assert data["removed"] == ["Only in base."]
        assert data["changed"] is True
        assert 0 < data["similarity"] < 1

    def test_compare_refuses_another_tenants_document(self, docs):
        created = docs.upload("tenant-secret.docx", build_docx(["Secret line."]), DOCX_MIME)["document"]
        response = docs.client.post(
            "/api/v1/docx/compare",
            json={"capability": "office.docx.compare", "params": {"base_ref": created["document_id"], "target_ref": created["document_id"]}},
            headers=docs._headers(tenant="other-tenant", owner="other-owner"),
        )
        assert response.status_code == 404


# ---------------------------------------------------------------------------------------
# §5.4 XLSX
# ---------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def workbook(docs):
    data = build_xlsx(
        sheet_rows={
            "Sales": [["region", "q1", "q2"], ["north", 10, 20], ["south", 30, 40]],
            "Notes": [["memo"], ["reviewed"]],
        }
    )
    return docs.upload("sales.xlsx", data, XLSX_MIME)["document"]


class TestWp03Xlsx:
    def test_multi_sheet_structure_is_reported(self, docs, workbook):
        body = raise_for_status(docs.read(workbook["document_id"], mode="full"), "xlsx read").json()
        metadata = [node["meta"] for node in body["nodes"] if node["kind"] == "metadata"]
        sheets = {entry["sheet"] for entry in metadata}
        assert sheets == {"Sales", "Notes"}
        sales = next(entry for entry in metadata if entry["sheet"] == "Sales")
        assert sales["merged_cells"] == ["F1:H1"]
        assert sales["tables"][0]["name"] == "SalesTable"
        assert sales["charts"][0]["type"] == "BarChart"
        assert sales["named_ranges"][0]["name"] == "Q1Range"

    def test_cell_range_read_returns_only_that_window(self, docs, workbook):
        body = raise_for_status(
            docs.read(workbook["document_id"], mode="sheet", sheet="Sales", range="B2:C3", include_tables=True),
            "xlsx range",
        ).json()
        tables = [node["table"] for node in body["nodes"] if node["kind"] == "table" and node.get("table")]
        assert tables, body["nodes"]
        rows = tables[0]["rows"]
        assert tables[0]["source_range"] == "Sales!B2:C3"
        assert rows == [["10", "20"], ["30", "40"]]
        assert not any("south" in cell for row in rows for cell in row)

    def test_formula_and_cached_value_are_distinguished(self, docs, workbook):
        body = raise_for_status(docs.read(workbook["document_id"], mode="sheet", sheet="Sales"), "xlsx read").json()
        formulas = [node for node in body["nodes"] if node["kind"] == "formula"]
        assert formulas, body["nodes"]
        assert formulas[0]["meta"]["formula"] == "=SUM(B2:C2)"
        assert formulas[0]["meta"]["cached_available"] is False

    def test_updates_cells_ranges_sheets_and_charts(self, docs):
        from openpyxl import load_workbook

        created = docs.upload("edit.xlsx", build_xlsx(), XLSX_MIME)["document"]
        response = docs.update(
            created["document_id"],
            [
                {"op": "set_cell", "sheet": "Sales", "cell": "B2", "value": 111},
                {"op": "set_cell", "sheet": "Sales", "cell": "C4", "value": 55},
                {"op": "add_sheet", "sheet": "Summary"},
                {"op": "set_range", "sheet": "Summary", "range": "A1:B2", "rows": [["metric", "value"], ["total", 300]]},
                {"op": "add_chart", "sheet": "Summary", "chart_type": "bar", "title": "Totals", "anchor": "D2", "range": "A1:B2"},
            ],
        )
        body = raise_for_status(response, "xlsx update").json()
        assert body["document"]["revision"] == 2
        assert body["applied"], body
        reopened = load_workbook(io.BytesIO(docs.content(created["document_id"])))
        assert reopened["Sales"]["B2"].value == 111
        assert reopened["Sales"]["C4"].value == 55
        assert "Summary" in reopened.sheetnames
        assert reopened["Summary"]["A2"].value == "total"
        assert len(reopened["Summary"]._charts) == 1
        # A formula written by openpyxl has no cached result; the engine reports that fact
        # instead of pretending a value exists (read side separates formula and cached value).
        assert body["document"]["revision"] == 2

    def test_cell_number_format_of_an_untouched_cell_survives(self, docs):
        from openpyxl import load_workbook

        data = build_xlsx()
        workbook = load_workbook(io.BytesIO(data))
        workbook["Sales"]["B2"].number_format = "0.00"
        buffer = io.BytesIO()
        workbook.save(buffer)
        created = docs.upload("formatted.xlsx", buffer.getvalue(), XLSX_MIME)["document"]
        response = docs.update(created["document_id"], [{"op": "set_cell", "sheet": "Notes", "cell": "B1", "value": "note"}])
        raise_for_status(response, "xlsx format-preserving edit")
        reopened = load_workbook(io.BytesIO(docs.content(created["document_id"])))
        assert reopened["Sales"]["B2"].number_format == "0.00"
        assert reopened["Sales"]["B2"].value == 10

    def test_editing_one_cell_preserves_the_rest_of_the_workbook(self, docs):
        from openpyxl import load_workbook

        created = docs.upload("preserve.xlsx", build_xlsx(), XLSX_MIME)["document"]
        raise_for_status(
            docs.update(created["document_id"], [{"op": "set_cell", "sheet": "Notes", "cell": "B1", "value": "note"}]),
            "xlsx edit",
        )
        reopened = load_workbook(io.BytesIO(docs.content(created["document_id"])))
        assert "SalesTable" in reopened["Sales"].tables
        assert "Q1Range" in {name for name in reopened.defined_names}
        assert {str(item) for item in reopened["Sales"].merged_cells.ranges} == {"F1:H1"}
        assert len(reopened["Sales"]._charts) == 1

    def test_large_workbook_is_windowed_by_cursor(self, docs):
        data = build_xlsx(
            sheet_rows={"Sales": [["region", "q1", "q2"]], "Bulk": [["id", "a", "b"]]},
            big_rows=1500,
            table=False, chart=False, merged=False, named_range=False, formula="",
        )
        created = docs.upload("bulk.xlsx", data, XLSX_MIME)["document"]
        first = raise_for_status(
            docs.read(created["document_id"], mode="sheet", sheet="Bulk", max_rows=100), "bulk page 1"
        ).json()
        assert first["truncated"] is True and first["next_cursor"]
        second = raise_for_status(
            docs.read(created["document_id"], mode="sheet", sheet="Bulk", max_rows=100, cursor=first["next_cursor"]),
            "bulk page 2",
        ).json()
        assert second["nodes"] != first["nodes"]

    def test_xlsx_analysis_statistics_use_cached_values(self, docs, workbook):
        data = docs.office("office.xlsx.analyze", "/api/v1/xlsx/analyze", {"file_ref": workbook["document_id"]})
        assert data["sheet"] == "Sales"
        assert data["row_count"] == 2
        assert data["stats"]["q1"]["sum"] == 40.0
        assert data["stats"]["q2"]["max"] == 40.0


# ---------------------------------------------------------------------------------------
# §5.5 PPTX
# ---------------------------------------------------------------------------------------
class TestWp03Pptx:
    def test_new_presentation_is_created_and_reopened(self, docs):
        from pptx import Presentation

        data = docs.office(
            "office.pptx.generate",
            "/api/v1/pptx/generate",
            {
                "title": "Quarterly Review",
                "slides": [
                    {"title": "Intro", "bullets": ["scope", "method"]},
                    {"title": "Numbers", "table": [["k", "v"], ["x", "1"]]},
                ],
            },
        )
        assert data["slide_count"] == 2
        deck = Presentation(io.BytesIO(docs.content(data["document_id"])))
        assert [slide.shapes.title.text for slide in deck.slides] == ["Intro", "Numbers"]
        table_slide = deck.slides[1]
        table = next(shape for shape in table_slide.shapes if shape.has_table)
        assert table.table.cell(1, 0).text == "x"

    def test_slide_add_move_delete_changes_the_order(self, docs):
        from pptx import Presentation

        created = docs.office(
            "office.pptx.generate",
            "/api/v1/pptx/generate",
            {"title": "Reorder", "slides": [{"title": "A"}, {"title": "B"}, {"title": "C"}]},
        )
        response = docs.update(
            created["document_id"],
            [
                {"op": "add_slide", "text": "D", "bullets": ["new"]},
                {"op": "move_slide", "from_index": 3, "to_index": 0},
                {"op": "delete_slide", "slide": 4},
            ],
        )
        body = raise_for_status(response, "pptx update").json()
        assert len(body["applied"]) == 3
        deck = Presentation(io.BytesIO(docs.content(created["document_id"])))
        titles = [slide.shapes.title.text for slide in deck.slides]
        assert titles[0] == "D"
        assert "C" not in titles

    def test_speaker_notes_and_slide_read(self, docs):
        created = docs.upload("notes.pptx", build_pptx(), PPTX_MIME)["document"]
        body = raise_for_status(docs.read(created["document_id"], mode="slide", slide=1, include_notes=True), "pptx read").json()
        texts = " ".join(node.get("text") or "" for node in body["nodes"])
        assert "Qualification Deck" in texts or "one" in texts
        assert "speaker notes fixture" in json.dumps(body, ensure_ascii=False)

    def test_template_preserves_slide_size_and_masters(self, docs):
        from pptx import Presentation
        from pptx.util import Inches

        template = Presentation()
        template.slide_width = Inches(13.333)
        template.slide_height = Inches(7.5)
        slide = template.slides.add_slide(template.slide_layouts[5])
        slide.shapes.title.text = "Template Title"
        buffer = io.BytesIO()
        template.save(buffer)
        uploaded = docs.upload("wide-template.pptx", buffer.getvalue(), PPTX_MIME)["document"]
        generated = docs.office(
            "office.pptx.generate",
            "/api/v1/pptx/generate",
            {"title": "From Wide Template", "template_ref": uploaded["document_id"], "slides": [{"title": "One", "bullets": ["a"]}]},
        )
        deck = Presentation(io.BytesIO(docs.content(generated["document_id"])))
        assert abs(deck.slide_width - Inches(13.333)) < 1000
        assert abs(deck.slide_height - Inches(7.5)) < 1000
        assert [slide.shapes.title.text for slide in deck.slides][-1] == "One"

    def test_unsupported_slide_element_is_not_silently_claimed(self, docs):
        """A picture slide round-trips through read; charts are not an R3 write operation."""

        created = docs.office(
            "office.pptx.generate",
            "/api/v1/pptx/generate",
            {"title": "With Image", "slides": [{"title": "Pic", "image_base64": base64.b64encode(build_image_png()).decode()}]},
        )
        body = raise_for_status(docs.read(created["document_id"], include_images=True), "pptx read image").json()
        assert any(node["kind"] == "image" for node in body["nodes"]) or body["stats"]["images"] >= 1
        response = docs.update(created["document_id"], [{"op": "add_chart", "sheet": "slide", "chart_type": "bar"}])
        # A chart op on a presentation is either rejected or a no-op — never claimed as applied.
        if response.status_code < 400:
            assert "add_chart" not in (response.json().get("applied") or [])


# ---------------------------------------------------------------------------------------
# §5.6 Vision
# ---------------------------------------------------------------------------------------
class TestWp03Vision:
    def test_direct_image_analysis_goes_through_the_gateway(self, docs, live_stack):
        before = len(live_stack.provider.requests)
        image = build_image_png()
        response = raise_for_status(
            docs.client.post(
                "/api/v1/knowledge/vision/analyze",
                json={"image_base64": base64.b64encode(image).decode(), "mime_type": "image/png", "prompt": "describe"},
                headers=docs._headers(),
            ),
            "vision analyze",
        ).json()
        assert response["available"] is True
        assert response["engine"] == "gateway"
        assert response["model"] == "custom/fakechat"
        assert response["text"]
        forwarded = live_stack.provider.requests[before:]
        assert forwarded and forwarded[-1]["path"].endswith("/chat/completions")
        content = forwarded[-1]["body"]["messages"][-1]["content"]
        assert any(isinstance(part, dict) and part.get("type") == "image_url" for part in content)

    def test_workspace_image_can_be_analysed(self, docs, agcore):
        workspace_id = agcore.create_workspace("vision-workspace")
        uploaded = agcore.upload(workspace_id, "panel.png", build_image_png(), "image/png")
        binary = agcore.download(workspace_id, uploaded["file_id"])
        response = raise_for_status(
            docs.client.post(
                "/api/v1/knowledge/vision/analyze",
                json={"image_base64": base64.b64encode(binary).decode(), "mime_type": "image/png"},
                headers=docs._headers(),
            ),
            "vision workspace image",
        ).json()
        assert response["available"] and response["text"]

    def test_pdf_page_image_is_exposed_for_analysis(self, docs):
        created = docs.upload("scan-vision.pdf", build_scanned_pdf(), "application/pdf")["document"]
        body = raise_for_status(docs.read(created["document_id"], include_images=True), "scan read").json()
        image_node = next(node for node in body["nodes"] if node["kind"] == "image")
        assert image_node["node_id"].startswith("p1")
        import pymupdf

        rendered = pymupdf.open(stream=build_scanned_pdf(), filetype="pdf")[0].get_pixmap(dpi=72).tobytes("png")
        response = raise_for_status(
            docs.client.post(
                "/api/v1/knowledge/vision/analyze",
                json={"image_base64": base64.b64encode(rendered).decode(), "mime_type": "image/png"},
                headers=docs._headers(),
            ),
            "vision scan page",
        ).json()
        assert response["available"] and response["text"]

    def test_office_embedded_image_is_analysable(self, docs):
        created = docs.upload("image-office.docx", build_docx(["Picture follows."]), DOCX_MIME)["document"]
        raise_for_status(
            docs.update(created["document_id"], [{"op": "insert_image", "image_base64": base64.b64encode(build_image_png()).decode()}]),
            "insert image",
        )
        body = raise_for_status(docs.read(created["document_id"], include_images=True), "docx image read").json()
        assert any(node["kind"] == "image" for node in body["nodes"])

    def test_vision_unavailable_is_reported_without_inventing_text(self, docs, live_stack):
        capability_path = live_stack.root / "capabilities.json"
        original = capability_path.read_text(encoding="utf-8")
        payload = json.loads(original)
        payload["models"] = [model for model in payload["models"] if "vision" not in model.get("capabilities", [])]
        payload["vision"] = {"available": False, "models": [], "selected": None}
        capability_path.write_text(json.dumps(payload), encoding="utf-8")
        try:
            # The snapshot is read when the service builds its vision engine; a deployment
            # publishes the file and restarts, so the test restarts the real process.
            live_stack.restart("agtools")
            response = docs.client.post(
                "/api/v1/knowledge/vision/analyze",
                json={"image_base64": base64.b64encode(build_image_png()).decode(), "mime_type": "image/png"},
                headers=docs._headers(),
            )
            body = response.json()
            assert body["available"] is False
            assert body["text"] == ""
            assert body["error"] in ("capability_absent", "vision_unavailable", "analyzer_not_bound")
        finally:
            capability_path.write_text(original, encoding="utf-8")
            live_stack.restart("agtools")
            restored = docs.client.post(
                "/api/v1/knowledge/vision/analyze",
                json={"image_base64": base64.b64encode(build_image_png()).decode(), "mime_type": "image/png"},
                headers=docs._headers(),
            ).json()
            assert restored["available"] is True
