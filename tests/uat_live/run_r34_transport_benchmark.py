"""Capture synthetic outbound requests and isolate software cost from inference."""
from __future__ import annotations

import argparse
import asyncio
import copy
import gc
import hashlib
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

import httpx


MESSAGES = [
    {"role": "system", "content": "SYSTEM_SENTINEL"},
    {"role": "system", "content": "SKILL_WORKFLOW_SENTINEL"},
    {"role": "user", "content": "SUMMARY_MEMORY_RAG_SENTINEL"},
    {"role": "assistant", "content": None, "tool_calls": [
        {"id": "call1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "call1", "content": "TOOL_EVIDENCE_SENTINEL"},
    {"role": "user", "content": "CURRENT_REQUEST_SENTINEL"},
]


def digest(value):
    return hashlib.sha256(value).hexdigest()


def message_digest(messages):
    return digest(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode())


async def measure(workspace, state, repeats):
    gateway_path = workspace / "AGPilot0010"
    sys.path[:0] = [str(gateway_path), str(workspace / "CDXPilot0007")]
    import gateway
    import policy
    from provider_adapter.service import create_app

    captured = []

    def provider(request):
        payload = json.loads(request.content)
        captured.append({"body_sha256": digest(request.content), "messages_sha256": message_digest(payload["messages"]),
                         "messages_equal": payload["messages"] == MESSAGES})
        if payload.get("stream"):
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]})

    token = "synthetic-adapter-token"
    route_token = "synthetic-route-token-" + "x" * 32
    auth = {"Authorization": f"Bearer {token}"}
    route = "hd2ai-public"
    adapter = create_app(gateway_path, token=token, transport=httpx.MockTransport(provider))
    contract = copy.deepcopy(policy.DEFAULT)
    contract["routes"][route].update(engine="custom", model="capture", allowed_engines=["custom"],
                                     allowed_models=["custom/capture"], system_prompt_mode="passthrough",
                                     history_overflow="reject", reasoning_effort="off", context_tokens=8192,
                                     max_output_tokens=256)
    contract["custom_engines"] = [{"id": "capture", "name": "Synthetic Adapter", "model": "synthetic",
                                   "base_url": "https://adapter.example/v1", "key_ref": "capture"}]
    (state / "policy.json").write_text(json.dumps(contract), encoding="utf-8")
    (state / "callers.json").write_text(json.dumps({route: route_token}), encoding="utf-8")
    (state / "custom-keys.json").write_text(json.dumps({"capture": token}), encoding="utf-8")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=adapter), base_url="http://testserver") as direct:
        config = await direct.post("/connection", headers=auth, json={
            "base_url": "https://integrate.api.nvidia.com/v1", "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "api_key": "synthetic-key", "allow_external": True, "tools": True, "thinking_param_style": "reasoning_effort",
        })
        config.raise_for_status()

        async def forward(request):
            response = await direct.post(request.url.path, content=request.content,
                headers={"Authorization": request.headers["authorization"], "Content-Type": "application/json"})
            return httpx.Response(response.status_code, content=response.content, headers=response.headers)

        app = gateway.create_app(state / "policy.json", callers=state / "callers.json", transport=httpx.MockTransport(forward))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as routed:
            targets = (("adapter_only", direct, "/v1/chat/completions", auth),
                       ("gateway_plus_adapter", routed, f"/internal/{route}/chat/completions", {"Authorization": f"Bearer {route_token}"}))
            rows = []
            overhead = {}
            for stream in (False, True):
                body = {"messages": MESSAGES, "stream": stream, "max_tokens": 128, "temperature": 0.2}
                differences = []
                for pair in range(repeats + 1):
                    timings = {}
                    for name, client, path, headers in (targets if pair % 2 == 0 else reversed(targets)):
                        count = len(captured)
                        started = time.perf_counter()
                        response = await client.post(path, headers=headers, json=body)
                        elapsed = round((time.perf_counter() - started) * 1000, 3)
                        if response.is_error:
                            raise RuntimeError(f"{name} returned {response.status_code}: {response.text}")
                        if stream and "[DONE]" not in response.text:
                            raise RuntimeError("Synthetic stream terminated without [DONE]")
                        if len(captured) != count + 1 or not captured[-1]["messages_equal"]:
                            raise RuntimeError("Final synthetic request changed or duplicated the message sequence")
                        if pair:
                            timings[name] = elapsed
                            rows.append({"path": name, "stream": stream, "pair": pair, "ms": elapsed, **captured[-1]})
                    if pair:
                        differences.append(timings["gateway_plus_adapter"] - timings["adapter_only"])
                overhead[str(stream).lower()] = round(statistics.median(differences), 3)
    return {"transport": "in-process ASGI and mocked NVIDIA HTTP, zero provider inference", "messages_sha256": message_digest(MESSAGES),
            "samples": rows, "median_paired_overhead_ms": overhead}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="r34-transport-") as directory:
        report = asyncio.run(measure(args.workspace.resolve(), Path(directory), 21))
        # Gateway's short-lived sqlite3 context managers are finalized before Windows unlinks the DB.
        gc.collect()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
