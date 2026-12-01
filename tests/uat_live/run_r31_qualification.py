"""WO-R3.1 WO-10: upstream qualification on the Pi with real AGCore, AGTools, Gateway and model.

Runs as the QA account against the QA Gateway route (same VL model as Beta). Every check is made on
what the system actually did -- API state, stored bytes re-opened independently, tool traces --
never on the model's wording alone.

    python tests/uat_live/run_r31_qualification.py --agtools <AGTools checkout> --state <dir> \
        --gateway-socket <sock> --gateway-route <route> --gateway-token-file <file> --out <json>
"""

from __future__ import annotations

import base64
import io
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_pi_uat as base  # noqa: E402  (Stack, run_turn, spec_pdf, argument parser)


def get_bytes(stack, path):
    req = urllib.request.Request(f"http://127.0.0.1:{stack.ports['agcore']}{path}", headers=stack.headers())
    with urllib.request.urlopen(req, timeout=120) as response:
        return response.read()


def put_file(stack, ws, path, data, overwrite=False):
    return stack.call("PUT", f"/api/v1/workspaces/{ws}/file",
                      {"path": path, "content_base64": base64.b64encode(data).decode(), "overwrite": overwrite})


def wait_index(stack, ws, timeout=240):
    deadline = time.time() + timeout
    status = {}
    while time.time() < deadline:
        _, status = stack.call("GET", f"/api/v1/workspaces/{ws}/index/status")
        if not status.get("pending") and not status.get("indexing"):
            return status
        time.sleep(2)
    return status


def files(stack, ws):
    _, payload = stack.call("GET", f"/api/v1/workspaces/{ws}/files?recursive=true")
    items = payload.get("items") or payload.get("files") or payload
    return {f["path"].lstrip("/"): f for f in items if isinstance(f, dict) and f.get("kind") == "file"}


def search(stack, ws, q, mode):
    _, payload = stack.call("GET", f"/api/v1/workspaces/{ws}/search?q={urllib.request.quote(q)}&mode={mode}&top_k=5")
    return payload


def xlsx_fixture() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "분기매출"
    ws.append(["분기", "매출", "목표", "달성률"])
    for r, row in enumerate((["Q1", 120, 100], ["Q2", 220, 200], ["Q3", 320, 300], ["Q4", 180, 250]), start=2):
        ws.append([*row, f"=B{r}/C{r}"])
    ws["F1"] = "비고"
    ws["F5"] = "Q4 목표 미달"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def png_fixture() -> bytes:
    import pymupdf as fitz

    doc = fitz.open()
    page = doc.new_page(width=400, height=300)
    for j, h in enumerate((60, 110, 160, 90)):
        page.draw_rect(fitz.Rect(60 + j * 80, 260 - h, 110 + j * 80, 260), color=(0, 0, 0), fill=(0.9, 0.3, 0.2))
        page.insert_text((70 + j * 80, 280), f"Q{j + 1}", fontsize=12)
    return page.get_pixmap(dpi=96).tobytes("png")


def tool_results(turn, name):
    return [t for t in turn.get("traces", []) if t["tool"] == name]


def main():
    parser = base.argparse.ArgumentParser()
    for flag in ("--agtools", "--state", "--gateway-socket", "--gateway-route", "--gateway-token-file", "--out"):
        parser.add_argument(flag, required=True)
    parser.add_argument("--vision-model", default="qa-route-model")
    args = parser.parse_args()
    args.agtools = Path(args.agtools)
    assert not args.state.startswith("/var/lib/hd2lab"), "state must not be a production path"

    stack = base.Stack(args).start()
    evidence = {"started_at": time.time(), "route": args.gateway_route, "scenarios": {}, "turns": []}
    original_run_turn = base.run_turn

    def logged_run_turn(*a, **k):  # every turn lands in the evidence even if a later check crashes
        turn = original_run_turn(*a, **k)
        evidence["turns"].append({"conversation": a[1], "message": a[2], **turn})
        print("  turn", a[1], turn.get("status"), [(t["tool"], t["status"], t.get("error")) for t in turn.get("traces", [])], flush=True)
        return turn

    base.run_turn = logged_run_turn

    def record(name, checks, detail):
        evidence["scenarios"][name] = {"pass": all(checks.values()), "checks": checks, "detail": detail}
        print(name, "PASS" if all(checks.values()) else "CHECK", json.dumps(checks, ensure_ascii=False), flush=True)

    try:
        _, ws_obj = stack.call("POST", "/api/v1/workspaces", {"name": "r31"})
        ws = ws_obj["workspace_id"]
        put_file(stack, ws, "spec.pdf", base.spec_pdf())
        put_file(stack, ws, "sales.xlsx", xlsx_fixture())
        put_file(stack, ws, "chart.png", png_fixture())
        put_file(stack, ws, "notes.md", "# Notes\n\nThroughput target is 1,000 requests per minute.\n".encode())
        summary = wait_index(stack, ws)
        listed = files(stack, ws)

        # R31-01 indexing + capability state (WO-01)
        caps = {name: (f.get("capabilities") or {}) for name, f in listed.items()}
        record("R31-01 indexing and capability state", {
            "pdf_text_index_ready": caps.get("spec.pdf", {}).get("text_index") == "ready",
            "xlsx_text_index_ready": caps.get("sales.xlsx", {}).get("text_index") == "ready",
            "png_not_failed": caps.get("chart.png", {}).get("text_index") in ("ready", "not_applicable"),
            "png_vision_supported": caps.get("chart.png", {}).get("vision") == "supported",
            "no_failed_files": not summary.get("failed"),
        }, {"summary": summary, "capabilities": caps})

        # R31-02 keyword / vector / hybrid, Korean and English, locators (WO-01)
        runs = {}
        for q in ("처리량", "Throughput target", "Q4 목표 미달"):
            for mode in ("keyword", "vector", "hybrid"):
                payload = search(stack, ws, q, mode)
                runs[f"{mode}:{q}"] = [
                    {"file": r["file_name"], "page": r.get("page_number"), "section": r.get("section"),
                     "matched_by": r.get("matched_by"), "excerpt": r["excerpt"][:80]}
                    for r in payload.get("results", [])[:3]
                ] + ([{"mode_effective": payload.get("mode_effective"), "degraded": payload.get("degraded")}])
        top = lambda key: (runs[key][0] if runs[key] and "file" in runs[key][0] else {})
        record("R31-02 keyword/vector/hybrid retrieval", {
            "keyword_ko_pdf_page4": top("keyword:처리량").get("file") == "spec.pdf" and top("keyword:처리량").get("page") == 4,
            "hybrid_ko_pdf_page4": top("hybrid:처리량").get("file") == "spec.pdf" and top("hybrid:처리량").get("page") == 4,
            "vector_returns_results": bool(top("vector:처리량")),
            "keyword_en_markdown": top("keyword:Throughput target").get("file") == "notes.md",
            "hybrid_en_markdown": top("hybrid:Throughput target").get("file") == "notes.md",
            "xlsx_sheet_locator": top("hybrid:Q4 목표 미달").get("file") == "sales.xlsx"
            and top("hybrid:Q4 목표 미달").get("section") == "분기매출",
        }, runs)

        # R31-03 agent search -> read -> citation (WO-01/WO-03)
        t3 = base.run_turn(stack, "r31-c3", "워크스페이스에서 '처리량'이 나오는 곳을 찾아서 그 부분을 읽고, 수치와 PDF 쪽 번호를 알려 줘.", ws)
        searched = [t for t in t3["traces"] if t["tool"] in ("workspace_search_text", "workspace_retrieve")]
        record("R31-03 search to read with page", {
            "searched": bool(searched),
            "answer_numbers": any(k in (t3.get("answer") or "") for k in ("1,250", "1250")),
            "answer_page": "4" in (t3.get("answer") or ""),
        }, t3)

        # R31-04 DOCX report saved into the workspace (WO-04)
        t4 = base.run_turn(stack, "r31-c4", "spec.pdf와 sales.xlsx의 핵심 수치로 한 쪽 요약 보고서를 만들어서 워크스페이스에 reports/summary.docx로 저장해 줘.", ws)
        saved = tool_results(t4, "workspace_create_document")
        listed = files(stack, ws)
        docx_ok = False
        if "reports/summary.docx" in listed:
            data = get_bytes(stack, f"/api/v1/workspaces/{ws}/files/{listed['reports/summary.docx']['file_id']}/content")
            from docx import Document  # independent re-open of the stored file
            text = "\n".join(p.text for p in Document(io.BytesIO(data)).paragraphs)
            docx_ok = data[:2] == b"PK" and bool(text.strip())
        _, run4 = stack.call("GET", f"/api/v1/agent/runs/{t4['run_id']}?conversation_id=r31-c4")
        record("R31-04 DOCX saved to workspace", {
            "create_document_called": bool(saved),
            "file_in_explorer": "reports/summary.docx" in listed,
            "stored_docx_reopens_with_text": docx_ok,
            "no_unverified_claim": "unverified_save_claim" not in (run4.get("partial_reasons") or {}),
        }, {"turn": t4, "files": sorted(listed)})

        # R31-05 XLSX edit to a new file: change applied, rest preserved, original untouched (WO-02/WO-04)
        original = get_bytes(stack, f"/api/v1/workspaces/{ws}/files/{listed['sales.xlsx']['file_id']}/content")
        t5 = base.run_turn(stack, "r31-c5", "sales.xlsx에서 Q4 목표(C5 셀)를 200으로 바꿔서 sales-v2.xlsx로 저장해 줘. 원본은 그대로 둬.", ws)
        listed = files(stack, ws)
        checks5 = {"update_called": bool(tool_results(t5, "workspace_update_document")),
                   "new_file": "sales-v2.xlsx" in listed}
        if "sales-v2.xlsx" in listed:
            from openpyxl import load_workbook
            edited = load_workbook(io.BytesIO(get_bytes(stack, f"/api/v1/workspaces/{ws}/files/{listed['sales-v2.xlsx']['file_id']}/content")))
            checks5["sheet_name_kept"] = "분기매출" in edited.sheetnames
            sheet = edited["분기매출"] if "분기매출" in edited.sheetnames else edited.worksheets[0]
            checks5.update({
                "c5_is_200": sheet["C5"].value == 200,
                "other_cells_preserved": sheet["B5"].value == 180 and sheet["A1"].value == "분기" and sheet["F5"].value == "Q4 목표 미달",
                "formula_preserved": str(sheet["D5"].value).startswith("="),
            })
        after = get_bytes(stack, f"/api/v1/workspaces/{ws}/files/{listed['sales.xlsx']['file_id']}/content")
        checks5["original_unchanged"] = after == original
        record("R31-05 XLSX edit preserves workbook", checks5, t5)

        # R31-06 PPTX create -> update -> re-read (WO-02/WO-04)
        t6a = base.run_turn(stack, "r31-c6", "슬라이드 2장짜리 발표 자료를 deck.pptx로 워크스페이스에 만들어 줘. 1장 제목 'R3.1 개요', 2장 제목 '다음 단계'.", ws)
        t6b = base.run_turn(stack, "r31-c6", "deck.pptx의 2번째 슬라이드 제목을 '결론'으로 바꿔서 deck-v2.pptx로 저장해 줘.", ws)
        listed = files(stack, ws)
        titles = []
        if "deck-v2.pptx" in listed:
            from pptx import Presentation
            try:
                prs = Presentation(io.BytesIO(get_bytes(stack, f"/api/v1/workspaces/{ws}/files/{listed['deck-v2.pptx']['file_id']}/content")))
                titles = [s.shapes.title.text if s.shapes.title is not None else "" for s in prs.slides]
            except Exception as exc:  # a file that does not open is a failed check, not a crash
                titles = [f"<unreadable: {type(exc).__name__}>"]
        record("R31-06 PPTX create, edit, re-read", {
            "created": "deck.pptx" in listed,
            "edited_copy": "deck-v2.pptx" in listed,
            "title_changed": "결론" in titles,
            "first_slide_kept": any("R3.1" in t for t in titles),
        }, {"create": t6a, "edit": t6b, "titles": titles})

        # R31-07 image vision on a workspace image (WO-05)
        t7 = base.run_turn(stack, "r31-c7", "chart.png 이미지를 직접 보고 어떤 그래프인지, 가장 높은 막대가 무엇인지 알려 줘.", ws)
        views = tool_results(t7, "workspace_view_page")
        record("R31-07 image vision", {
            "vision_tool_used": bool(views),
            "vision_completed": any(v["status"] == "completed" for v in views),
            "highest_bar_q3": "Q3" in (t7.get("answer") or ""),
        }, t7)

        # R31-08 real body change -> revision -> re-read gives the new content (WO-06)
        changed = base.spec_pdf().replace(b"0.31", b"0.42") if b"0.31" in base.spec_pdf() else None
        if changed is None:  # text is compressed in the PDF stream: rebuild with new numbers
            import pymupdf as fitz
            doc = fitz.open(stream=base.spec_pdf(), filetype="pdf")
            page = doc[2]
            page.add_redact_annot(page.rect)
            page.apply_redactions()
            page.insert_textbox(fitz.Rect(50, 60, 545, 400), "평가 항목 A 안전성. 누설 전류 측정값 0.42mA로 변경됨.", fontname="korea", fontsize=11)
            changed = doc.tobytes()
        base.run_turn(stack, "r31-c8", "spec.pdf 3페이지의 누설 전류 측정값을 알려 줘.", ws)
        put_file(stack, ws, "spec.pdf", changed, overwrite=True)
        t8 = base.run_turn(stack, "r31-c8", "방금 파일이 바뀌었어. spec.pdf 3페이지 누설 전류 측정값을 다시 확인해 줘.", ws)
        record("R31-08 changed body is re-read", {
            "re_read": bool(tool_results(t8, "workspace_read_file")),
            "new_value": "0.42" in (t8.get("answer") or ""),
            "old_value_not_reported_as_current": "0.31mA" not in (t8.get("answer") or "").split("이전")[0],
        }, t8)
    finally:
        evidence["finished_at"] = time.time()
        Path(args.out).write_text(json.dumps(evidence, ensure_ascii=False, indent=1))
        stack.stop()


if __name__ == "__main__":
    main()
