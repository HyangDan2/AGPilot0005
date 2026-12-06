"""Desktop-only integration verification (NO Server Gateway, NO admin UI, NO auth.sock).

Boots:
    1. CDXPilot0007 Provider Adapter (loopback, memory-only BYOK, shared hd2-inference-engine)
    2. AGTools (AGPilot0006)
    3. Local AGCore (AGPilot0005, route="provider-adapter", bound directly to CDXPilot0007)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

import httpx

AGCORE_ROOT = Path(__file__).resolve().parents[2]
if str(AGCORE_ROOT) not in sys.path:
    sys.path.insert(0, str(AGCORE_ROOT))

from app.desktop.launcher import DesktopStackConfig, DesktopStackLauncher  # noqa: E402
from app.gateway.client import AIGatewayClient  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def run_desktop_integration(
    *,
    agtools_root: Path,
    adapter_root: Path,
    engine_root: Path,
    python_executable: str = sys.executable,
) -> Dict[str, Any]:
    calls_seen: List[Dict[str, Any]] = []

    class ToolProviderHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0)
            body = json.loads(raw or b"{}")
            calls_seen.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "messages": len(body.get("messages", [])),
                }
            )
            msgs = body.get("messages") or []
            has_tool = any(m.get("role") == "tool" for m in msgs)
            if not has_tool and body.get("tools"):
                tool_name = next(
                    (
                        t["function"]["name"]
                        for t in body["tools"]
                        if "datetime" in t["function"]["name"] or "calculate" in t["function"]["name"]
                    ),
                    body["tools"][0]["function"]["name"],
                )
                tool_args = json.dumps({"expression": "6 * 7"}) if "calculate" in tool_name else "{}"
                resp = {
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_desk_1",
                                        "type": "function",
                                        "function": {"name": tool_name, "arguments": tool_args},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32},
                }
            else:
                resp = {
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "DESKTOP_DIRECT_TOOL_CONTINUATION_OK",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 8, "total_tokens": 38},
                }
            data = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    fx_port = _free_port()
    fx_server = ThreadingHTTPServer(("127.0.0.1", fx_port), ToolProviderHandler)
    threading.Thread(target=fx_server.serve_forever, daemon=True).start()

    state_dir = Path(tempfile.mkdtemp(prefix="hd2-desktop-nogw-"))
    launcher = DesktopStackLauncher(
        DesktopStackConfig(
            state_dir=state_dir,
            python_executable=python_executable,
            agtools_root=agtools_root,
            agcore_root=AGCORE_ROOT,
            extra_pythonpath=(str(adapter_root), str(engine_root)),
        )
    )
    try:
        urls = launcher.start(timeout_seconds=30.0)
        hdr = {"Authorization": f"Bearer {launcher.adapter.token}"}
        assert httpx.get(urls["adapter_url"] + "/admin/ai-gateway/", trust_env=False).status_code == 404

        cfg = httpx.post(
            urls["adapter_url"] + "/connection",
            headers=hdr,
            trust_env=False,
            json={
                "base_url": f"http://127.0.0.1:{fx_port}/v1",
                "model": "fixture-desktop-model",
                "api_key": "sk-desktop-test",
                "tools": True,
                "context_tokens": 32768,
                "max_output_tokens": 4096,
            },
        )
        assert cfg.status_code == 200, cfg.text

        gw_client = AIGatewayClient(
            base_url=urls["adapter_url"],
            socket_path=str(state_dir / "no-gateway.sock"),
            token=launcher.adapter.token,
            route="provider-adapter",
            require_real=True,
        )
        status = asyncio.run(gw_client.get_route_status())
        assert status["ok"] and status["data"]["ready"] and status["data"]["context_tokens"] == 32768, status

        oversized = httpx.post(
            urls["adapter_url"] + "/internal/provider-adapter/chat/completions",
            headers=hdr,
            trust_env=False,
            json={"messages": [{"role": "user", "content": "A" * 120000}]},
        )
        assert oversized.status_code == 422, (oversized.status_code, oversized.text)

        run_headers = {
            "Content-Type": "application/json",
            "X-HD2Lab-User": "desk-user",
            "X-HD2Lab-Tenant": "desk-tenant",
            "X-HD2Lab-Service": "provider-adapter",
        }
        run_resp = httpx.post(
            urls["agcore_url"] + "/api/v1/agent/runs",
            headers=run_headers,
            trust_env=False,
            timeout=30.0,
            json={"message": "6 * 7 계산해줘", "service_id": "provider-adapter", "stream": False},
        )
        assert run_resp.status_code in (200, 202), (run_resp.status_code, run_resp.text)
        run_body = run_resp.json()
        run_id = run_body["run_id"]
        import time as _time
        deadline = _time.monotonic() + 25.0
        while run_body.get("status") in ("queued", "running") and _time.monotonic() < deadline:
            _time.sleep(0.15)
            poll = httpx.get(
                f"{urls['agcore_url']}/api/v1/agent/runs/{run_id}",
                headers=run_headers,
                trust_env=False,
                timeout=10.0,
            )
            assert poll.status_code == 200, (poll.status_code, poll.text)
            run_body = poll.json()
        assert run_body.get("status") == "completed", run_body
        answer_text = run_body.get("final_answer") or run_body.get("answer") or ""
        assert "DESKTOP_DIRECT_TOOL_CONTINUATION_OK" in answer_text, run_body
        assert len(calls_seen) >= 2, f"Expected tool call + continuation, saw {calls_seen}"

        return {
            "status": "PASS",
            "no_gateway_process": True,
            "admin_ui_404": True,
            "context_exceeded_422": True,
            "route_status_ready": True,
            "provider_calls": len(calls_seen),
            "agcore_run_status": run_body.get("status"),
            "urls": urls,
        }
    finally:
        launcher.stop()
        fx_server.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agtools", type=Path, required=True)
    parser.add_argument("--adapter", type=Path, required=True)
    parser.add_argument("--engine", type=Path, required=True)
    args = parser.parse_args()
    result = run_desktop_integration(
        agtools_root=args.agtools,
        adapter_root=args.adapter,
        engine_root=args.engine,
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
