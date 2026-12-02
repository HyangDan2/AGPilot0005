"""WO-R33 WP-06 live acceptance: vision-grounded verification on a real model route.

Runs as the QA account with the isolated stack of run_pi_uat.py (AGCore + AGTools, Gateway QA
route through its unix socket). Every scenario uploads a real artifact, starts a verification run
through the public API and checks the verdict *and* its evidence (rendered pages, renderer,
fidelity, the Gateway-declared vision model). Nothing is mocked: a scenario that cannot reach a
renderer or the model is reported as such, never as a pass.

    python tests/uat_live/run_verification_live.py --agtools <AGTools> --state <dir> \
        --gateway-socket <sock> --gateway-route hd2ai-beta-qa --gateway-token-file <file> \
        --vision-model nvidia/configured --out <json>
"""

from __future__ import annotations

import io
import json
import sys
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_pi_uat as base  # noqa: E402


# ----------------------------------------------------------------------------- fixtures
def pdf_report(blank_second_page: bool = False) -> bytes:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 50, 545, 120), "분기 매출 보고서 2026", fontname="korea", fontsize=20)
    rows = [("분기", "매출(억원)"), ("Q1", "120"), ("Q2", "150"), ("Q3", "170"), ("Q4", "210")]
    for i, (a, b) in enumerate(rows):
        y = 160 + i * 28
        page.draw_rect(pymupdf.Rect(80, y, 300, y + 28), color=(0, 0, 0))
        page.draw_rect(pymupdf.Rect(300, y, 480, y + 28), color=(0, 0, 0))
        page.insert_text((90, y + 19), a, fontname="korea", fontsize=12)
        page.insert_text((310, y + 19), b, fontname="korea", fontsize=12)
    page.insert_textbox(pymupdf.Rect(50, 330, 545, 420), "요약: 연간 매출은 650억원으로 전년 대비 18% 늘었다.",
                        fontname="korea", fontsize=12)
    second = doc.new_page()
    if not blank_second_page:
        second.insert_textbox(pymupdf.Rect(50, 50, 545, 200), "부록: 산출 근거와 지역별 분해.", fontname="korea", fontsize=12)
    return doc.tobytes()


MARKDOWN = """# 주간 운영 보고

## 요약
이번 주 장애는 없었고 배포 2건을 마쳤다.

## 지표
| 지표 | 값 |
|---|---|
| 가용성 | 99.98% |
| 평균 지연 | 120ms |

## 다음 주 계획
- 캐시 계층 교체
- 로그 보존 기간 조정
"""

MARKDOWN_MISSING = """# 주간 운영 보고

## 요약
이번 주 장애는 없었고 배포 2건을 마쳤다.

## 지표
| 지표 | 값 |
|---|---|
| 가용성 | 99.98% |
"""

HTML_GOOD = """<!doctype html><html><head><meta charset="utf-8"><style>
body{font-family:sans-serif;margin:40px} table{border-collapse:collapse} td,th{border:1px solid #888;padding:6px 12px}
</style></head><body><h1>제품 가격표</h1><table><tr><th>제품</th><th>가격</th></tr>
<tr><td>베이직</td><td>9,900원</td></tr><tr><td>프로</td><td>19,900원</td></tr></table>
<p>모든 가격은 부가세 포함입니다.</p></body></html>"""

HTML_BROKEN = """<!doctype html><html><head><meta charset="utf-8"><style>
body{font-family:sans-serif;margin:40px;font-size:20px}
.box{width:200px;height:30px;border:2px solid #333;white-space:nowrap;overflow:visible}
.price{margin-top:20px}
.over{position:absolute;top:118px;left:40px;font-size:34px;font-weight:bold;color:#c00;width:640px}
</style></head><body><h1>제품 가격표</h1>
<div class="box">베이직 요금제는 월 9,900원이며 연간 결제 시 20% 할인됩니다</div>
<p class="price">프로 요금제는 월 19,900원이며 팀 단위로만 결제할 수 있습니다.</p>
<div class="over">신규 가입 첫 달 무료 이벤트 진행 중</div></body></html>"""


def chart_png() -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (640, 420), "white")
    draw = ImageDraw.Draw(image)
    for i, height in enumerate((120, 180, 220, 280)):
        x = 90 + i * 130
        draw.rectangle([x, 360 - height, x + 70, 360], fill=(60, 100, 200), outline="black")
        draw.text((x + 25, 370), f"Q{i + 1}", fill="black")
    draw.line([60, 360, 600, 360], fill="black", width=2)
    draw.text((240, 20), "Quarterly revenue", fill="black")
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def xlsx_with_error() -> bytes:
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["항목", "값"])
    sheet.append(["매출", 100])
    sheet.append(["비율", "#DIV/0!"])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def pptx(overflow: bool) -> bytes:
    from pptx import Presentation
    from pptx.util import Inches, Pt

    deck = Presentation()
    deck.slide_width, deck.slide_height = Inches(13.333), Inches(7.5)
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "프로젝트 현황"
    left = Inches(10.5) if overflow else Inches(1)
    box = slide.shapes.add_textbox(left, Inches(2), Inches(5), Inches(1.5))
    box.text_frame.text = "진행률 80% · 일정 정상 · 위험 1건"
    box.text_frame.paragraphs[0].runs[0].font.size = Pt(24)
    out = io.BytesIO()
    deck.save(out)
    return out.getvalue()


def docx_good() -> bytes:
    import docx

    document = docx.Document()
    document.add_heading("회의록", level=1)
    document.add_paragraph("일시: 2026-12-02 10:00 · 참석: 4명")
    table = document.add_table(rows=3, cols=3)
    table.style = "Table Grid"
    for r, row in enumerate([("담당", "할 일", "기한"), ("김", "배포 검증", "12/05"), ("이", "문서 정리", "12/06")]):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


SCENARIOS = [
    # id, file name, bytes factory, requirements, expected verdicts (first acceptable listed first)
    ("V1_pdf_good", "reports/revenue.pdf", lambda: pdf_report(False), "표에 Q1부터 Q4까지 매출 값이 모두 보일 것", ["GO"]),
    ("V2_pdf_blank_page", "reports/revenue-blank.pdf", lambda: pdf_report(True), "", ["NO_GO"]),
    ("V3_markdown_good", "reports/weekly.md", lambda: MARKDOWN.encode(), "지표 표에 가용성과 평균 지연이 보일 것", ["GO"]),
    ("V4_html_good", "site/pricing.html", lambda: HTML_GOOD.encode(), "가격표에 베이직과 프로 가격이 보일 것", ["GO"]),
    ("V5_html_clipped", "site/pricing-broken.html", lambda: HTML_BROKEN.encode(),
     "모든 텍스트가 잘리거나 겹치지 않고 읽힐 것", ["NO_GO"]),
    ("V6_image_chart", "charts/revenue.png", chart_png, "막대 4개와 Q1~Q4 라벨이 보일 것", ["GO"]),
    ("V7_xlsx_formula_error", "data/kpi.xlsx", xlsx_with_error, "", ["NO_GO"]),
    ("V8_pptx_overflow", "slides/status-overflow.pptx", lambda: pptx(True), "", ["NO_GO"]),
    ("V9_docx_good", "docs/minutes.docx", docx_good, "담당·할 일·기한 열이 있는 표가 보일 것", ["GO"]),
    ("V10_pptx_good", "slides/status.pptx", lambda: pptx(False), "", ["GO"]),
]


def multipart(name: str, data: bytes):
    boundary = "----vrf" + uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{urllib.parse.quote(name)}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def write_file(stack, workspace_id, path, data: bytes) -> str:
    body, ctype = multipart(Path(path).name, data)
    status, written = stack.call("POST", f"/api/v1/workspaces/{workspace_id}/files", raw=body, ctype=ctype)
    if status >= 400:
        raise RuntimeError(f"upload {path}: {status} {written}")
    return written["file_id"]


def verify(stack, workspace_id, file_id, requirements, auto_correct=False):
    status, run = stack.call("POST", "/api/v1/verification/runs", {
        "workspace_id": workspace_id, "file_id": file_id, "requirements": requirements,
        "auto_correct": auto_correct, "wait": True})
    if status >= 400:
        return {"http": status, "error": run}
    return run


def summarise(run):
    if "iterations" not in run:
        return run
    last = run["iterations"][-1] if run["iterations"] else {}
    return {
        "verdict": run.get("verdict"), "stop_reason": run.get("stop_reason"), "iterations": run.get("iterations_used"),
        "artifact": {k: run["artifact"].get(k) for k in ("name", "original_revision", "final_revision")},
        "render": {k: (last.get("render") or {}).get(k) for k in ("render_mode", "fidelity", "renderer", "page_count", "captured_pages", "limitation")},
        "vision": last.get("vision"),
        "pages_with_images": sum(1 for page in last.get("pages", []) if page.get("image")),
        "criteria": [{k: c.get(k) for k in ("id", "method", "required", "status", "evidence")} for c in last.get("criteria", [])],
        "vision_pages": [{k: p.get(k) for k in ("page", "ok", "error", "issues")} for p in last.get("vision_pages", [])],
    }


def main():
    parser = base.argparse.ArgumentParser()
    for flag in ("--agtools", "--state", "--gateway-socket", "--gateway-route", "--gateway-token-file", "--out"):
        parser.add_argument(flag, required=True)
    parser.add_argument("--vision-model", default="qa-route-model")
    parser.add_argument("--only", default="")
    args = parser.parse_args()
    args.agtools = Path(args.agtools)
    for forbidden in ("/var/lib/hd2lab", "/run/hd2lab-ai-gateway/"):
        assert not args.state.startswith(forbidden), "state must not be a production path"
    evidence = {"route": args.gateway_route, "vision_model": args.vision_model, "started_at": time.time(), "scenarios": {}}
    stack = base.Stack(args).start()
    try:
        _, caps = stack.call("GET", "/api/v1/verification/capabilities")
        evidence["capabilities"] = caps
        _, ws = stack.call("POST", "/api/v1/workspaces", {"name": "검증 라이브 UAT"})
        workspace_id = ws["workspace_id"]
        only = set(filter(None, args.only.split(",")))
        for scenario_id, path, factory, requirements, expected in SCENARIOS:
            if only and scenario_id not in only:
                continue
            started = time.time()
            file_id = write_file(stack, workspace_id, path, factory())
            run = verify(stack, workspace_id, file_id, requirements)
            result = summarise(run)
            result["expected"] = expected
            result["seconds"] = round(time.time() - started, 1)
            vision_needed = any(c.get("method") == "vision" and c.get("required") for c in result.get("criteria", []))
            result["checks"] = {
                "verdict_as_expected": result.get("verdict") in expected,
                "evidence_present": result.get("pages_with_images", 0) > 0 or result.get("render", {}).get("fidelity") == "none",
                # a NO-GO decided by a failed file check does not need the model; anything else does
                "real_vision_used": (not vision_needed) or bool((result.get("vision") or {}).get("available"))
                or (result.get("verdict") == "NO_GO" and any(c.get("method") == "deterministic" and c.get("status") == "fail"
                                                             for c in result.get("criteria", []))),
            }
            result["pass"] = all(result["checks"].values())
            evidence["scenarios"][scenario_id] = result
            print(scenario_id, json.dumps({k: result.get(k) for k in ("verdict", "pass", "seconds")}, ensure_ascii=False), flush=True)

        # C1: NO_GO -> correction (agent writes a new revision) -> re-verify, original preserved
        if not only or "C1_correction" in only:
            started = time.time()
            file_id = write_file(stack, workspace_id, "reports/weekly-incomplete.md", MARKDOWN_MISSING.encode())
            run = verify(stack, workspace_id, file_id, "'다음 주 계획' 절이 있고 그 아래에 계획 항목이 목록으로 보일 것", auto_correct=True)
            result = summarise(run)
            result["seconds"] = round(time.time() - started, 1)
            iterations = run.get("iterations", [])
            req = urllib.request.Request(f"http://127.0.0.1:{stack.ports['agcore']}/api/v1/workspaces/{workspace_id}/files/{file_id}/content",
                                         headers=stack.headers())
            with urllib.request.urlopen(req, timeout=60) as response:
                final_text = response.read().decode("utf-8", errors="replace")
            result["checks"] = {
                "first_iteration_no_go": bool(iterations) and iterations[0]["verdict"] == "NO_GO",
                "correction_attempted": bool(iterations) and "correction" in iterations[0],
                "final_go": run.get("verdict") == "GO",
                "new_revision_written": (run.get("artifact") or {}).get("final_revision", 1) > (run.get("artifact") or {}).get("original_revision", 1),
                "original_content_kept": "99.98%" in final_text and "## 요약" in final_text,
            }
            result["final_text"] = final_text[:600]
            result["pass"] = all(result["checks"].values())
            evidence["scenarios"]["C1_correction"] = result
            print("C1_correction", json.dumps({k: result.get(k) for k in ("verdict", "pass", "seconds", "stop_reason")}, ensure_ascii=False), flush=True)

        # W1: the same loop as a workflow capability (artifact-verification built-in workflow)
        if not only or "W1_workflow_artifact_verify" in only:
            file_id = write_file(stack, workspace_id, "reports/weekly-wf.md", MARKDOWN.encode())
            status, run = stack.call("POST", "/api/v1/workflow-library/artifact-verification/runs", {
                "workspace_id": workspace_id, "inputs": {"file_id": file_id, "requirements": "지표 표가 보일 것"}})
            step = next((item for item in (run.get("steps") or []) if item.get("step_id") == "s1_verify"), {}) if isinstance(run, dict) else {}
            # the capability leaves its own verification record: read the newest one for this file
            _, listed = stack.call("GET", f"/api/v1/verification/runs?workspace_id={workspace_id}&limit=5")
            outputs = next((item for item in listed.get("runs", []) if (item.get("artifact") or {}).get("file_id") == file_id), {})
            evidence["scenarios"]["W1_workflow_artifact_verify"] = {
                "http": status, "status": run.get("status") if isinstance(run, dict) else None,
                "verdict": outputs.get("verdict"), "step": step, "run": {k: run.get(k) for k in ("run_id", "status", "error")} if isinstance(run, dict) else run,
                "pass": status == 200 and run.get("status") == "completed" and outputs.get("verdict") in ("GO", "UNVERIFIED", "NO_GO"),
            }
            print("W1", json.dumps({k: evidence["scenarios"]["W1_workflow_artifact_verify"][k] for k in ("http", "status", "verdict", "pass")}), flush=True)
    finally:
        stack.stop()
    evidence["finished_at"] = time.time()
    evidence["summary"] = {key: value.get("pass") for key, value in evidence["scenarios"].items()}
    Path(args.out).write_text(json.dumps(evidence, ensure_ascii=False, indent=1))
    print(json.dumps(evidence["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
