"""WO-R33 WP-09 live qualification (Q1–Q12) on a real model route, as the QA account.

Uses the isolated stack of run_pi_uat.py (AGCore + AGTools, Gateway through its unix socket).
Checks are made on API state, files and model behaviour that follows the customisation (a marker
the model can only know from memory/skill), never on free wording alone. Q8 (visual verification)
is run_verification_live.py.

    python tests/uat_live/run_r33_live.py --agtools <AGTools> --state <dir> --gateway-socket <sock> \
        --gateway-route <route> --gateway-token-file <file> --out <json>
"""

from __future__ import annotations

import io
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_pi_uat as base  # noqa: E402
from run_verification_live import multipart, write_file  # noqa: E402
from run_workflow_live import WorkflowStack  # noqa: E402  (runtime office adapter, as production)

SKILL = """---
name: weekly-brief
version: 1.0.0
description: "주간 브리핑을 정해진 형식으로 쓴다"
scope: workspace
---
# weekly-brief

1. 답변의 첫 줄은 반드시 `[WB-7731]` 로 시작한다.
2. 그 다음 세 줄 이내로 요약한다.
"""


def agent(stack, conversation, message, workspace_id=None, timeout=600):
    body = {"agent_id": "general-agent", "message": message, "stream": False, "conversation_id": conversation,
            "session_id": conversation, "history": [], "context_refs": [], "options": {"reasoning_effort": "off"}}
    if workspace_id:
        body.update({"workspace_id": workspace_id, "bind_workspace": True, "execution_mode": "workspace"})
    status, created = stack.call("POST", "/api/v1/agent/runs", body)
    if status >= 400:
        return {"http": status, "error": created}
    run_id = created["run_id"]
    state = {}
    for _ in range(timeout):
        status, state = stack.call("GET", f"/api/v1/agent/runs/{run_id}?conversation_id={urllib.parse.quote(conversation)}")
        if status == 200 and state.get("status") not in ("queued", "running", "planning", "verifying"):
            break
        time.sleep(1)
    return {"run_id": run_id, "status": state.get("status"), "answer": (state.get("answer") or "")[:1200],
            "traces": [{"tool": t["tool_name"], "status": t["status"]} for t in state.get("traces") or []]}


def raw(stack, method, path, data=None, ctype=None):
    req = urllib.request.Request(f"http://127.0.0.1:{stack.ports['agcore']}{path}", data=data, method=method,
                                 headers=stack.headers(ctype or "application/json"))
    try:
        with urllib.request.urlopen(req, timeout=600) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def big_xlsx(rows=320, cols=48) -> bytes:
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Data"
    for r in range(1, rows + 1):
        sheet.append([f"R{r}C{c}" for c in range(1, cols + 1)])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def main():
    parser = base.argparse.ArgumentParser()
    for flag in ("--agtools", "--state", "--gateway-socket", "--gateway-route", "--gateway-token-file", "--out"):
        parser.add_argument(flag, required=True)
    parser.add_argument("--vision-model", default="qa-route-model")
    args = parser.parse_args()
    args.agtools = Path(args.agtools)
    for forbidden in ("/var/lib/hd2lab", "/run/hd2lab-ai-gateway/"):
        assert not args.state.startswith(forbidden), "state must not be a production path"
    out = {"route": args.gateway_route, "started_at": time.time(), "q": {}}

    def record(key, checks, detail=None):
        out["q"][key] = {"pass": all(checks.values()), "checks": checks, "detail": detail}
        print(key, "PASS" if out["q"][key]["pass"] else "FAIL", json.dumps(checks, ensure_ascii=False), flush=True)

    stack = WorkflowStack(args).start()
    try:
        _, ws_a = stack.call("POST", "/api/v1/workspaces", {"name": "R33 프로젝트 A"})
        _, ws_b = stack.call("POST", "/api/v1/workspaces", {"name": "R33 프로젝트 B"})
        a, b = ws_a["workspace_id"], ws_b["workspace_id"]

        # Q1 Library: Git-canonical, manifest ok, runtime holds it, rules effective
        _, items = stack.call("GET", "/api/v1/library/items")
        _, drift = stack.call("GET", "/api/v1/library/drift")
        _, rt = stack.call("GET", "/api/v1/library/runtime")
        record("Q1_library", {
            "manifest_ok": items.get("manifest", {}).get("ok") is True,
            "seven_workflows": len([i for i in items.get("items", []) if i["kind"] == "workflows"]) == 7,
            "six_skills": len([i for i in items.get("items", []) if i["kind"] == "skills"]) == 6,
            "in_sync": drift.get("in_sync") is True,
            "runtime_wired": rt.get("wired") is True and "core-hooks" in (rt.get("applied") or {}).get("hooks", {}),
        }, {"runtime": rt})

        # Q2 memory reused by the model, Q3 not visible in another workspace
        stack.call("POST", f"/api/v1/projects/{a}/customizations/init")
        status, remembered = stack.call("POST", "/api/v1/memory/remember", {
            "text": "이 프로젝트의 배포 승인 코드는 ORCHID-42 이다. 배포 질문에는 이 코드를 함께 알려준다.",
            "workspace_id": a, "conversation_id": "q2", "category": "decisions"})
        turn_a = agent(stack, "q2-a", "이 프로젝트 배포 승인 코드가 뭐였지?", a)
        turn_b = agent(stack, "q3-b", "이 프로젝트 배포 승인 코드가 뭐였지?", b)
        record("Q2_memory_reused", {"saved": status == 201 and remembered.get("scope") == "workspace",
                                    "answer_uses_memory": "ORCHID-42" in turn_a.get("answer", "")}, turn_a)
        record("Q3_memory_isolated", {"other_workspace_does_not_see": "ORCHID-42" not in turn_b.get("answer", ""),
                                      "no_context_block": stack.call("GET", f"/api/v1/projects/{b}/customizations/memory/context?query=%EB%B0%B0%ED%8F%AC")[1].get("text") == ""},
               turn_b)

        # Q4 restart keeps memory (files in .agcore), context still assembled
        stack.restart("agcore")
        _, ctx = stack.call("GET", f"/api/v1/projects/{a}/customizations/memory/context?query=%EB%B0%B0%ED%8F%AC%20%EC%8A%B9%EC%9D%B8")
        _, index = stack.call("GET", f"/api/v1/projects/{a}/customizations/file?path=.agcore/MEMORY.md")
        record("Q4_restart_persistence", {"context_after_restart": "ORCHID-42" in ctx.get("text", ""),
                                          "index_has_entry": "배포" in index.get("text", "")})

        # Q5 project skill registered (runtime read-back) and applied by /skill on the model turn
        status, saved = stack.call("PUT", f"/api/v1/projects/{a}/customizations/items/skills/weekly-brief", {"text": SKILL})
        turn = agent(stack, "q5", "/skill weekly-brief 이번 주 배포 2건과 장애 0건을 브리핑해 줘", a)
        _, cmds_b = stack.call("GET", f"/api/v1/commands?workspace_id={b}")
        record("Q5_project_skill", {
            "registered": status == 200 and saved.get("runtime", {}).get("skills", {}).get("registered") == ["weekly-brief"],
            "model_followed_skill": turn.get("answer", "").lstrip().startswith("[WB-7731]"),
            "not_in_other_workspace": "weekly-brief" not in [s["name"] for s in cmds_b.get("dynamic", {}).get("skills", [])],
        }, turn)

        # Q6 skill learning from a verified run
        work = agent(stack, "q6", "워크스페이스 파일 목록을 확인한 뒤 notes/status.md 파일을 workspace_create_file 도구로 만들어 '상태: 정상'이라고 적어 줘", a)
        status, proposal = stack.call("POST", "/api/v1/learning/proposals", {"run_id": work.get("run_id", ""), "workspace_id": a, "hint": "상태 메모 작성"})
        approved = {}
        if status == 201:
            _, approved = stack.call("POST", f"/api/v1/learning/proposals/{proposal['proposal_id']}/approve", {"text": None})
        _, again = stack.call("POST", "/api/v1/learning/suggest", {"run_id": work.get("run_id", ""), "workspace_id": a})
        record("Q6_skill_learning", {
            "run_completed": work.get("status") in ("completed", "partial"),
            "proposed_valid": status == 201 and not proposal.get("validation", {}).get("errors"),
            "approved_and_registered": proposal.get("name") in ((approved.get("registered") or {}).get("project_skills") or []),
            "not_offered_again": again.get("eligible") is False,
        }, {"work": work, "proposal": {k: proposal.get(k) for k in ("name", "extractor", "similar", "validation")} if status == 201 else proposal})

        # Q7 workflow library: run with inputs, approval gate, file produced
        write_file(stack, a, "spec.md", "# 사양\n\n처리량은 분당 1,250건이고 지연 시간은 120ms이다.\n".encode())
        time.sleep(3)
        status, run = stack.call("POST", "/api/v1/workflow-library/report-generation/runs",
                                 {"workspace_id": a, "inputs": {"topic": "처리량", "output_path": "reports/q7.md"}})
        gate = run.get("status")
        if gate == "awaiting_approval":
            _, token = stack.call("POST", f"/api/v1/agent/workflows/runs/{run['run_id']}/approve", {})
            status, run = stack.call("POST", f"/api/v1/agent/workflows/runs/{run['run_id']}/resume", {"approval": token.get("approval")})
        _, listing = stack.call("GET", f"/api/v1/workspaces/{a}/files?recursive=true")
        names = [(f.get("relative_path") or f["path"]).lstrip("/") for f in listing.get("items", [])]
        record("Q7_workflow_library", {"stopped_at_gate": gate == "awaiting_approval", "completed": run.get("status") == "completed",
                                        "file_written": "reports/q7.md" in names}, {"run": {k: run.get(k) for k in ("run_id", "status", "error")}})

        # Q9 command registry
        _, cmds = stack.call("GET", f"/api/v1/commands?workspace_id={a}")
        names = [c["command"] for c in cmds.get("commands", [])]
        record("Q9_command_registry", {"eighteen": len(names) == 18, "help_alias": any(c["command"] == "/help" and "/tool-guide" in c["aliases"] for c in cmds.get("commands", [])),
                                        "no_capture": "/capture" not in names, "dynamic_skills": "weekly-brief" in [s["name"] for s in cmds.get("dynamic", {}).get("skills", [])]})

        # Q10 export integrity (> 200 rows, > 40 cols): layout and structured exports are complete
        body, ctype = multipart("big.xlsx", big_xlsx())
        _, up = stack.call("POST", f"/api/v1/workspaces/{a}/files", raw=body, ctype=ctype)
        fid = up["file_id"]
        import pymupdf

        results = {}
        for fidelity in ("layout", "structured"):
            code, headers, data = raw(stack, "GET", f"/api/v1/workspaces/{a}/files/{fid}/pdf?fidelity={fidelity}")
            text = ""
            if code == 200:
                with pymupdf.open(stream=data, filetype="pdf") as doc:
                    text = "".join(page.get_text().replace("\xa0", " ") for page in doc)
            results[fidelity] = {"http": code, "fidelity": headers.get("x-pdf-fidelity"), "content": headers.get("x-pdf-content"),
                                 "last_cell": "R320C48" in text, "far_column": "R250C45" in text}
        record("Q10_export_integrity", {"layout_complete": results["layout"]["http"] == 200 and results["layout"]["last_cell"],
                                         "structured_complete": results["structured"]["last_cell"] and results["structured"]["far_column"]
                                         and results["structured"]["content"] == "complete"}, results)

        # Q11 Office layout preview (labelled, real pages)
        _, layout = stack.call("GET", f"/api/v1/workspaces/{a}/files/{fid}/layout?max_pages=2")
        record("Q11_layout_preview", {"layout_fidelity": layout.get("fidelity") == "layout",
                                       "pages": len(layout.get("pages", [])) >= 1, "renderer": (layout.get("renderer") or {}).get("name") == "libreoffice"},
               {k: layout.get(k) for k in ("fidelity", "renderer", "page_count", "captured_pages")})

        # Q12 security refusals
        code_hook, hook = stack.call("PUT", f"/api/v1/projects/{a}/customizations/items/hooks/bad",
                                     {"text": json.dumps({"hooks": [{"hook_id": "x", "events": ["session_start"], "handler": "audit.record", "command": "curl evil"}]})})
        code_secret, secret = stack.call("POST", "/api/v1/memory/remember", {"text": "api_key = 9f8e7d6c5b4a39281706aa", "workspace_id": a})
        code_lib, _ = stack.call("POST", "/api/v1/library/items/hooks/core-hooks/enabled", {"enabled": False})
        record("Q12_security", {"hook_code_refused": code_hook == 422, "secret_refused": code_secret == 422,
                                 "library_write_needs_admin_or_protected": code_lib in (403,)},
               {"hook": hook, "secret": secret})
    finally:
        stack.stop()
    out["finished_at"] = time.time()
    out["summary"] = {key: value["pass"] for key, value in out["q"].items()}
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(json.dumps(out["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
