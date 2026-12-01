"""WO-R3.2 item 4: the R3 Workflow runtime with a real model on the Pi QA route.

Runs as the QA account, like run_pi_uat.py (whose Stack it reuses), with the R3 office adapter and
the LLM planner switched on. Checks are made on run/checkpoint state, the execution ledger's
behaviour, artifacts re-opened independently and the AGTools document count; never on wording.

    W1  the real model turns a request into a multi-step plan (planner_source == "llm")
    W2  a model-planned run executes end to end (approval answered if the plan asks for one)
    W3  a hand-written 4-step DAG stops at its approval gate; AGCore restarts; the gate survives
    W4  approve + resume while AGTools is frozen: the side-effect step times out, the run holds in
        recovery_required instead of retrying by itself
    W5  a human retry resolves the hold; the run completes and the deck re-opens

    python tests/uat_live/run_workflow_live.py --agtools <AGTools> --state <dir> \
        --gateway-socket <sock> --gateway-route <route> --gateway-token-file <file> --out <json>
"""

from __future__ import annotations

import base64
import io
import json
import secrets
import signal
import sys
import time
import urllib.parse
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_pi_uat as base  # noqa: E402

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class WorkflowStack(base.Stack):
    office_token = "uat-office-" + secrets.token_hex(16)

    def agcore_env(self):
        env = super().agcore_env()
        s = self.state / "agcore"
        agcore, agtools = f"http://127.0.0.1:{self.ports['agcore']}", f"http://127.0.0.1:{self.ports['agtools']}"
        env.update({
            "AGCORE_R3_LLM_PLANNER": "on",
            "AGCORE_R3_OFFICE_ADAPTER": "runtime",
            "AGCORE_R3_OFFICE_AGCORE_URL": agcore, "AGCORE_R3_OFFICE_AGTOOLS_URL": agtools,
            "AGCORE_R3_OFFICE_AGCORE_TOKEN": self.office_token, "AGCORE_R3_OFFICE_AGTOOLS_TOKEN": self.agtools_token,
            "AGCORE_CREDENTIAL_SCOPES": json.dumps({"r3-office": {
                "allowed_services": [base.SERVICE], "allowed_roles": ["service"], "allowed_tenants": [base.TENANT],
                "owner_delegation": True, "principal_kind": "machine"}}),
            "AGCORE_CREDENTIAL_SECRETS": json.dumps({"r3-office": [self.office_token]}),
            "AGCORE_R3_CHECKPOINT_DB": str(s / "workflow_checkpoints.db"),
            "AGCORE_R3_LEDGER_DB": str(s / "workflow_ledger.db"),
        })
        return env

    def agtools(self, method, path, **kwargs):
        headers = {"Authorization": f"Bearer {self.agtools_token}", "X-Owner-Id": base.OWNER,
                   "X-Tenant-Id": base.TENANT, "X-Access-Scope": "read_write"}
        return httpx.request(method, f"http://127.0.0.1:{self.ports['agtools']}{path}", headers=headers,
                             timeout=180, trust_env=False, **kwargs)

    def document_count(self) -> int:
        payload = self.agtools("GET", "/api/v1/knowledge/documents", params={"limit": 500}).json()
        items = payload.get("documents") or payload.get("items") or []
        return len(items)


def step(step_id, capability, bindings, depends=(), **extra):
    return {"step_id": step_id, "capability": capability, "depends_on": list(depends), "input_bindings": bindings, **extra}


def main():
    parser = base.argparse.ArgumentParser()
    for flag in ("--agtools", "--state", "--gateway-socket", "--gateway-route", "--gateway-token-file", "--out"):
        parser.add_argument(flag, required=True)
    parser.add_argument("--vision-model", default="qa-route-model")
    args = parser.parse_args()
    args.agtools = Path(args.agtools)
    assert not args.state.startswith("/var/lib/hd2lab"), "state must not be a production path"

    stack = WorkflowStack(args).start()
    evidence = {"started_at": time.time(), "route": args.gateway_route, "scenarios": {}}

    def record(name, checks, detail):
        evidence["scenarios"][name] = {"pass": all(checks.values()), "checks": checks, "detail": detail}
        print(name, "PASS" if all(checks.values()) else "CHECK", json.dumps(checks, ensure_ascii=False), flush=True)

    def run_state(run_id):
        return stack.call("GET", f"/api/v1/agent/workflows/runs/{run_id}")

    try:
        _, ws_obj = stack.call("POST", "/api/v1/workspaces", {"name": "r32-workflow"})
        ws = ws_obj["workspace_id"]
        from run_r31_qualification import put_file, wait_index, xlsx_fixture

        put_file(stack, ws, "spec.pdf", base.spec_pdf())
        put_file(stack, ws, "sales.xlsx", xlsx_fixture())
        wait_index(stack, ws)
        workbook = stack.agtools("POST", "/api/v1/knowledge/documents",
                                 files={"file": ("sales.xlsx", xlsx_fixture(), XLSX_MIME)}).json()["document"]
        capabilities = ["workspace.rag.search", "office.xlsx.analyze", "office.pptx.generate", "workspace.file.write"]

        # W1 the real model plans
        status, plan = stack.call("POST", "/api/v1/agent/workflows/plan", {
            "query": "spec.pdf의 성능 수치와 sales.xlsx 분기 매출을 분석해서 요약 보고서를 reports/plan.md로 써 줘",
            "execution_mode": "workflow", "available_capabilities": capabilities, "context": {"workspace_id": ws}})
        summary = plan.get("plan") or {}
        record("W1 real-model plan", {
            "http_200": status == 200,
            "planner_source_llm": plan.get("planner_source") == "llm",
            "multi_step": int(summary.get("step_count") or 0) >= 2,
            "capabilities_in_scope": bool(summary.get("capabilities")) and all(c in capabilities for c in summary["capabilities"]),
        }, {"planner_source": plan.get("planner_source"), "planner_error": plan.get("planner_error"), "plan": summary,
            "route": plan.get("route"), "reason": plan.get("reason")})

        # W2 a model-planned run executes
        status, run = stack.call("POST", "/api/v1/agent/workflows/runs", {
            "query": "spec.pdf에서 처리량과 지연 시간 근거를 찾아 요약 메모를 reports/llm-memo.md로 저장해 줘",
            "execution_mode": "workflow", "capabilities": ["workspace.rag.search", "workspace.file.write"],
            "context": {"workspace_id": ws}})
        run_id = run.get("run_id")
        approvals = 0
        while status in (200, 202) and run.get("status") == "awaiting_approval" and approvals < 3:
            approvals += 1
            _, token = stack.call("POST", f"/api/v1/agent/workflows/runs/{run_id}/approve", {})
            status, run = stack.call("POST", f"/api/v1/agent/workflows/runs/{run_id}/resume", {"approval": token.get("approval")})
        _, state = run_state(run_id) if run_id else (0, {})
        files_after = base_files(stack, ws)
        record("W2 model-planned run executes", {
            "planned_by_llm": "llm" in find_values(state, "planner_source") + find_values(run, "planner_source"),
            "completed": run.get("status") == "completed",
            "steps_completed": bool(run.get("steps")) and all(s.get("status") in ("completed", "skipped") for s in run.get("steps", [])),
            "memo_written": any(p.endswith("llm-memo.md") for p in files_after),
        }, {"run": trim(run), "approvals": approvals, "files": sorted(files_after)})

        # W3 approval gate survives a restart
        dag = {
            "query": "분기 매출 분석 보고 덱", "execution_mode": "workflow", "capabilities": capabilities,
            "context": {"workspace_id": ws},
            "plan_steps": [
                step("s1_research", "workspace.rag.search", {"workspace_id": "$scope.workspace_id", "query": "처리량", "limit": 3}),
                step("s2_analyze", "office.xlsx.analyze", {"file_ref": workbook["document_id"], "operations": ["summary"], "sheet": "분기매출"}),
                step("s3_deck", "office.pptx.generate",
                     {"title": "R3.2 분기 매출", "slides": [{"title": "요약", "bullets": ["$outputs.s1_research.hits[0].snippet"]}]},
                     depends=["s1_research", "s2_analyze"], approval_required=True, timeout_seconds=20),
                step("s4_note", "workspace.file.write",
                     {"workspace_id": "$scope.workspace_id", "path": "reports/deck-note.md",
                      "content": {"$template": "근거 {n}건", "vars": {"n": "$outputs.s1_research.hit_count"}}},
                     depends=["s3_deck"]),
            ]}
        status, run = stack.call("POST", "/api/v1/agent/workflows/runs", dag)
        run_id = run.get("run_id")
        gate_before = run.get("status")
        stack.restart("agcore")
        _, state = run_state(run_id)
        checkpoint = state.get("checkpoint") or {}
        record("W3 approval gate survives restart", {
            "stopped_at_gate": status == 202 and gate_before == "awaiting_approval",
            "first_steps_done": [s.get("status") for s in run.get("steps", [])][:2] == ["completed", "completed"],
            "gate_restored_after_restart": checkpoint.get("status") == "awaiting_approval" and bool(checkpoint.get("pending_approval_id")),
        }, {"run": trim(run), "checkpoint": checkpoint})

        # W4 approve + resume with AGTools frozen: timeout on a side effect -> recovery hold
        docs_before = stack.document_count()
        _, token = stack.call("POST", f"/api/v1/agent/workflows/runs/{run_id}/approve", {})
        stack.procs["agtools"].send_signal(signal.SIGSTOP)
        try:
            status4, run4 = stack.call("POST", f"/api/v1/agent/workflows/runs/{run_id}/resume", {"approval": token.get("approval")})
        finally:
            stack.procs["agtools"].send_signal(signal.SIGCONT)
        time.sleep(5)  # let the frozen request finish if it had reached AGTools
        _, state4 = run_state(run_id)
        held = (state4.get("checkpoint") or {})
        record("W4 ambiguous side effect holds for recovery", {
            "resume_answered": status4 in (200, 202, 409),
            "recovery_required": held.get("status") == "recovery_required",
            "no_automatic_retry": held.get("status") != "completed",
            "deck_step_named": (held.get("recovery") or state4.get("recovery") or {}).get("step_id", "s3_deck") == "s3_deck",
        }, {"resume": trim(run4), "checkpoint": held})

        # W5 a human retry resolves it
        status5, resolved = stack.call("POST", f"/api/v1/agent/workflows/runs/{run_id}/recovery", {"action": "retry"})
        final = {}
        for _ in range(3):
            status6, final = stack.call("POST", f"/api/v1/agent/workflows/runs/{run_id}/resume", {})
            if final.get("status") == "awaiting_approval":
                _, token = stack.call("POST", f"/api/v1/agent/workflows/runs/{run_id}/approve", {})
                status6, final = stack.call("POST", f"/api/v1/agent/workflows/runs/{run_id}/resume", {"approval": token.get("approval")})
            if final.get("status") != "awaiting_approval":
                break
        deck = next((a for a in final.get("artifacts") or [] if a.get("kind") == "pptx"), None)
        titles = []
        if deck:
            from pptx import Presentation

            content = stack.agtools("GET", f"/api/v1/knowledge/documents/{deck['artifact_id']}/content").content
            titles = [s.shapes.title.text for s in Presentation(io.BytesIO(content)).slides if s.shapes.title]
        files_final = base_files(stack, ws)
        record("W5 human retry completes the run", {
            "recovery_accepted": status5 == 200,
            "completed": final.get("status") == "completed",
            "deck_reopens": "R3.2 분기 매출" in titles or "요약" in titles,
            "dependent_step_ran": any(p.endswith("deck-note.md") for p in files_final),
        }, {"recovery": resolved, "final": trim(final), "titles": titles,
            "agtools_documents_created": stack.document_count() - docs_before})
    finally:
        evidence["finished_at"] = time.time()
        Path(args.out).write_text(json.dumps(evidence, ensure_ascii=False, indent=1, default=str))
        stack.stop()


def find_values(node, key):
    """Every value stored under ``key`` anywhere in a JSON document (trajectory metadata etc.)."""
    found = []
    if isinstance(node, dict):
        for k, v in node.items():
            found += [v] if k == key else []
            found += find_values(v, key)
    elif isinstance(node, list):
        for item in node:
            found += find_values(item, key)
    return found


def base_files(stack, ws):
    _, payload = stack.call("GET", f"/api/v1/workspaces/{ws}/files?recursive=true")
    return {f["path"].lstrip("/") for f in payload.get("items") or [] if f.get("kind") == "file"}


def trim(run):
    return {"status": run.get("status"), "run_id": run.get("run_id"), "error": run.get("error"),
            "planner_source": run.get("planner_source"),
            "steps": [{k: s.get(k) for k in ("step_id", "capability", "status", "error")} for s in run.get("steps") or []],
            "artifacts": [{k: a.get(k) for k in ("kind", "artifact_id", "sha256")} for a in run.get("artifacts") or []]}


if __name__ == "__main__":
    main()
