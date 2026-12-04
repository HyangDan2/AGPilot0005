"""WO-R3.2 item 3: portable qualification of the three engines on any OS (Linux x86_64/ARM64,
macOS, Windows).

Starts the real AI Gateway, AGTools and AGCore as separate ``uvicorn`` processes on loopback TCP
(no Unix socket, no systemd, no HD2Lab path), each with its own state under ``--state``, and
drives them over HTTP only:

    python tests/portable/run_portable_qualification.py --agtools <AGPilot0006> \
        --gateway <AGPilot0010> --state <dir> --out <evidence.json>

The model provider is reached the BYOK way: the Gateway route uses a *custom engine* whose
OpenAI-compatible base URL and API key are supplied by the deployment, exactly as a Desktop user
registers their own provider key. With ``--provider-url/--provider-model/--provider-key-env`` that
is a real provider; without them a scripted OpenAI-compatible provider on loopback stands in and
records what reached it (path, bearer key, model), so the BYOK hop is proven, not assumed.

Checks are made on what the system did: process health, HTTP status, stored bytes re-opened with
python-docx/openpyxl/python-pptx, search results and locators, tool traces, and the requests the
provider received. Model wording is never asserted.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import os
import platform
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

AGCORE_ROOT = Path(__file__).resolve().parents[2]
ROUTE = SERVICE = "portable"
OWNER, TENANT = "portable-owner", "portable-tenant"
DIM = 64
WINDOWS = os.name == "nt"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def vector(text: str) -> List[float]:
    buckets = [0.0] * DIM
    for token in re.findall(r"[0-9A-Za-z가-힣]+", text.lower()):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        buckets[int.from_bytes(digest[:4], "big") % DIM] += 1.0 if digest[4] % 2 else -1.0
    norm = math.sqrt(sum(v * v for v in buckets)) or 1.0
    return [round(v / norm, 6) for v in buckets]


# --------------------------------------------------------------------------- scripted provider
class ScriptedProvider:
    """An OpenAI-compatible provider at the far end of the Gateway's BYOK hop.

    It plays a tool-using model: for the first call after a user message it asks for the tool the
    message names (the tool list is the one the Gateway forwarded), then answers from the tool
    result. Every request is recorded with its bearer key so the run can prove the Gateway used the
    deployment-supplied provider key.
    """

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key
        self.workspace_id = ""
        self.requests: List[Dict[str, Any]] = []
        self.server: Optional[ThreadingHTTPServer] = None

    # The plan: which tool, with which arguments, for a user request.
    def plan(self, text: str) -> Optional[tuple]:
        ws = self.workspace_id
        if "summary.docx" in text:
            return ("create_document", {"workspace_id": ws, "path": "reports/summary.docx", "blocks": [
                {"kind": "heading", "text": "Portable 요약 보고서", "level": 1},
                {"kind": "paragraph", "text": "처리량 1,250건/분, 지연 시간 p95 180ms."},
                {"kind": "table", "rows": [["항목", "값"], ["처리량", "1,250"]], "header_rows": 1}]})
        if "deck.pptx" in text:
            return ("create_document", {"workspace_id": ws, "path": "deck.pptx", "blocks": [
                {"kind": "heading", "text": "R3.2 개요", "level": 1},
                {"kind": "bullets", "bullets": ["공통 Upstream", "플랫폼 검증"]},
                {"kind": "heading", "text": "다음 단계", "level": 1}]})
        if "C5" in text:
            return ("update_document", {"workspace_id": ws, "path": "sales.xlsx", "output_path": "sales-v2.xlsx",
                                        "operations": [{"op": "set_cell", "sheet": "분기매출", "cell": "C5", "value": 200}]})
        if "scan.pdf" in text:
            return ("read_file", {"workspace_id": ws, "path": "scan.pdf", "page_range": "2"})
        if "찾아" in text:
            return ("search_text", {"workspace_id": ws, "query": "처리량"})
        return None

    @staticmethod
    def _last_user_turn(messages: List[Dict[str, Any]]) -> tuple:
        for index in range(len(messages) - 1, -1, -1):
            if messages[index].get("role") == "user":
                content = messages[index].get("content")
                if isinstance(content, list):
                    content = " ".join(part.get("text", "") for part in content if isinstance(part, dict))
                return str(content or ""), messages[index + 1:]
        return "", []

    def reply(self, body: Dict[str, Any]) -> Dict[str, Any]:
        messages = body.get("messages") or []
        text, after = self._last_user_turn(messages)
        tool_results = [m for m in after if m.get("role") == "tool"]
        tools = [t.get("function", {}).get("name", "") for t in body.get("tools") or []]
        planned = self.plan(text)
        if planned and not tool_results and tools:
            suffix, arguments = planned
            name = next((n for n in tools if n.endswith(suffix)), None)
            if name:
                return {"tool_calls": [{"id": "call_" + secrets.token_hex(4), "type": "function",
                                        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}]}
        if tool_results:
            result = str(tool_results[-1].get("content") or "")
            saved = '"saved": true' in result or '"saved":true' in result
            try:  # quote the text a read returned rather than the envelope around it
                text_field = (json.loads(result).get("result") or {}).get("text")
                result = text_field if isinstance(text_field, str) and text_field.strip() else result
            except (ValueError, AttributeError):
                pass
            return {"content": ("요청한 작업을 완료했고 저장을 확인했습니다. " if saved else "도구 결과입니다. ") + result[:300]}
        return {"content": "PORTABLE_MODEL_ANSWER"}

    def start(self) -> "ScriptedProvider":
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                return

            def _json(self, status: int, payload: Dict[str, Any]) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                self._json(200, {"data": [{"id": "portable-chat"}, {"id": "portable-embed"}]})

            def do_POST(self):  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("content-length") or 0) or 0)
                body = json.loads(raw or b"{}")
                key = (self.headers.get("authorization") or "").removeprefix("Bearer ").strip()
                provider.requests.append({"path": self.path, "key_ok": key == provider.api_key, "model": body.get("model"),
                                          "tools": len(body.get("tools") or [])})
                if key != provider.api_key:
                    self._json(401, {"error": {"code": "invalid_api_key"}})
                    return
                if self.path.endswith("/embeddings"):
                    texts = body.get("input")
                    texts = [texts] if isinstance(texts, str) else (texts or [])
                    self._json(200, {"object": "list", "model": body.get("model"), "data": [
                        {"object": "embedding", "index": i, "embedding": vector(str(t))} for i, t in enumerate(texts)]})
                    return
                if not self.path.endswith("/chat/completions"):
                    self._json(404, {"error": {"code": "not_found"}})
                    return
                message = provider.reply(body)
                finish = "tool_calls" if message.get("tool_calls") else "stop"
                if not body.get("stream"):
                    self._json(200, {"id": "chatcmpl-portable", "object": "chat.completion", "model": body.get("model"),
                                     "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": finish}],
                                     "usage": {"prompt_tokens": 64, "completion_tokens": 16, "total_tokens": 80}})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if message.get("tool_calls"):
                    calls = [{"index": i, **c} for i, c in enumerate(message["tool_calls"])]
                    deltas = [{"role": "assistant", "tool_calls": calls}]
                else:
                    content = message.get("content") or ""
                    half = max(1, len(content) // 2)
                    deltas = [{"role": "assistant", "content": content[:half]}, {"content": content[half:]}]
                for delta in deltas:
                    chunk = {"id": "chatcmpl-portable", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
                    self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.write(f'data: {{"choices":[{{"index":0,"delta":{{}},"finish_reason":"{finish}"}}]}}\n\n'.encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()


# --------------------------------------------------------------------------- the three engines
class Stack:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.state = Path(args.state).resolve()
        self.state.mkdir(parents=True, exist_ok=True)
        self.provider_key = os.environ.get(args.provider_key_env, "") if args.provider_url else "byok-" + secrets.token_hex(16)
        self.provider = None if args.provider_url else ScriptedProvider(self.provider_key).start()
        self.provider_url = args.provider_url or self.provider.base_url
        self.chat_model = args.provider_model or "portable-chat"
        self.embed_model = args.provider_embed_model or "portable-embed"
        self.route_token = "route-" + secrets.token_hex(24)
        self.proxy_secret = "proxy-" + secrets.token_hex(16)
        self.agtools_token = "agtools-" + secrets.token_hex(16)
        self.ports = {name: free_port() for name in ("gateway", "agtools", "agcore")}
        self.procs: Dict[str, subprocess.Popen] = {}
        self.specs: Dict[str, tuple] = {}

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.ports[name]}"

    # -- Gateway: one BYOK route, policy migrated by the Gateway's own code -------------------
    def gateway_env(self) -> Dict[str, str]:
        root = self.state / "gateway"
        root.mkdir(exist_ok=True)
        route = {
            "engine": "custom", "model": "byokchat", "enabled": True, "context_tokens": 32768, "max_output_tokens": 4096,
            "version": 1, "persona": "", "temperature": 0.2, "reasoning_effort": "off", "display_name": "Portable",
            "allowed_engines": ["custom"], "allowed_models": ["*"], "history_overflow": "reject",
            "system_prompt_mode": "passthrough", "allow_task_instructions": True, "no_think_suffix": "",
            "thinking_param_style": "none", "fallback_models": [], "fallback_on": ["503", "connect_error", "timeout", "429", "502"],
        }
        legacy = {"schema": 3, "revision": 1, "local_models": ["qwen3:4b-instruct"], "routes": {ROUTE: route},
                  "custom_engines": [
                      {"id": "byokchat", "name": "BYOK chat", "base_url": self.provider_url, "model": self.chat_model, "key_ref": "byok"},
                      {"id": "byokembed", "name": "BYOK embeddings", "base_url": self.provider_url, "model": self.embed_model, "key_ref": "byok"}],
                  "limits": {"concurrency": 4, "timeout_seconds": 120, "keep_alive": "5m"}}
        caps = {"custom/byokchat": {"enabled": True, "text": True, "image": True, "tools": True, "reasoning": False, "embedding": False},
                "custom/byokembed": {"enabled": True, "text": False, "image": False, "tools": False, "reasoning": False, "embedding": True}}
        (root / "legacy.json").write_text(json.dumps(legacy), encoding="utf-8")
        code = ("import json, policy, profile_migration, sys\n"
                "legacy = policy.validate(json.load(open(sys.argv[1], encoding='utf-8')))\n"
                "out = profile_migration.migrate_policy(legacy)\n"
                "out['model_capabilities'] = json.loads(sys.argv[3])\n"
                "json.dump(out, open(sys.argv[2], 'w', encoding='utf-8'), ensure_ascii=False)\n")
        done = subprocess.run([sys.executable, "-c", code, str(root / "legacy.json"), str(root / "policy.json"), json.dumps(caps)],
                              cwd=self.args.gateway, capture_output=True, text=True)
        if done.returncode:
            raise RuntimeError("gateway policy migration failed: " + done.stderr[-1500:])
        (root / "callers.json").write_text(json.dumps({ROUTE: self.route_token}), encoding="utf-8")
        # The user's provider key, stored where a BYOK key lives: the Gateway's private key store.
        (root / "custom-keys.json").write_text(json.dumps({"byok": self.provider_key}), encoding="utf-8")
        return {"PYTHONPATH": str(self.args.gateway), "GATEWAY_POLICY": str(root / "policy.json"),
                "GATEWAY_PROFILE_STATE": str(root / "profile-state.json"), "GATEWAY_CALLERS": str(root / "callers.json"),
                "GATEWAY_DYNAMIC_KEYS": str(root / "custom-keys.json"), "GATEWAY_REGISTRY_TOKEN": "registry-" + secrets.token_hex(8)}  # no local engine: the BYOK route is the only model path

    def capability_file(self) -> Path:
        path = self.state / "capabilities.json"
        path.write_text(json.dumps({
            "schema": 1, "source": "gateway:model-capabilities", "policy_revision": 1, "available": True,
            "engine": "gateway", "model": "custom/byokchat", "embedding_models": ["custom/byokembed"],
            "vision": {"available": True, "models": ["custom/byokchat"], "selected": "custom/byokchat"},
            "selected": {"model": "custom/byokchat", "vision": True, "vision_state": "supported", "image_input": True},
            "models": [{"id": "custom/byokchat", "capabilities": ["text", "vision", "image", "tools"], "vision": True,
                        "embedding": False, "enabled": True},
                       {"id": "custom/byokembed", "capabilities": ["embedding"], "vision": False, "embedding": True, "enabled": True}],
            "ocr_fallback": False}), encoding="utf-8")
        return path

    def agtools_env(self) -> Dict[str, str]:
        data = self.state / "agtools"
        return {"PYTHONPATH": str(self.args.agtools), "APP_ENV": "development", "HD2_DATA_DIR": str(data),
                "HD2_KNOWLEDGE_DIR": str(data / "knowledge"), "DOCUMENT_SERVICE_TOKEN": self.agtools_token,
                "KNOWLEDGE_ENABLED": "true", "KNOWLEDGE_VISION_CAPABILITY_FILE": str(self.capability_file()),
                "KNOWLEDGE_VISION_GATEWAY_URL": self.url("gateway"), "KNOWLEDGE_VISION_GATEWAY_ROUTE": ROUTE,
                "KNOWLEDGE_VISION_GATEWAY_TOKEN": self.route_token,
                "KNOWLEDGE_OCR_ENABLED": "true" if self.args.ocr_languages else "false",
                "KNOWLEDGE_OCR_LANGUAGES": self.args.ocr_languages or "eng"}

    def agcore_env(self) -> Dict[str, str]:
        s = self.state / "agcore"
        agtools = self.url("agtools") + "/api/v1"
        gateway = self.url("gateway")
        return {"PYTHONPATH": str(AGCORE_ROOT), "AGCORE_ENV": "development", "AGCORE_ALLOW_MOCK_FALLBACK": "false",
                # One state root (WO-R3.1 WO-09) instead of a server path.
                "AGCORE_STATE_DIR": str(s),
                # HTTP transport to the Gateway: no Unix socket on any platform.
                "AGCORE_GATEWAY_URL": gateway, "AGCORE_GATEWAY_SOCKET": str(s / "no-socket"),
                "AGCORE_GATEWAY_ROUTE": ROUTE, "AGCORE_GATEWAY_TOKEN": self.route_token,
                # WO-R3.2: the deployment names its service and binds it to a tool profile.
                "AGCORE_TOOL_POLICY_SERVICE_BINDINGS": f"{SERVICE}=admin-full",
                "AGCORE_TRUSTED_PROXY_IPS": "127.0.0.1,::1", "AGCORE_TRUSTED_PROXY_SECRET": self.proxy_secret,
                "AGCORE_WORKSPACE_ENABLED": "true", "AGCORE_WORKSPACE_ALLOWED_SERVICES": SERVICE,
                "AGCORE_WORKSPACE_DB_PATH": str(s / "workspace.db"), "AGCORE_WORKSPACE_STORAGE_ROOT": str(s / "ws"),
                "AGCORE_WORKSPACE_ALLOWED_ROOTS": str(s / "roots"), "AGCORE_WORKSPACE_WATCH_ENABLED": "false",
                "AGCORE_WORKSPACE_EMBEDDING_PROVIDER": "gateway",
                "AGCORE_WORKSPACE_EMBEDDING_CAPABILITY_FILE": str(self.state / "capabilities.json"),
                "AGCORE_WORKSPACE_EMBEDDING_GATEWAY_URL": gateway, "AGCORE_WORKSPACE_EMBEDDING_GATEWAY_ROUTE": ROUTE,
                "AGCORE_WORKSPACE_EMBEDDING_GATEWAY_TOKEN": self.route_token, "AGCORE_WORKSPACE_EMBEDDING_DIMENSION": str(DIM),
                "AGCORE_WORKSPACE_AGTOOLS_URL": agtools, "AGCORE_WORKSPACE_AGTOOLS_TOKEN": self.agtools_token,
                "AGCORE_KNOWLEDGE_ENABLED": "true", "AGCORE_KNOWLEDGE_ALLOWED_SERVICES": SERVICE,
                "AGCORE_SESSION_ATTACHMENT_SERVICES": SERVICE,
                "AGCORE_AGTOOLS_ENABLED": "true", "AGCORE_AGTOOLS_URL": agtools, "AGCORE_AGTOOLS_TOKEN": self.agtools_token,
                "AGCORE_AGTOOLS_TENANT": TENANT, "AGCORE_CANVAS_DATA_DIR": str(s / "canvas"),
                "AGCORE_TRAJECTORY_DB_PATH": str(s / "trajectory.db"), "AGCORE_ANALYSIS_DIR": str(s / "analysis"),
                "AGCORE_TOOL_POLICY_FILE": str(s / "tool_policy.json"), "AGCORE_RUNTIME_CONFIG_PATH": str(s / "runtime_config.json"),
                "AGCORE_CONVERSATION_STATE_DB": str(s / "conversation_state.db"),
                "AGCORE_OCR_AVAILABLE": "true" if self.args.ocr_languages else "false"}

    def spawn(self, name: str) -> float:
        cwd, env, app, health = {
            "gateway": (self.args.gateway, self.gateway_env(), ["gateway:create_app", "--factory"], "/health"),
            "agtools": (self.args.agtools, self.agtools_env(), ["app.main:app"], "/"),
            "agcore": (AGCORE_ROOT, self.agcore_env(), ["app.main:app"], "/api/v1/health"),
        }[name]
        (self.state / name).mkdir(exist_ok=True)
        full_env = {**os.environ, **env, "PYTHONUTF8": "1"}
        log = open(self.state / f"{name}.log", "ab")
        kwargs: Dict[str, Any] = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}
        started = time.time()
        self.procs[name] = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", *app, "--host", "127.0.0.1", "--port", str(self.ports[name]), "--log-level", "warning"],
            cwd=str(cwd), env=full_env, stdout=log, stderr=subprocess.STDOUT, **kwargs)
        deadline = time.time() + 180
        last = ""
        while time.time() < deadline:
            if self.procs[name].poll() is not None:
                raise RuntimeError(f"{name} exited {self.procs[name].returncode}:\n{self.tail(name)}")
            try:
                if httpx.get(self.url(name) + health, headers=self.headers(), timeout=3, trust_env=False).status_code < 500:
                    return round(time.time() - started, 2)
            except httpx.HTTPError as exc:
                last = type(exc).__name__
            time.sleep(0.5)
        raise RuntimeError(f"{name} not ready ({last}):\n{self.tail(name)}")

    def tail(self, name: str, lines: int = 40) -> str:
        path = self.state / f"{name}.log"
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]) if path.exists() else ""

    def stop_one(self, name: str) -> None:
        proc = self.procs.get(name)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                proc.kill()

    def stop(self) -> None:
        for name in ("agcore", "agtools", "gateway"):
            self.stop_one(name)
        if self.provider:
            self.provider.stop()

    def headers(self) -> Dict[str, str]:
        return {"X-HD2Lab-User": OWNER, "X-HD2Lab-Service": SERVICE, "X-HD2Lab-Tenant": TENANT, "X-HD2Lab-Role": "user",
                "X-Trusted-Proxy-Secret": self.proxy_secret}

    def call(self, method: str, path: str, body: Any = None, timeout: float = 300) -> tuple:
        response = httpx.request(method, self.url("agcore") + path, json=body, headers=self.headers(), timeout=timeout, trust_env=False)
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, {"raw": response.content[:200].decode("utf-8", "replace")}

    def content(self, ws: str, file_id: str) -> bytes:
        return httpx.get(f"{self.url('agcore')}/api/v1/workspaces/{ws}/files/{file_id}/content", headers=self.headers(),
                         timeout=120, trust_env=False).content


# --------------------------------------------------------------------------- fixtures
def spec_pdf(throughput: str = "1,250") -> bytes:
    import pymupdf as fitz

    doc = fitz.open()
    for text in ("표지: 제품 평가 보고서 (2026)", "목차: 1 안전성, 2 성능",
                 "평가 항목 A 안전성. 누설 전류 측정값 0.31mA로 적합. " * 3,
                 f"평가 항목 B 성능. 처리량 {throughput}건/분, 목표 1,000건/분. 지연 시간 p95 180ms. " * 3):
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(50, 60, 545, 400), text, fontname="korea", fontsize=11)
    return doc.tobytes()


def scanned_pdf() -> bytes:
    """A synthetic scan: page 2 is an image only (200 dpi, rotated, blurred), no text layer."""
    import pymupdf as fitz
    from PIL import Image, ImageFilter

    out = fitz.open()
    out.new_page().insert_textbox(fitz.Rect(60, 80, 540, 300), "Cover page with a text layer.", fontsize=12)
    src = fitz.open()
    page = src.new_page()
    page.insert_textbox(fitz.Rect(60, 80, 540, 500), "평가 항목 B 성능\n스캔 처리량은 분당 2,480건입니다.\nScanned throughput 2,480 per minute.",
                        fontname="korea", fontsize=16)
    image = Image.open(io.BytesIO(page.get_pixmap(dpi=200).tobytes("png"))).convert("L")
    image = image.rotate(0.6, fillcolor=255).filter(ImageFilter.GaussianBlur(0.6))
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=75)  # scanners produce JPEG pages
    target = out.new_page()
    target.insert_image(target.rect, stream=buf.getvalue())
    return out.tobytes()


def sales_xlsx() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "분기매출"
    ws.append(["분기", "매출", "목표", "달성률"])
    for r, row in enumerate((["Q1", 120, 100], ["Q2", 220, 200], ["Q3", 320, 300], ["Q4", 180, 250]), start=2):
        ws.append([*row, f"=B{r}/C{r}"])
    ws["F5"] = "Q4 목표 미달"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def memo_docx() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_heading("운영 메모", 1)
    doc.add_paragraph("Release candidate keeps latency p95 under 200ms on every platform.")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# --------------------------------------------------------------------------- scenarios
def run_turn(stack: Stack, conversation: str, message: str, ws: str) -> Dict[str, Any]:
    body = {"agent_id": "general-agent", "message": message, "stream": False, "conversation_id": conversation,
            "session_id": conversation, "history": [], "workspace_id": ws, "bind_workspace": True,
            "options": {"reasoning_effort": "off"}}
    status, run = stack.call("POST", "/api/v1/agent/runs", body)
    if status >= 400:
        return {"status": f"http_{status}", "error": run, "traces": []}
    run_id = run["run_id"]
    for _ in range(300):
        status, run = stack.call("GET", f"/api/v1/agent/runs/{run_id}?conversation_id={urllib.parse.quote(conversation)}")
        if status == 200 and run.get("status") not in ("queued", "running", "planning", "verifying"):
            break
        time.sleep(1)
    return {"run_id": run_id, "status": run.get("status"), "answer": (run.get("answer") or "")[:400], "error": run.get("error"),
            "partial_reasons": run.get("partial_reasons"),
            "traces": [{"tool": t["tool_name"], "status": t["status"], "error": t.get("error_code")} for t in run.get("traces") or []]}


def files(stack: Stack, ws: str) -> Dict[str, Dict[str, Any]]:
    _, payload = stack.call("GET", f"/api/v1/workspaces/{ws}/files?recursive=true")
    items = payload.get("items") or payload.get("files") or []
    return {f["path"].lstrip("/"): f for f in items if isinstance(f, dict) and f.get("kind") == "file"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agtools", type=Path, required=True)
    parser.add_argument("--gateway", type=Path, required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--provider-url", default="", help="real OpenAI-compatible base URL (BYOK); default: scripted")
    parser.add_argument("--provider-model", default="")
    parser.add_argument("--provider-embed-model", default="")
    parser.add_argument("--provider-key-env", default="PORTABLE_PROVIDER_KEY", help="env var holding the BYOK key")
    parser.add_argument("--ocr-languages", default="", help="enable OCR (tesseract) with these languages, e.g. kor+eng")
    args = parser.parse_args()
    for forbidden in ("/var/lib/hd2lab", "/run/hd2lab", "/etc/hd2lab"):
        assert not str(Path(args.state).resolve()).startswith(forbidden), "state must not be a production path"

    evidence: Dict[str, Any] = {
        "platform": {"system": platform.system(), "release": platform.release(), "machine": platform.machine(),
                     "python": platform.python_version(), "implementation": platform.python_implementation()},
        "provider": "real" if args.provider_url else "scripted-openai-compatible",
        "scenarios": {}, "started_at": time.time()}
    failures: List[str] = []

    def record(name: str, checks: Dict[str, bool], detail: Any = None) -> None:
        ok = all(checks.values())
        evidence["scenarios"][name] = {"pass": ok, "checks": checks, "detail": detail}
        if not ok:
            failures.append(name)
        print(("PASS " if ok else "FAIL ") + name, json.dumps(checks, ensure_ascii=False), flush=True)

    stack = Stack(args)
    try:
        # P1 independent boot: each engine starts and answers on its own before the next exists.
        boot = {"gateway": stack.spawn("gateway")}
        gw_alone = httpx.get(stack.url("gateway") + "/health", timeout=5, trust_env=False).status_code
        boot["agtools"] = stack.spawn("agtools")
        agtools_caps = httpx.get(stack.url("agtools") + "/api/v1/r3/office/capabilities", timeout=10, trust_env=False,
                                 headers={"Authorization": f"Bearer {stack.agtools_token}", "X-Owner-Id": OWNER,
                                          "X-Tenant-Id": TENANT, "X-Access-Scope": "read_write"})
        agtools_anon = httpx.get(stack.url("agtools") + "/api/v1/r3/office/capabilities", timeout=10, trust_env=False).status_code
        boot["agcore"] = stack.spawn("agcore")
        health_status, health = stack.call("GET", "/api/v1/health")
        record("P1 independent boot", {
            "gateway_health": gw_alone == 200,
            "agtools_office_capabilities": agtools_caps.status_code == 200,
            "agtools_rejects_missing_token": agtools_anon in (401, 403),
            "agcore_health": health_status == 200,
        }, {"seconds_to_ready": boot, "agcore_health": health})

        # P2 HTTP transport + BYOK: route token enforced, provider key used by the Gateway.
        limits = httpx.get(f"{stack.url('gateway')}/internal/{ROUTE}/limits", timeout=10, trust_env=False,
                           headers={"Authorization": f"Bearer {stack.route_token}"})
        no_token = httpx.get(f"{stack.url('gateway')}/internal/{ROUTE}/limits", timeout=10, trust_env=False).status_code
        chat = httpx.post(f"{stack.url('gateway')}/internal/{ROUTE}/chat/completions", timeout=60, trust_env=False,
                          headers={"Authorization": f"Bearer {stack.route_token}"},
                          json={"model": ROUTE, "messages": [{"role": "user", "content": "ping"}], "stream": False})
        checks = {"route_limits_with_token": limits.status_code == 200, "route_rejects_missing_token": no_token in (401, 403),
                  "chat_through_gateway": chat.status_code == 200 and bool(chat.json().get("choices"))}
        if stack.provider:
            reached = [r for r in stack.provider.requests if r["path"].endswith("/chat/completions")]
            checks["provider_got_byok_key"] = bool(reached) and all(r["key_ok"] for r in reached)
            checks["provider_got_byok_model"] = bool(reached) and reached[-1]["model"] == stack.chat_model
        record("P2 HTTP transport and BYOK provider", checks, {"limits": limits.json() if limits.status_code == 200 else limits.status_code})

        # P3 Workspace: create, upload four formats, list, byte-exact content.
        _, ws_obj = stack.call("POST", "/api/v1/workspaces", {"name": "portable"})
        ws = ws_obj.get("workspace_id", "")
        if stack.provider:
            stack.provider.workspace_id = ws
        uploads = {"spec.pdf": spec_pdf(), "sales.xlsx": sales_xlsx(), "memo.docx": memo_docx(),
                   "notes/한글 메모.md": "# 노트\n\nThroughput target is 1,000 requests per minute.\n".encode("utf-8")}
        put = {p: stack.call("PUT", f"/api/v1/workspaces/{ws}/file", {"path": p, "content_base64": base64.b64encode(d).decode()})[0]
               for p, d in uploads.items()}
        listed = files(stack, ws)
        same = {p: listed.get(p) is not None and stack.content(ws, listed[p]["file_id"]) == d for p, d in uploads.items()}
        record("P3 workspace files", {"workspace_created": bool(ws), "uploads_accepted": all(s < 300 for s in put.values()),
                                      "all_listed": set(uploads) <= set(listed), "bytes_round_trip": all(same.values())},
               {"put": put, "same": same, "listed": sorted(listed)})

        # P4 RAG: index every format, keyword / vector / hybrid with locators.
        deadline = time.time() + 240
        summary: Dict[str, Any] = {}
        while time.time() < deadline:
            _, summary = stack.call("GET", f"/api/v1/workspaces/{ws}/index/status")
            if not summary.get("pending") and not summary.get("indexing"):
                break
            time.sleep(2)
        listed = files(stack, ws)
        caps = {p: (f.get("capabilities") or {}) for p, f in listed.items()}
        runs: Dict[str, Any] = {}
        for q in ("처리량", "Throughput target", "Q4 목표 미달", "latency p95"):
            for mode in ("keyword", "vector", "hybrid"):
                _, payload = stack.call("GET", f"/api/v1/workspaces/{ws}/search?q={urllib.parse.quote(q)}&mode={mode}&top_k=5")
                results = payload.get("results") or []
                runs[f"{mode}:{q}"] = {"top": ({"file": results[0].get("file_name"), "page": results[0].get("page_number"),
                                                "section": results[0].get("section")} if results else None),
                                       "mode_effective": payload.get("mode_effective"), "degraded": payload.get("degraded")}
        top = lambda key: runs[key]["top"] or {}
        embed_calls = [r for r in (stack.provider.requests if stack.provider else []) if r["path"].endswith("/embeddings")]
        rag = {
            "all_text_indexed": all(c.get("text_index") == "ready" for c in caps.values()) and not summary.get("failed"),
            "vector_index_ready": all(c.get("vector_index") == "ready" for c in caps.values()),
            "keyword_pdf_page4": top("keyword:처리량").get("file") == "spec.pdf" and top("keyword:처리량").get("page") == 4,
            "hybrid_pdf_page4": top("hybrid:처리량").get("file") == "spec.pdf" and top("hybrid:처리량").get("page") == 4,
            "vector_not_degraded": runs["vector:처리량"]["mode_effective"] == "vector" and not runs["vector:처리량"]["degraded"],
            "keyword_unicode_path_md": top("keyword:Throughput target").get("file") == "한글 메모.md",
            "hybrid_xlsx_sheet_locator": top("hybrid:Q4 목표 미달").get("file") == "sales.xlsx"
            and top("hybrid:Q4 목표 미달").get("section") == "분기매출",
            "keyword_docx": top("keyword:latency p95").get("file") == "memo.docx",
        }
        if stack.provider:
            rag["embeddings_via_gateway_byok"] = bool(embed_calls) and all(r["key_ok"] for r in embed_calls)
        record("P4 RAG keyword/vector/hybrid", rag, {"summary": summary, "capabilities": caps, "runs": runs})

        # P5 agent runs over the BYOK route: tools execute, Office artifacts verified independently.
        if stack.provider:
            t_search = run_turn(stack, "p5-search", "워크스페이스에서 처리량을 찾아 줘", ws)
            t_docx = run_turn(stack, "p5-docx", "핵심 수치로 reports/summary.docx 보고서를 만들어 줘", ws)
            t_pptx = run_turn(stack, "p5-pptx", "발표 자료 deck.pptx를 만들어 줘", ws)
            original = stack.content(ws, listed["sales.xlsx"]["file_id"])
            t_xlsx = run_turn(stack, "p5-xlsx", "sales.xlsx의 C5를 200으로 바꿔 sales-v2.xlsx로 저장해 줘", ws)
            listed = files(stack, ws)
            office: Dict[str, bool] = {
                "search_run_completed": t_search["status"] == "completed"
                and any(t["tool"] == "workspace_search_text" and t["status"] == "completed" for t in t_search["traces"]),
            }
            if "reports/summary.docx" in listed:
                from docx import Document

                d = Document(io.BytesIO(stack.content(ws, listed["reports/summary.docx"]["file_id"])))
                office["docx_reopens"] = any("1,250" in p.text for p in d.paragraphs) and len(d.tables) == 1
            else:
                office["docx_reopens"] = False
            if "deck.pptx" in listed:
                from pptx import Presentation

                prs = Presentation(io.BytesIO(stack.content(ws, listed["deck.pptx"]["file_id"])))
                office["pptx_two_slides"] = [s.shapes.title.text for s in prs.slides if s.shapes.title] == ["R3.2 개요", "다음 단계"]
            else:
                office["pptx_two_slides"] = False
            if "sales-v2.xlsx" in listed:
                from openpyxl import load_workbook

                sheet = load_workbook(io.BytesIO(stack.content(ws, listed["sales-v2.xlsx"]["file_id"])))["분기매출"]
                office["xlsx_c5_200_formula_kept"] = sheet["C5"].value == 200 and sheet["D5"].value == "=B5/C5" and sheet["F5"].value == "Q4 목표 미달"
            else:
                office["xlsx_c5_200_formula_kept"] = False
            office["xlsx_original_unchanged"] = stack.content(ws, listed["sales.xlsx"]["file_id"]) == original
            office["runs_completed"] = all(t["status"] == "completed" for t in (t_docx, t_pptx, t_xlsx))
            office["no_unverified_save_claim"] = all("unverified_save_claim" not in json.dumps(t.get("partial_reasons") or {})
                                                     for t in (t_docx, t_pptx, t_xlsx))
            record("P5 agent tools and Office artifacts over BYOK", office,
                   {"search": t_search, "docx": t_docx, "pptx": t_pptx, "xlsx": t_xlsx})

        # P7 OCR: a scanned PDF is indexed from OCR text, found with its page, read by the agent.
        if args.ocr_languages:
            scan_bytes = scanned_pdf()
            put_status, _ = stack.call("PUT", f"/api/v1/workspaces/{ws}/file", {"path": "scan.pdf", "content_base64": base64.b64encode(scan_bytes).decode()})
            deadline = time.time() + 300
            while time.time() < deadline:
                _, state = stack.call("GET", f"/api/v1/workspaces/{ws}/index/status")
                if not state.get("pending") and not state.get("indexing"):
                    break
                time.sleep(2)
            scan = files(stack, ws).get("scan.pdf") or {}
            _, found = stack.call("GET", f"/api/v1/workspaces/{ws}/search?q={urllib.parse.quote('2,480')}&mode=keyword&top_k=5")
            hit = (found.get("results") or [{}])[0]
            _, found_ko = stack.call("GET", f"/api/v1/workspaces/{ws}/search?q={urllib.parse.quote('스캔 처리량')}&mode=hybrid&top_k=5")
            hit_ko = (found_ko.get("results") or [{}])[0]
            ocr_checks = {
                "scan_uploaded": put_status < 300,
                "capability_ocr_available": (scan.get("capabilities") or {}).get("ocr") == "available",
                "scan_text_indexed": (scan.get("capabilities") or {}).get("text_index") == "ready",
                "keyword_hits_scanned_page_2": hit.get("file_name") == "scan.pdf" and hit.get("page_number") == 2,
                "hybrid_korean_hits_page_2": hit_ko.get("file_name") == "scan.pdf" and hit_ko.get("page_number") == 2,
            }
            if stack.provider:
                t_ocr = run_turn(stack, "p7-ocr", "scan.pdf 2페이지를 읽어 줘", ws)
                ocr_checks["agent_read_completed"] = any(t["tool"] == "workspace_read_file" and t["status"] == "completed" for t in t_ocr["traces"])
                ocr_checks["read_returns_ocr_text"] = "2,480" in (t_ocr.get("answer") or "")
            else:
                t_ocr = None
            record("P7 OCR scanned document", ocr_checks, {"file": scan, "keyword": hit, "hybrid_ko": hit_ko, "turn": t_ocr,
                                                         "languages": args.ocr_languages, "scan_bytes": len(scan_bytes)})

        # P6 restart: AGCore comes back on the same state and still serves the workspace.
        stack.stop_one("agcore")
        boot["agcore_restart"] = stack.spawn("agcore")
        after = files(stack, ws)
        record("P6 restart keeps state", {"workspace_survives_restart": set(uploads) <= set(after)}, {"files": sorted(after)})
    except Exception as exc:  # a crash is a failed qualification with the logs attached, not a traceback only
        failures.append("crash")
        evidence["crash"] = {"error": f"{type(exc).__name__}: {exc}"[:4000],
                             "logs": {name: stack.tail(name, 80) for name in ("gateway", "agtools", "agcore")}}
        print("CRASH", evidence["crash"]["error"], flush=True)
    finally:
        evidence["finished_at"] = time.time()
        evidence["failures"] = failures
        if stack.provider:
            evidence["provider_requests"] = {"chat": sum(r["path"].endswith("/chat/completions") for r in stack.provider.requests),
                                             "embeddings": sum(r["path"].endswith("/embeddings") for r in stack.provider.requests),
                                             "bad_key": sum(not r["key_ok"] for r in stack.provider.requests)}
        stack.stop()
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(evidence, ensure_ascii=False, indent=1), encoding="utf-8")
    print("RESULT", "PASS" if not failures else "FAIL " + ", ".join(failures), flush=True)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
