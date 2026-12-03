"""WO-R34 Stage A (FIX-02): does the route stream tool-call argument deltas? (one live call)

Sends one streamed chat completion with a single document tool and records, per SSE chunk, the
time and whether it carried content or tool-call argument text. Prints a summary only (no content).

    python tests/bench/r34_tool_delta_probe.py --gateway-socket <sock> --gateway-route <route> --gateway-token-file <f>
"""

from __future__ import annotations

import argparse
import http.client
import json
import socket
import time
from pathlib import Path

TOOL = {"type": "function", "function": {"name": "workspace_create_document", "description": "Create a markdown document.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                       "required": ["path", "content"]}}}


class UnixConn(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=300)
        self.path_ = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(300)
        self.sock.connect(self.path_)


def main():
    p = argparse.ArgumentParser()
    for f in ("--gateway-socket", "--gateway-route", "--gateway-token-file"):
        p.add_argument(f, required=True)
    a = p.parse_args()
    token = Path(a.gateway_token_file).read_text().strip()
    body = {"stream": True, "max_tokens": 1200, "reasoning_effort": "off", "tools": [TOOL], "tool_choice": "auto",
            "messages": [{"role": "user", "content": "workspace_create_document 도구로 notes/plan.md 파일을 만들어 줘. "
                          "주간 계획 문서: 제목, 목표 3개, 일정 표(5행), 위험 요소 3개."}]}
    conn = UnixConn(a.gateway_socket)
    t0 = time.perf_counter()
    conn.request("POST", f"/internal/{a.gateway_route}/chat/completions", json.dumps(body),
                 {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "text/event-stream"})
    r = conn.getresponse()
    stats = {"status": r.status, "content_type": r.getheader("content-type"), "chunks": 0, "content_chunks": 0,
             "tool_arg_chunks": 0, "tool_arg_chars": 0, "first_chunk_ms": None, "first_tool_arg_ms": None,
             "last_tool_arg_ms": None, "done_ms": None, "finish_reason": None}
    buf = b""
    while True:
        data = r.read1(65536) if hasattr(r, "read1") else r.read(4096)
        if not data:
            break
        buf += data
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            now = round((time.perf_counter() - t0) * 1000, 1)
            if payload == b"[DONE]":
                stats["done_ms"] = now
                continue
            try:
                chunk = json.loads(payload)
            except ValueError:
                continue
            stats["chunks"] += 1
            stats["first_chunk_ms"] = stats["first_chunk_ms"] or now
            choice = (chunk.get("choices") or [{}])[0]
            delta = choice.get("delta") or {}
            stats["finish_reason"] = choice.get("finish_reason") or stats["finish_reason"]
            if delta.get("content"):
                stats["content_chunks"] += 1
            for tc in delta.get("tool_calls") or []:
                args = (tc.get("function") or {}).get("arguments") or ""
                if args:
                    stats["tool_arg_chunks"] += 1
                    stats["tool_arg_chars"] += len(args)
                    stats["first_tool_arg_ms"] = stats["first_tool_arg_ms"] or now
                    stats["last_tool_arg_ms"] = now
    stats["done_ms"] = stats["done_ms"] or round((time.perf_counter() - t0) * 1000, 1)
    stats["streams_tool_arguments"] = stats["tool_arg_chunks"] > 3
    print(json.dumps(stats))


if __name__ == "__main__":
    main()
