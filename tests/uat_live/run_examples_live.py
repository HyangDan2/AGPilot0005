"""WO-PRERELEASE-01 WP-12: document generation with user examples, on a real model route.

Runs as the QA account with the isolated stack of run_pi_uat.py. Three generation turns:

    T  template  — DOCX meeting minutes built on the example as a template: the saved file must
                   carry the example's styles (Heading 1 colour, header text)
    S  few-shot  — PPTX status report with the example's outline as style reference
    B  baseline  — the same DOCX request with no example (for comparison)

Checks are made on the produced files (python-docx / python-pptx), never on wording.

    python tests/uat_live/run_examples_live.py --agtools <AGTools> --examples <dir with the 9 examples> \
        --state <dir> --gateway-socket <sock> --gateway-route <route> --gateway-token-file <file> --out <json>
"""

from __future__ import annotations

import io
import json
import sys
import time
import urllib.parse
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_pi_uat as base  # noqa: E402


def multipart(name: str, data: bytes):
    boundary = "----uat" + uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{urllib.parse.quote(name)}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def run(stack, conversation, message, workspace_id, examples):
    body = {"agent_id": "general-agent", "message": message, "stream": False, "conversation_id": conversation,
            "session_id": conversation, "history": [], "context_refs": [], "options": {"reasoning_effort": "off"},
            "workspace_id": workspace_id, "bind_workspace": True, "execution_mode": "workspace",
            "document_examples": examples}
    status, created = stack.call("POST", "/api/v1/agent/runs", body)
    if status >= 400:
        return {"http": status, "error": created}
    run_id = created["run_id"]
    for _ in range(900):
        status, state = stack.call("GET", f"/api/v1/agent/runs/{run_id}?conversation_id={urllib.parse.quote(conversation)}")
        if status == 200 and state.get("status") not in ("queued", "running", "planning", "verifying"):
            break
        time.sleep(1)
    return {"run_id": run_id, "status": state.get("status"), "answer": (state.get("answer") or "")[:400],
            "traces": [{"tool": t["tool_name"], "status": t["status"], "error": t.get("error_code")} for t in state.get("traces") or []]}


def download(stack, workspace_id, path):
    status, listing = stack.call("GET", f"/api/v1/workspaces/{workspace_id}/files?recursive=true")
    match = [f for f in listing.get("items", []) if f["kind"] == "file" and (f.get("relative_path") or f["path"]).lstrip("/") == path]
    if not match:
        return None, sorted((f.get("relative_path") or f["path"]).lstrip("/") for f in listing.get("items", []) if f["kind"] == "file")
    import urllib.request

    req = urllib.request.Request(f"http://127.0.0.1:{stack.ports['agcore']}/api/v1/workspaces/{workspace_id}/files/{match[0]['file_id']}/content",
                                 headers=stack.headers())
    with urllib.request.urlopen(req, timeout=60) as response:
        return response.read(), None


def docx_facts(data: bytes) -> dict:
    import docx
    from docx.shared import RGBColor

    document = docx.Document(io.BytesIO(data))
    h1 = document.styles["Heading 1"].font.color.rgb if "Heading 1" in [s.name for s in document.styles] else None
    return {"headings": [p.text for p in document.paragraphs if p.style.name.startswith("Heading")][:12],
            "tables": len(document.tables),
            "heading1_color": str(h1) if isinstance(h1, RGBColor) else None,
            "header": document.sections[0].header.paragraphs[0].text if document.sections else ""}


def pptx_facts(data: bytes) -> dict:
    from pptx import Presentation

    deck = Presentation(io.BytesIO(data))
    return {"slides": len(deck.slides), "tables": sum(1 for s in deck.slides for sh in s.shapes if sh.has_table),
            "titles": [s.shapes.title.text for s in deck.slides if s.shapes.title is not None][:10],
            "widescreen": int(deck.slide_width) > int(deck.slide_height) * 1.5}


def main():
    parser = base.argparse.ArgumentParser()
    for flag in ("--agtools", "--examples", "--state", "--gateway-socket", "--gateway-route", "--gateway-token-file", "--out"):
        parser.add_argument(flag, required=True)
    parser.add_argument("--vision-model", default="qa-route-model")
    args = parser.parse_args()
    args.agtools = Path(args.agtools)
    for forbidden in ("/var/lib/hd2lab", "/run/hd2lab-ai-gateway/"):
        assert not args.state.startswith(forbidden), "state must not be a production path"
    examples_dir = Path(args.examples)
    out_dir = Path(args.out).parent / "examples-live"
    out_dir.mkdir(parents=True, exist_ok=True)
    evidence = {"route": args.gateway_route, "started_at": time.time(), "turns": {}}
    stack = base.Stack(args).start()
    try:
        _, ws = stack.call("POST", "/api/v1/workspaces", {"name": "예시 문서 생성 UAT"})
        workspace_id = ws["workspace_id"]

        def register(file_name):
            body, ctype = multipart(file_name, (examples_dir / file_name).read_bytes())
            status, data = stack.call("POST", "/api/v1/document-examples", raw=body, ctype=ctype)
            assert status == 201, (status, data)
            return data

        minutes = register("hd2ai-example-meeting-minutes.docx")
        status_deck = register("hd2ai-example-project-status.pptx")
        evidence["registered"] = {"docx": {k: minutes[k] for k in ("document_id", "format")}, "pptx": {k: status_deck[k] for k in ("document_id", "format")},
                                  "docx_outline_head": minutes["outline"][:200]}
        request = ("다음 주 월요일 플랫폼팀 주간 회의 회의록을 workspace_create_document 도구로 {path} 파일로 작성해 줘. "
                   "참석자 4명, 안건 3개, 논의 내용, 결정 사항, 담당·기한·상태가 있는 실행 항목 표를 넣어 줘.")
        turns = {
            "T_template_docx": ("reports/회의록-템플릿.docx", [{"format": "docx", "name": "회의록 예시", "mode": "template",
                                                              "document_id": minutes["document_id"], "outline": minutes["outline"]}]),
            "B_baseline_docx": ("reports/회의록-기본.docx", []),
        }
        for name, (path, examples) in turns.items():
            result = run(stack, f"examples-{name}", request.format(path=path), workspace_id, examples)
            data, listing = download(stack, workspace_id, path)
            result["file"] = path
            result["facts"] = docx_facts(data) if data else {"missing": listing}
            if data:
                (out_dir / Path(path).name).write_bytes(data)
            evidence["turns"][name] = result
            print(name, json.dumps({k: result[k] for k in ("status", "facts")}, ensure_ascii=False)[:600], flush=True)
        deck_path = "slides/현황-예시스타일.pptx"
        result = run(stack, "examples-S_style_pptx",
                     f"프로젝트 현황 보고 발표 자료를 workspace_create_document 도구로 {deck_path} 파일로 만들어 줘. 요약, 작업 현황 표, 이슈와 요청 슬라이드를 포함해.",
                     workspace_id, [{"format": "pptx", "name": "현황 보고 예시", "mode": "style", "document_id": status_deck["document_id"], "outline": status_deck["outline"]}])
        data, listing = download(stack, workspace_id, deck_path)
        result["facts"] = pptx_facts(data) if data else {"missing": listing}
        if data:
            (out_dir / Path(deck_path).name).write_bytes(data)
        evidence["turns"]["S_style_pptx"] = result
        print("S_style_pptx", json.dumps({k: result[k] for k in ("status", "facts")}, ensure_ascii=False)[:600], flush=True)

        t = evidence["turns"]["T_template_docx"]["facts"]
        b = evidence["turns"]["B_baseline_docx"]["facts"]
        s = evidence["turns"]["S_style_pptx"]["facts"]
        evidence["checks"] = {
            "template_file_created": "headings" in t,
            "template_styles_applied": t.get("heading1_color") == "514369",
            "baseline_differs": b.get("heading1_color") != "514369" if "headings" in b else None,
            "style_deck_created": s.get("slides", 0) >= 3,
        }
    finally:
        stack.stop()
    evidence["finished_at"] = time.time()
    Path(args.out).write_text(json.dumps(evidence, ensure_ascii=False, indent=1))
    print(json.dumps(evidence["checks"], ensure_ascii=False))


if __name__ == "__main__":
    main()
