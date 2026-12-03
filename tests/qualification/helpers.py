"""Builders and small HTTP helpers for the WP-02~04 qualification suites.

Everything here talks to the live stack over HTTP.  No product module is imported to make an
assertion about product behaviour: the file builders below only *produce input documents*
(docx/xlsx/pptx/pdf), which is the test fixture side of the boundary.
"""

from __future__ import annotations

import hashlib
import io
import json
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import httpx


# ---------------------------------------------------------------------------------------
# document builders (input fixtures only)
# ---------------------------------------------------------------------------------------
def build_docx(paragraphs: Iterable[str], *, heading: str = "", table: Optional[List[List[str]]] = None,
               header: str = "", footer: str = "") -> bytes:
    from docx import Document

    document = Document()
    if heading:
        document.add_heading(heading, 1)
    for text in paragraphs:
        document.add_paragraph(text)
    if table:
        created = document.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, value in enumerate(row):
                created.cell(r, c).text = str(value)
    if header:
        document.sections[0].header.paragraphs[0].text = header
    if footer:
        document.sections[0].footer.paragraphs[0].text = footer
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def build_xlsx(*, sheet_rows: Optional[Dict[str, List[List[Any]]]] = None, formula: str = "=SUM(B2:C2)",
               merged: bool = True, table: bool = True, chart: bool = True, named_range: bool = True,
               big_rows: int = 0) -> bytes:
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.workbook.defined_name import DefinedName
    from openpyxl.worksheet.table import Table

    workbook = Workbook()
    data = sheet_rows or {
        "Sales": [["region", "q1", "q2"], ["north", 10, 20], ["south", 30, 40]],
    }
    first = True
    for name, rows in data.items():
        sheet = workbook.active if first else workbook.create_sheet(name)
        sheet.title = name
        first = False
        for row in rows:
            sheet.append(list(row))
        if name == "Sales" and formula:
            sheet["D2"] = formula
        if name == "Sales" and merged:
            sheet["F1"] = "merged"
            sheet.merge_cells("F1:H1")
        if name == "Sales" and table:
            sheet.add_table(Table(displayName="SalesTable", ref="A1:C3"))
        if name == "Sales" and chart:
            chart_obj = BarChart()
            chart_obj.add_data(Reference(sheet, min_col=2, min_row=1, max_row=3), titles_from_data=True)
            sheet.add_chart(chart_obj, "J2")
        if name == "Sales" and named_range:
            workbook.defined_names.add(DefinedName("Q1Range", attr_text="Sales!$B$2:$B$3"))
        if name == "Bulk" and big_rows:
            for index in range(big_rows):
                sheet.append([f"row-{index}", index, index * 2])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def build_pptx(*, title: str = "Qualification Deck", slides: Optional[List[Dict[str, Any]]] = None) -> bytes:
    from pptx import Presentation
    from pptx.util import Inches

    presentation = Presentation()
    first = slides[0] if slides else {"title": title, "bullets": ["one", "two"]}
    layout = presentation.slide_layouts[0]
    slide = presentation.slides.add_slide(layout)
    slide.shapes.title.text = str(first.get("title") or title)
    if slide.placeholders[1].has_text_frame:
        slide.placeholders[1].text = "\n".join(first.get("bullets") or [])
    for spec in (slides or [])[1:]:
        body = presentation.slides.add_slide(presentation.slide_layouts[1])
        body.shapes.title.text = str(spec.get("title") or "")
        body.placeholders[1].text = "\n".join(spec.get("bullets") or [])
        if spec.get("table"):
            rows = spec["table"]
            shape = body.shapes.add_table(len(rows), len(rows[0]), Inches(1), Inches(3), Inches(6), Inches(1))
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    shape.table.cell(r, c).text = str(value)
    presentation.slides[0].notes_slide.notes_text_frame.text = "speaker notes fixture"
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def build_pdf(pages: List[str], *, title: str = "") -> bytes:
    import pymupdf

    document = pymupdf.open()
    for text in pages:
        page = document.new_page()
        if text:
            page.insert_text((72, 72), text)
    if title:
        document.set_metadata({"title": title})
    data = document.tobytes()
    document.close()
    return data


def build_scanned_pdf(rect=(72, 72, 300, 300)) -> bytes:
    """A page that contains only a raster image: no extractable text."""

    import pymupdf

    document = pymupdf.open()
    page = document.new_page()
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 96, 96), False)
    pixmap.set_rect(pixmap.irect, (200, 30, 30))
    page.insert_image(pymupdf.Rect(*rect), pixmap=pixmap)
    data = document.tobytes()
    document.close()
    return data


def build_encrypted_pdf() -> bytes:
    import pymupdf

    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "confidential quarterly numbers")
    data = document.tobytes(
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        owner_pw="owner-secret",
        user_pw="user-secret",
        permissions=pymupdf.PDF_PERM_PRINT,
    )
    document.close()
    return data


def build_image_png(text_color=(20, 60, 200)) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (240, 160), (250, 250, 250))
    for x in range(30, 200, 10):
        for y in range(40, 120, 10):
            image.putpixel((x, y), text_color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------------------
def raise_for_status(response: httpx.Response, what: str) -> httpx.Response:
    if response.status_code >= 400:
        raise AssertionError(f"{what}: HTTP {response.status_code} {response.text[:800]}")
    return response


class Agcore:
    """Thin typed access layer over AGCore's REST surface (real HTTP, verified identity)."""

    def __init__(self, stack):
        self.stack = stack
        self.client = httpx.Client(base_url=stack.url("agcore"), timeout=120.0)

    def close(self) -> None:
        self.client.close()

    # -- generic ---------------------------------------------------------------
    def get(self, path: str, **kwargs) -> httpx.Response:
        headers = dict(self.stack.user_headers())
        headers.update(kwargs.pop("headers", {}) or {})
        return self.client.get(path, headers=headers, **kwargs)

    def post(self, path: str, json_body: Any = None, **kwargs) -> httpx.Response:
        return self.client.post(path, json=json_body, headers=self.stack.user_headers(), **kwargs)

    def delete(self, path: str, **kwargs) -> httpx.Response:
        return self.client.delete(path, headers=self.stack.user_headers(), **kwargs)

    def put(self, path: str, json_body: Any = None, **kwargs) -> httpx.Response:
        return self.client.put(path, json=json_body, headers=self.stack.user_headers(), **kwargs)

    # -- workspace -------------------------------------------------------------
    def create_workspace(self, name: str) -> str:
        response = raise_for_status(self.post("/api/v1/workspaces", {"name": name}), "create workspace")
        return response.json()["workspace_id"]

    def upload(self, workspace_id: str, name: str, data: bytes, mime: str, *, overwrite: bool = False) -> Dict[str, Any]:
        response = raise_for_status(
            self.post(
                f"/api/v1/workspaces/{workspace_id}/files",
                files={"file": (name, data, mime)},
                data={"overwrite": "true" if overwrite else "false"},
            ),
            f"upload {name}",
        )
        return response.json()

    def file_metadata(self, workspace_id: str, file_id: str) -> Dict[str, Any]:
        return raise_for_status(
            self.get(f"/api/v1/workspaces/{workspace_id}/files/{file_id}"), "file metadata"
        ).json()

    def download(self, workspace_id: str, file_id: str, revision: Optional[int] = None) -> bytes:
        params = {"revision": revision} if revision is not None else None
        return raise_for_status(
            self.get(f"/api/v1/workspaces/{workspace_id}/files/{file_id}/content", params=params), "download"
        ).content

    def wait_indexed(self, workspace_id: str, file_id: str, timeout: float = 60.0) -> Dict[str, Any]:
        deadline = time.time() + timeout
        state: Dict[str, Any] = {}
        while time.time() < deadline:
            state = self.file_metadata(workspace_id, file_id)
            if state.get("index_status") in ("READY", "PARTIAL", "FAILED", "SKIPPED", "UNSUPPORTED", "CANCELLED"):
                return state
            time.sleep(0.25)
        raise AssertionError(f"indexing did not settle: {state}")

    def write_file(self, workspace_id: str, path: str, content: str, *, mime: str = "text/markdown") -> Any:
        return self.put(
            f"/api/v1/workspaces/{workspace_id}/file",
            {"path": path, "content": content, "mime_type": mime, "overwrite": True},
        )

    # -- knowledge -------------------------------------------------------------
    def search(self, *, query: str, workspace_id: Optional[str] = None, mode: str = "hybrid",
               conversation_id: Optional[str] = None, sources: Optional[List[str]] = None,
               top_k: int = 8, file_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"query": query, "mode": mode, "top_k": top_k}
        if workspace_id:
            body["workspace_id"] = workspace_id
        if conversation_id:
            body["conversation_id"] = conversation_id
        if sources:
            body["sources"] = sources
        if file_ids:
            body["file_ids"] = file_ids
        return raise_for_status(self.post("/api/v1/knowledge/search", body), "knowledge search").json()

    def workflow(self, body: Dict[str, Any]) -> httpx.Response:
        return self.post("/api/v1/agent/workflows/runs", body)


class Agtools:
    def __init__(self, stack):
        self.stack = stack
        self.client = httpx.Client(base_url=stack.url("agtools"), timeout=120.0)

    def close(self) -> None:
        self.client.close()

    def create_block_document(self, *, name: str, mime: str, blocks: List[Dict[str, Any]],
                              template_document_id: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name, "mime_type": mime, "blocks": blocks}
        if template_document_id:
            body["template_document_id"] = template_document_id
        response = raise_for_status(
            self.client.post("/api/v1/knowledge/documents/from-blocks", json=body, headers=self.stack.agtools_headers()),
            f"create {name}",
        )
        return response.json()


def conversation_tenant(conversation_id: str, *, tenant: str, owner: str, service: str) -> str:
    """The AGTools tenant AGCore uses for one conversation's session attachments."""

    key = json.dumps([tenant, owner, service, conversation_id], ensure_ascii=True)
    return "session-attachment-" + hashlib.sha256(key.encode()).hexdigest()
