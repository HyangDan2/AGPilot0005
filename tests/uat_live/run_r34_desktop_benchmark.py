"""Bounded live performance and agent smoke against the existing Desktop testbench.

Export status and metrics only. The runner uses synthetic inputs and keeps both
upstream credentials and reasoning text out of the evidence. It never runs an
answer-quality benchmark or changes the active Gateway policy.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import random
import re
import statistics
import sys
import tempfile
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

MODEL_PROMPT = [
    {"role": "system", "content": "Start the answer with DESKTOP_ALPHA."},
    {"role": "system", "content": "End the answer with DESKTOP_OMEGA."},
    {"role": "user", "content": "Repeat the synthetic sentence 'The lamp is blue.' once, between the two requested markers."},
]
CALCULATOR_EXPRESSION = re.compile(r"\s*(?:37\s*\*\s*19|19\s*\*\s*37)\s*")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def loopback(url):
    parsed = urlsplit(url)
    if parsed.scheme != "http" or not ipaddress.ip_address(parsed.hostname).is_loopback:
        raise ValueError("The benchmark requires a loopback testbench")
    return url


def bearer(token):
    return {"Authorization": f"Bearer {token.strip()}"}


def milliseconds(start):
    return round((time.perf_counter() - start) * 1000, 2)


def contains_fact(answer, value):
    if not value:
        return False
    expected = re.escape(value.casefold())
    if value.isascii():
        boundary = "0-9" if value.isdecimal() else "a-z0-9"
        return bool(re.search(rf"(?<![{boundary}]){expected}(?![{boundary}])", answer.casefold()))
    return value.casefold() in answer.casefold()


def consume(client, url, headers, body, *, agent=False, witness=None):
    result = {"terminal": None, "answer_events": 0, "reasoning_events": 0, "model_calls": 0, "tools": []}
    answer = ""
    started = time.perf_counter()
    try:
        with client.stream("POST", url, headers=headers, json=body) as response:
            result["http"] = response.status_code
            if response.is_error:
                error = json.loads(response.read())
                detail = error.get("detail")
                result["error"] = error.get("code") or (detail if isinstance(detail, str) and detail.isidentifier() else "http_error")
                result["upstream_status"] = error.get("upstream_status")
                return result
            event = ""
            for line in response.iter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if raw == "[DONE]":
                    result["terminal"] = "completed"
                    break
                data = json.loads(raw)
                if agent:
                    if event == "model.started":
                        result["model_calls"] += 1
                    elif event == "tool.completed":
                        result["tools"].append({key: data.get(key) for key in ("tool_name", "status", "error_code", "is_error")})
                    elif event == "reasoning.delta":
                        result["reasoning_events"] += 1
                    elif event == "answer.delta" and data.get("delta"):
                        result.setdefault("ttft_ms", milliseconds(started))
                        result["answer_events"] += 1
                        answer += data["delta"]
                    elif event in ("run.completed", "run.failed", "run.cancelled"):
                        result["terminal"] = data.get("terminal_status", event.removeprefix("run."))
                        result["run_id"] = data.get("run_id") or result.get("run_id")
                        result["usage"] = data.get("context_report", {}).get("model_usage", [])
                        result["error"] = data.get("code")
                        answer = data.get("answer") or answer
                        break
                    elif event == "run.started":
                        result["run_id"] = data.get("run_id")
                    continue
                if data.get("error"):
                    result["error"] = data.get("code", "stream_error")
                    result["upstream_status"] = data.get("upstream_status")
                    break
                if data.get("usage"):
                    result["usage"] = data["usage"]
                for choice in data.get("choices", []):
                    delta = choice.get("delta") or {}
                    if delta.get("reasoning_content"):
                        result.setdefault("first_reasoning_ms", milliseconds(started))
                        result["reasoning_events"] += 1
                    if choice.get("finish_reason"):
                        result["finish_reason"] = choice["finish_reason"]
                    if delta.get("content"):
                        result.setdefault("ttft_ms", milliseconds(started))
                        result["answer_events"] += 1
                        answer += delta["content"]
    except (httpx.HTTPError, ValueError) as exc:
        result["error"] = type(exc).__name__
    finally:
        result["total_ms"] = milliseconds(started)
        result["marker_match"] = answer.startswith("DESKTOP_ALPHA") and answer.rstrip().endswith("DESKTOP_OMEGA")
        result["contains_703"] = "703" in answer
        result["contains_doc_code"] = "ORCHID-7429" in answer
        result["contains_37"] = "37" in answer
        if witness:
            result["current_value_in_answer"] = contains_fact(answer, witness["gold"])
            result["superseded_value_in_answer"] = contains_fact(answer, witness.get("superseded"))
        usage = result.get("usage")
        if isinstance(usage, dict) and isinstance(usage.get("completion_tokens"), int):
            result["completion_tokens_per_end_to_end_second"] = round(1000 * usage["completion_tokens"] / max(1, result["total_ms"]), 2)
    return result


def run_agent(client, base, headers, prompt, *, conversation=None, context_refs=()):
    conversation = conversation or f"r34-bench-{uuid4().hex}"
    body = {
        "message": prompt, "stream": True, "conversation_id": conversation, "session_id": conversation,
        "execution_mode": "chat", "bind_workspace": bool(context_refs), "context_refs": list(context_refs),
        "options": {"reasoning_effort": "off", "max_steps": 6, "max_tool_calls": 4, "timeout_seconds": 60},
    }
    path = base + "/api/v1/agent/runs"
    result = consume(client, path, headers, body, agent=True)
    if result.get("run_id") and result.get("tools"):
        trace = client.get(f"{path}/{result['run_id']}", headers=headers, params={"conversation_id": conversation})
        result["trace_http"] = trace.status_code
        if trace.is_success:
            calls = trace.json().get("traces", [])
            result["calculator_argument_match"] = [
                bool(CALCULATOR_EXPRESSION.fullmatch(str(call.get("arguments", {}).get("expression", ""))))
                for call in calls if call.get("tool_name") == "math.calculate"
            ]
    return result


def document_case(client, base, headers):
    from docx import Document

    conversation = f"r34-bench-{uuid4().hex}"
    bind = client.put(f"{base}/api/v1/conversations/{conversation}/workspace", headers=headers, json={"workspace_id": None})
    if not bind.is_success:
        return {"fixture_stage": "bind", "http": bind.status_code}
    doc = Document()
    doc.add_heading("Desktop verification sample", level=1)
    doc.add_paragraph("The test payload is ORCHID-7429. The retention period is 37 days.")
    payload = io.BytesIO()
    doc.save(payload)
    attachment_url = f"{base}/api/v1/conversations/{conversation}/attachments"
    upload = client.post(attachment_url, headers=headers, files={
        "file": ("desktop-benchmark.docx", payload.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    })
    if not upload.is_success:
        return {"fixture_stage": "upload", "http": upload.status_code}
    ref = upload.json()["document_id"]
    for _ in range(20):
        status = client.get(f"{attachment_url}/{ref}/status", headers=headers)
        parsed = status.json().get("status") if status.is_success else None
        if parsed in ("completed", "ready"):
            break
        if parsed in ("failed", None):
            return {"fixture_stage": "parse", "http": status.status_code, "status": parsed}
        time.sleep(0.5)
    else:
        return {"fixture_stage": "parse", "status": "timeout"}
    return run_agent(client, base, headers, "Read the attached document, report the test code and retention days, then use the calculator to multiply that period by 19.",
                     conversation=conversation, context_refs=[ref])


def gateway_controls(client, route, headers):
    chat_url = route + "/chat/completions"
    limits = client.get(route + "/limits", headers=headers)
    limits.raise_for_status()
    config = limits.json()
    # Korean syllables cost more per character in the Gateway's heuristic than ASCII.
    overflow = client.post(chat_url, headers=headers, json={
        "messages": [{"role": "user", "content": "가" * (2 * config["context_tokens"])}],
        "reasoning_effort": "off", "max_tokens": 1,
    })
    details = overflow.json().get("error")
    details = details if isinstance(details, dict) else {}
    result = {"limits": {key: config.get(key) for key in ("context_tokens", "max_output_tokens", "reasoning_effort", "provider_id")},
              "overflow": {"http": overflow.status_code, **{key: details.get(key) for key in (
                  "code", "estimated_input_tokens", "max_input_tokens", "provider_dispatched")}}}

    contract_id = f"r34-bench-{uuid4().hex}"
    status_url = f"{route}/contract/{contract_id}"
    body = {"messages": [{"role": "user", "content": "List the integers from 1 to 200, one per line."}],
            "reasoning_effort": "off", "stream": True, "max_tokens": 256, "contract_id": contract_id}
    with client.stream("POST", chat_url, headers=headers, json=body, timeout=10) as response:
        result["cancel"] = {"stream_http": response.status_code}
        if response.is_success:
            first_line = next(response.iter_lines(), "")
            before = client.get(status_url, headers=headers, timeout=5)
            if before.is_success and before.json().get("status") == "generating":
                started = time.perf_counter()
                cancelled = client.delete(status_url, headers=headers, timeout=5)
                result["cancel"].update(http=cancelled.status_code, acknowledgement_ms=milliseconds(started))
                after = client.get(status_url, headers=headers, timeout=5)
                result["cancel"]["final_status"] = after.json().get("status") if after.is_success else None
            result["cancel"].update(queued='"queued"' in first_line, initial_status=before.json().get("status") if before.is_success else None)
    return result


def embedding_concurrency(client, ollama_url):
    endpoint = loopback(ollama_url).rstrip("/") + "/api/embed"
    body = {"model": "qwen3-embedding:0.6b", "input": "Synthetic Desktop concurrency probe."}

    def request():
        started = time.perf_counter()
        response = client.post(endpoint, json=body)
        dimensions = len(response.json()["embeddings"][0]) if response.is_success else None
        return {"http": response.status_code, "dimensions": dimensions, "latency_ms": milliseconds(started)}

    warmup = request()
    samples = []
    if warmup["dimensions"] == 1024:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for workers in (1, 2, 4):
                for repeat in range(1, 5):
                    started = time.perf_counter()
                    futures = [pool.submit(request) for _ in range(workers)]
                    rows = [future.result() for future in futures]
                    samples.append({"workers": workers, "repeat": repeat, "total_ms": milliseconds(started), "requests": rows})
    return {"model": body["model"], "warmup": warmup, "batches": samples}


def live_compaction(client, gateway_url, headers, *, expand=False):
    root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(root), str(root / "tests/bench")]
    from app.runtime.context import ContextManager
    from app.schemas.gateway import GatewayMessage
    from r34_longhorizon_build import build

    fixture = build(500, random.Random(3404 * 1000 + 500), include_witnesses=True)
    samples = [[p for p in fixture["probes"] if p["kind"] == kind][int(expand)]
               for kind in ("revised_fact", "decision")]
    history = [GatewayMessage(**message) for message in fixture["messages"]]
    start = GatewayMessage(role="system", content="Answer the final question using previously confirmed user statements. "
                                                   "If the value is not supported, state that it is unknown. Answer concisely.")
    rows = []
    for probe in samples:
        end = GatewayMessage(role="user", content=probe["question"])
        for setting in ("false", "true"):
            os.environ["AGCORE_SEMANTIC_COMPACTION_ENABLED"] = setting
            state, report = ContextManager().compact_with_report([start, *history, end], budget_tokens=12000)
            wire = [message.model_dump(exclude_none=True) for message in state]
            row = consume(client, gateway_url + "/internal/portable/chat/completions", headers,
                          {"messages": wire, "max_tokens": 256, "temperature": 0, "reasoning_effort": "off", "stream": True},
                          witness=probe)
            rows.append({"probe_kind": probe["kind"], "candidate": setting == "true",
                         "estimated_input_tokens": report.after_tokens, **row})
            if row.get("error") or row["terminal"] != "completed":
                return rows
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--desktop-state", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeats", type=int, choices=range(1, 6), default=3)
    parser.add_argument("--sections", choices=("all", "performance", "agent", "controls", "embedding", "compaction", "compaction-extra"), default="all")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    args = parser.parse_args()
    report = {"dataset": "r34-desktop-performance-and-agent-smoke-v1", "repeats_per_effort": args.repeats}

    def export():
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")

    with httpx.Client(timeout=75, trust_env=False, follow_redirects=False) as client:
        if args.sections == "embedding":
            embedding = report["embedding_concurrency"] = embedding_concurrency(client, args.ollama_url)
            successful = len(embedding["batches"]) == 12 and all(
                row["dimensions"] == 1024 for batch in embedding["batches"] for row in batch["requests"])
            report["status"] = "smoke_complete" if successful else "smoke_failed"
            export()
            return 0 if successful else 1
        info = read_json(args.desktop_state / "services.json")
        urls = {name: loopback(url) for name, url in info["urls"].items()}
        route_token = bearer(read_json(args.desktop_state / "gateway/callers.json")["portable"])
        adapter_token = bearer((args.desktop_state / "adapter.token").read_text(encoding="utf-8"))
        report["health"] = {name: client.get(urls[name] + path, timeout=5).status_code for name, path in (
            ("adapter", "/health"), ("gateway", "/health"), ("agcore", "/api/v1/health"), ("agtools", "/"), ("hd2ai", "/api/v1/status"))}
        limits = client.get(urls["adapter"] + "/internal/provider-adapter/limits", headers=adapter_token)
        if not limits.is_success or not all(status == 200 for status in report["health"].values()):
            report["status"] = "preflight_failed"
            export()
            return 1
        config = limits.json()
        report["provider"] = {key: config.get(key) for key in ("model_label", "context_tokens", "max_output_tokens", "tools", "image", "reasoning_available")}
        report["status"] = "running"
        checks = {}
        export()
        if args.sections in ("compaction", "compaction-extra"):
            with tempfile.TemporaryDirectory(prefix="r34-live-compaction-") as scratch:
                os.environ["AGCORE_STATE_DIR"] = scratch
                os.environ["AGCORE_RUNTIME_CONFIG_PATH"] = str(Path(scratch) / "runtime_config.json")
                report["compaction"] = live_compaction(client, urls["gateway"], route_token, expand=args.sections == "compaction-extra")
            checks["four_compaction_responses"] = len(report["compaction"]) == 4 and all(
                row["terminal"] == "completed" for row in report["compaction"])
        if args.sections in ("all", "controls"):
            controls = report["gateway_controls"] = gateway_controls(client, urls["gateway"] + "/internal/portable", route_token)
            checks["gateway_overflow"] = (controls["overflow"]["code"] == "context_exceeded" and
                                          controls["overflow"]["provider_dispatched"] is False)
            checks["gateway_cancellation"] = controls["cancel"].get("final_status") == "cancelled"
            export()
        if args.sections in ("all", "performance"):
            target = {"adapter_only": (urls["adapter"] + "/v1/chat/completions", adapter_token),
                      "gateway_plus_adapter": (urls["gateway"] + "/internal/portable/chat/completions", route_token)}
            report["performance"] = rows = []
            report["request"] = {"sentinel_messages_sha256": hashlib.sha256(json.dumps(MODEL_PROMPT, separators=(",", ":")).encode()).hexdigest(),
                                 "max_tokens": 512, "temperature": 0.2, "simultaneous_requests": 1}
            for effort in (("off", "low") if config.get("reasoning_available") else ("off",)):
                for repeat in range(args.repeats):
                    pair = list(target) if repeat % 2 == 0 else list(reversed(target))
                    for name in pair:
                        url, headers = target[name]
                        item = consume(client, url, headers, {"messages": MODEL_PROMPT, "stream": True, "max_tokens": 512,
                                                              "temperature": 0.2, "reasoning_effort": effort})
                        item.update(path=name, effort=effort, pair=repeat + 1)
                        rows.append(item)
                        export()
                        if item.get("error") or item["terminal"] != "completed":
                            report["status"] = "stopped_after_live_contract_error"
                            export()
                            return 1
            report["paired_end_to_end_difference_ms"] = {
                effort: statistics.median(
                    pair["gateway_plus_adapter"] - pair["adapter_only"]
                    for index in range(1, args.repeats + 1)
                    if len(pair := {x["path"]: x["total_ms"] for x in rows if x["pair"] == index and x["effort"] == effort}) == 2
                ) for effort in sorted({x["effort"] for x in rows})
            }
            checks["stream_sentinels"] = all(row["marker_match"] for row in rows)
        if args.sections in ("all", "agent"):
            # Use the existing isolated Desktop account and fresh synthetic conversations.
            agent_headers = read_json(args.desktop_state / "http-headers.json")
            report["agent"] = {
                "plain_chat": run_agent(client, urls["hd2ai"], agent_headers, "Say hello once."),
                "single_calculation": run_agent(client, urls["hd2ai"], agent_headers, "Use the calculator to multiply 37 by 19. Report the resulting integer."),
                "document_read_then_calculate": document_case(client, urls["hd2ai"], agent_headers),
            }
            report["agent_tool_counts"] = dict(Counter(tool["tool_name"] for row in report["agent"].values()
                                                       for tool in row.get("tools", []) if tool.get("tool_name")))
            checks["agent_run_completion"] = all(row.get("terminal") == "completed" for row in report["agent"].values())
            for case in ("single_calculation", "document_read_then_calculate"):
                row = report["agent"][case]
                checks[case] = bool(row.get("contains_703") and row.get("calculator_argument_match") == [True]
                                    and (case == "single_calculation" or row.get("contains_doc_code") and row.get("contains_37")))
        report["checks"] = checks
        report["status"] = "smoke_complete" if all(checks.values()) else "smoke_failed"
        export()
    print(json.dumps({"status": report["status"], "out": str(args.out)}, ensure_ascii=False))
    return 0 if report["status"] == "smoke_complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
