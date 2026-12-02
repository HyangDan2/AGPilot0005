"""WO-UAT-01 live UAT on the Pi with a real model (QA Gateway route), as the QA account.

Not collected by pytest. Starts candidate AGCore + AGTools from this checkout on free localhost
ports with state under ``--state`` (never /var/lib/hd2lab-*), talks to the QA Gateway route over
its unix socket (AGTools vision through a localhost TCP bridge), drives the UAT conversations
through AGCore's REST API with trusted-proxy headers, and writes transcripts + tool traces as
JSON evidence. Checks are recorded per scenario; model wording is not asserted.

    sudo -u hd2ai-beta-qa .venv/bin/python tests/uat_live/run_pi_uat.py \
        --agtools ../AGPilot0006 --state /var/tmp/wo-int03-uat01/pi-uat \
        --gateway-socket /run/hd2lab-ai-gateway-qa/api.sock --gateway-route hd2ai-beta-qa \
        --gateway-token-file <qa token file> --out results/pi-uat.json
"""

from __future__ import annotations

import argparse
import io
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

AGCORE_ROOT = Path(__file__).resolve().parents[2]
OWNER, SERVICE, TENANT = "uat-owner", "hd2ai-beta", "default_tenant"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def tcp_to_unix_bridge(unix_path: str) -> int:
    """localhost TCP -> unix socket forwarder (AGTools vision speaks HTTP URLs only)."""
    port = free_port()
    server = socket.socket()
    server.bind(("127.0.0.1", port))
    server.listen(16)

    def pipe(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def serve():
        while True:
            client, _ = server.accept()
            upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            upstream.connect(unix_path)
            threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
            threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return port


class Stack:
    def __init__(self, args):
        self.args = args
        self.state = Path(args.state)
        if self.state.exists():
            shutil.rmtree(self.state)
        self.state.mkdir(parents=True)
        self.token = Path(args.gateway_token_file).read_text().strip()
        self.proxy_secret = "uat-" + secrets.token_hex(16)
        self.agtools_token = "uat-agtools-" + secrets.token_hex(16)
        self.ports = {"agcore": free_port(), "agtools": free_port()}
        self.bridge = tcp_to_unix_bridge(args.gateway_socket)
        self.procs = {}

    def agtools_env(self):
        cap = self.state / "vision_capability.json"
        cap.write_text(json.dumps({"available": True, "engine": "gateway", "model": self.args.vision_model,
                                   "capability_source": "gateway:qa-route", "ocr_fallback": False}))
        return {**os.environ, "PYTHONPATH": str(self.args.agtools),
                "HD2_DATA_DIR": str(self.state / "agtools"), "DOCUMENT_SERVICE_TOKEN": self.agtools_token,
                "KNOWLEDGE_VISION_CAPABILITY_FILE": str(cap),
                "KNOWLEDGE_VISION_GATEWAY_URL": f"http://127.0.0.1:{self.bridge}",
                "KNOWLEDGE_VISION_GATEWAY_ROUTE": self.args.gateway_route,
                "KNOWLEDGE_VISION_GATEWAY_TOKEN": self.token}

    def agcore_env(self):
        s = self.state / "agcore"
        s.mkdir(exist_ok=True)
        agtools = f"http://127.0.0.1:{self.ports['agtools']}/api/v1"
        return {**os.environ, "PYTHONPATH": str(AGCORE_ROOT), "AGCORE_ENV": "development",
                "AGCORE_ALLOW_MOCK_FALLBACK": "false",
                "AGCORE_GATEWAY_SOCKET": self.args.gateway_socket, "AGCORE_GATEWAY_ROUTE": self.args.gateway_route,
                "AGCORE_GATEWAY_TOKEN": self.token,
                # WO-R3.2: the runtime binds no service by default; the UAT stack declares its own.
                "AGCORE_TOOL_POLICY_SERVICE_BINDINGS": f"{SERVICE}=admin-full",
                "AGCORE_TRUSTED_PROXY_IPS": "127.0.0.1,::1", "AGCORE_TRUSTED_PROXY_SECRET": self.proxy_secret,
                "AGCORE_WORKSPACE_ENABLED": "true", "AGCORE_WORKSPACE_ALLOWED_SERVICES": SERVICE,
                "AGCORE_WORKSPACE_DB_PATH": str(s / "workspace.db"), "AGCORE_WORKSPACE_STORAGE_ROOT": str(s / "ws"),
                "AGCORE_WORKSPACE_ALLOWED_ROOTS": str(s / "roots"), "AGCORE_WORKSPACE_EMBEDDING_PROVIDER": "local_hash",
                "AGCORE_WORKSPACE_AGTOOLS_URL": agtools, "AGCORE_WORKSPACE_AGTOOLS_TOKEN": self.agtools_token,
                "AGCORE_WORKSPACE_WATCH_ENABLED": "false",
                "AGCORE_KNOWLEDGE_ENABLED": "true", "AGCORE_KNOWLEDGE_ALLOWED_SERVICES": SERVICE,
                "AGCORE_SESSION_ATTACHMENT_SERVICES": SERVICE,
                "AGCORE_AGTOOLS_ENABLED": "true", "AGCORE_AGTOOLS_URL": agtools,
                "AGCORE_AGTOOLS_TOKEN": self.agtools_token, "AGCORE_AGTOOLS_TENANT": TENANT,
                "AGCORE_TRAJECTORY_DB_PATH": str(s / "trajectory.db"), "AGCORE_ANALYSIS_DIR": str(s / "analysis"),
                "AGCORE_TOOL_POLICY_FILE": str(s / "tool_policy.json"),
                "AGCORE_RUNTIME_CONFIG_PATH": str(s / "runtime_config.json"),
                "AGCORE_CANVAS_DATA_DIR": str(s / "canvas"),
                "AGCORE_CONVERSATION_STATE_DB": str(s / "conversation_state.db"),
                # WO-R33: Library overlay, memory, learning and verification evidence stay in this stack
                "AGCORE_STATE_DIR": str(s)}

    def spawn(self, name):
        root, env = (self.args.agtools, self.agtools_env()) if name == "agtools" else (AGCORE_ROOT, self.agcore_env())
        log = open(self.state / f"{name}.log", "ab")
        self.procs[name] = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.ports[name]),
             "--log-level", "warning"], cwd=root, env=env, stdout=log, stderr=log)
        url = f"http://127.0.0.1:{self.ports[name]}" + ("/" if name == "agtools" else "/api/v1/health")
        for _ in range(120):
            try:
                urllib.request.urlopen(urllib.request.Request(url, headers=self.headers()), timeout=2)
                return
            except Exception:
                time.sleep(0.5)
        raise RuntimeError(f"{name} did not start; see {self.state / (name + '.log')}")

    def start(self):
        self.spawn("agtools")
        self.spawn("agcore")
        return self

    def restart(self, name):
        self.procs[name].send_signal(signal.SIGTERM)
        self.procs[name].wait(30)
        self.spawn(name)

    def stop(self):
        for proc in self.procs.values():
            proc.send_signal(signal.SIGTERM)
        for proc in self.procs.values():
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                proc.kill()

    def headers(self, ctype="application/json"):
        return {"X-HD2Lab-User": OWNER, "X-HD2Lab-Service": SERVICE, "X-HD2Lab-Tenant": TENANT,
                "X-HD2Lab-Role": "user", "X-Trusted-Proxy-Secret": self.proxy_secret, "Content-Type": ctype}

    def call(self, method, path, body=None, raw=None, ctype="application/json"):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(f"http://127.0.0.1:{self.ports['agcore']}{path}", data=data, method=method,
                                     headers=self.headers(ctype))
        try:
            with urllib.request.urlopen(req, timeout=300) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")


# ----------------------------------------------------------------------------- fixtures
def spec_pdf() -> bytes:
    import pymupdf as fitz

    doc = fitz.open()
    pages = [
        "표지: 제품 평가 보고서 (2026)",
        "목차: 1 안전성, 2 성능, 3 그림",
        "평가 항목 A 안전성. 누설 전류 기준 0.5mA 이하. 측정값 0.31mA로 적합. 절연 저항 120MΩ로 기준 100MΩ 충족. "
        * 3,
        "평가 항목 B 성능. 처리량 1,250건/분, 목표 1,000건/분 대비 125%. 지연 시간 p95 180ms. " * 3,
        "그림 1: 분기별 매출 막대그래프",
    ]
    for index, text in enumerate(pages):
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(50, 60, 545, 400), text, fontname="korea", fontsize=11)
        if index == 4:
            for i, height in enumerate((60, 110, 160, 90)):
                page.draw_rect(fitz.Rect(100 + i * 80, 650 - height, 150 + i * 80, 650), color=(0, 0, 0),
                               fill=(0.2, 0.4, 0.8))
                page.insert_text((105 + i * 80, 670), f"Q{i + 1}", fontsize=10)
    doc.set_page_labels([{"startpage": 0, "prefix": "", "style": "r", "firstpagenum": 1},
                         {"startpage": 2, "prefix": "", "style": "D", "firstpagenum": 1}])
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


HISTORY: dict = {}


def run_turn(stack, conversation, message, workspace_id=None, refs=None):
    # Same as the HD2AI client (hd2ai-shared/conversation.ts): the last 16 user/assistant messages.
    history = HISTORY.setdefault(conversation, [])
    body = {"agent_id": "general-agent", "message": message, "stream": False, "conversation_id": conversation,
            "session_id": conversation, "history": list(history[-16:]), "context_refs": refs or [],
            "options": {"reasoning_effort": "off"}}
    if workspace_id:
        body.update({"workspace_id": workspace_id, "bind_workspace": True})
    status, run = stack.call("POST", "/api/v1/agent/runs", body)
    if status >= 400:
        return {"status": "http_" + str(status), "error": run}
    run_id = run["run_id"]
    http_status = None
    for _ in range(600):
        http_status, run = stack.call("GET", f"/api/v1/agent/runs/{run_id}?conversation_id={urllib.parse.quote(conversation)}")
        if http_status == 200 and run.get("status") not in ("queued", "running", "planning", "verifying"):
            break
        time.sleep(1)
    history.extend([{"role": "user", "content": message}, {"role": "assistant", "content": run.get("answer") or ""}])
    return {"run_id": run_id, "http": http_status, "status": run.get("status"), "answer": run.get("answer"),
            "error": run.get("error") or (run.get("detail") if http_status != 200 else None),
            "traces": [{"tool": t["tool_name"], "args": t.get("arguments"), "status": t["status"],
                        "error": t.get("error_code")} for t in run.get("traces") or []]}


def resumes(args):
    """Continued from the saved position: a server cursor, or a page range after page 1."""
    args = args or {}
    if args.get("cursor"):
        return True
    first = str(args.get("page_range") or "").split(",")[0].split("-")[0].strip()
    return first.isdigit() and int(first) > 1


def tools(turn):
    return [t["tool"] for t in turn.get("traces", [])]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--agtools", type=Path, required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--gateway-socket", required=True)
    parser.add_argument("--gateway-route", required=True)
    parser.add_argument("--gateway-token-file", required=True)
    parser.add_argument("--vision-model", default="qa-route-model")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    for forbidden in ("/var/lib/hd2lab", "/run/hd2lab-ai-gateway/"):
        assert not args.state.startswith(forbidden), "state must not be a production path"

    stack = Stack(args).start()
    evidence = {"started_at": time.time(), "route": args.gateway_route, "scenarios": {}}

    def record(name, checks, turns):
        evidence["scenarios"][name] = {"pass": all(checks.values()), "checks": checks, "turns": turns}
        print(name, "PASS" if all(checks.values()) else "CHECK", json.dumps(checks, ensure_ascii=False), flush=True)

    try:
        status, ws = stack.call("POST", "/api/v1/workspaces", {"name": "uat"})
        workspace_id = ws["workspace_id"]
        pdf = spec_pdf()
        status, _ = stack.call("PUT", f"/api/v1/workspaces/{workspace_id}/file",
                               {"path": "spec.pdf", "content_base64": __import__("base64").b64encode(pdf).decode()})

        # UAT-01 / UAT-03: direct read of an (unindexed) PDF page
        t1 = run_turn(stack, "uat-c1", "워크스페이스의 spec.pdf 3페이지(물리 페이지)를 분석해 줘. 인쇄된 페이지 번호도 알려 줘.", workspace_id)
        reads = [t for t in t1["traces"] if t["tool"] == "workspace_read_file"]
        record("UAT-01/03 direct PDF read", {
            "completed": t1["status"] in ("completed", "partial"),
            "read_file_used": bool(reads),
            "page_3_requested": any("3" in str((r["args"] or {}).get("page_range", "")) or (r["args"] or {}).get("cursor") for r in reads),
            "no_repeated_search": tools(t1).count("workspace_retrieve") <= 1,
            "answer_cites_body": any(k in (t1.get("answer") or "") for k in ("0.31", "누설", "절연")),
        }, [t1])

        # UAT-02: continuation with "ㅇㅇ"
        t2a = run_turn(stack, "uat-c2", "spec.pdf를 1페이지부터 조금씩 읽으면서 요약해 줘. 한 번에 다 읽지 말고, 다음 부분을 계속할지 물어봐.", workspace_id)
        t2b = run_turn(stack, "uat-c2", "ㅇㅇ", workspace_id)
        record("UAT-02 multi-turn continuation", {
            "first_turn_read": "workspace_read_file" in tools(t2a),
            "yes_continues_reading": "workspace_read_file" in tools(t2b),
            "yes_reads_next_range": any(resumes(t["args"]) for t in t2b["traces"] if t["tool"] == "workspace_read_file"),
            "no_file_rediscovery": "workspace_find_files" not in tools(t2b),
        }, [t2a, t2b])

        # UAT-04: search then read
        t4 = run_turn(stack, "uat-c4", "spec.pdf에서 '평가 항목 B' 부분을 찾아서 그 섹션을 정독하고 수치를 정리해 줘.", workspace_id)
        record("UAT-04 search to read", {
            "searched": any(x in tools(t4) for x in ("workspace_retrieve", "workspace_search_text")),
            "read_after_search": "workspace_read_file" in tools(t4),
            "numbers_reported": any(k in (t4.get("answer") or "") for k in ("1,250", "1250", "180")),
        }, [t4])

        # UAT-05: figure on a page via vision
        t5 = run_turn(stack, "uat-c5", "spec.pdf 5페이지에 있는 그림을 직접 보고 무엇인지 설명해 줘.", workspace_id)
        views = [t for t in t5["traces"] if t["tool"] == "workspace_view_page"]
        record("UAT-05 PDF image analysis", {
            "vision_tool_used": bool(views),
            "vision_succeeded_or_reported_unavailable": any(v["status"] == "completed" or v["error"] == "vision_unavailable" for v in views),
        }, [t5])

        # UAT-07: file changes during the conversation -> stale reference
        stack.call("PUT", f"/api/v1/workspaces/{workspace_id}/file",
                   {"path": "spec.pdf", "content_base64": __import__("base64").b64encode(spec_pdf() + b"\n%edit").decode(),
                    "overwrite": True})
        t7 = run_turn(stack, "uat-c2", "계속", workspace_id)
        stale_read = [t for t in t7["traces"] if t["tool"] == "workspace_read_file"]
        record("UAT-07 reference invalidation", {
            "changed_file_reread": bool(stale_read),
            "old_cursor_not_reused_successfully": not any(
                (t["args"] or {}).get("cursor") and t["status"] == "completed" for t in stale_read),
            "turn_finished": t7["status"] in ("completed", "partial", "needs_input"),
        }, [t7])

        # UAT-09: server restart, continuity restored
        t9a = run_turn(stack, "uat-c9", "spec.pdf를 처음부터 조금만 읽고 다음을 계속할지 물어봐.", workspace_id)
        stack.restart("agcore")
        t9 = run_turn(stack, "uat-c9", "계속", workspace_id)
        record("UAT-09 restore after restart", {
            "continued_after_restart": "workspace_read_file" in tools(t9),
            "resumed_not_restarted": any(resumes(t["args"]) for t in t9["traces"] if t["tool"] == "workspace_read_file"),
        }, [t9a, t9])
    finally:
        evidence["finished_at"] = time.time()
        Path(args.out).write_text(json.dumps(evidence, ensure_ascii=False, indent=1))
        stack.stop()


if __name__ == "__main__":
    main()
