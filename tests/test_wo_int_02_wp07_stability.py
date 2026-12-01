"""WO-INT-02 / WP-07 — Gateway & Runtime stability qualification (measured, not estimated).

The **Gateway** is the real ``AGPilot0010`` process (``gateway:create_app``); the **Runtime**
is the real AGCore process.  The far end of the Gateway's provider hop is a local
OpenAI-compatible stand-in that can stream, call tools, return usage, fail, time out or cut
the stream.  That stand-in is the only substitution the brief allows; routing, policy,
authentication, SSE framing, usage accounting, SQLite, the filesystem and the workflow
runtime are all real.

Every number in the report comes from a :class:`Measurement` recorded here and dumped to
``docs/r3/qualification/wp0507_metrics.json`` (sample counts, environment, p50/p95, RSS, CPU).
Nothing is labelled with a number the suite did not observe.
"""

from __future__ import annotations

import json
import os
import platform
import statistics
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest

pytest_plugins = ("qualification.wp0507_plugin",)

from qualification.helpers import Agcore, build_pdf
from qualification.wp0507_stack import (
    ANSWER_TEXT,
    GATEWAY_ROUTE_TOKEN,
    OTHER_OWNER,
    OWNER,
    PROVIDER_KEY_EMBED,
    PROVIDER_KEY_PRIMARY,
    SERVICE,
    TENANT,
    Stack,
)

METRICS_PATH = Path(__file__).resolve().parents[1] / "docs/r3/qualification/wp0507_metrics.json"


# =======================================================================================
# measurement helper
# =======================================================================================
class Measurement:
    """Collects the samples a test really took and writes them for the report."""

    def __init__(self) -> None:
        self.data: Dict[str, Any] = {
            "environment": {},
            "samples": {},
        }

    def environment(self, stack: Stack) -> Dict[str, Any]:
        info = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "platform": platform.platform(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
            "python": sys.version.split()[0],
            "processes": {
                name: {
                    "pid": process.pid,
                    "port": stack.ports.get(name),
                    "rss_kb": stack.rss_kb(name) if name in stack.processes else None,
                }
                for name, process in stack.processes.items()
            },
            "gateway_policy_schema": 7,
        }
        self.data["environment"] = info
        return info

    def record(self, name: str, **values: Any) -> Dict[str, Any]:
        bucket = self.data["samples"].setdefault(name, [])
        bucket.append({**values, "at": time.strftime("%H:%M:%S")})
        return values

    def summary(self, name: str) -> Dict[str, Any]:
        rows = self.data["samples"].get(name, [])
        return {"count": len(rows), "rows": rows}

    def flush(self) -> None:
        METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
        METRICS_PATH.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")


@pytest.fixture(scope="session")
def measurement(stack):
    collector = Measurement()
    try:
        yield collector
    finally:
        collector.flush()


def percentile(values: List[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return round(ordered[index], 2)


# =======================================================================================
# HTTP helpers against the Gateway
# =======================================================================================
def gateway_chat(stack: Stack, body: Dict[str, Any], *, token: Optional[str] = None) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token or GATEWAY_ROUTE_TOKEN}"}
    with httpx.Client(base_url=stack.url("gateway"), timeout=120.0) as client:
        return client.post(f"/internal/{SERVICE}/chat/completions", headers=headers, json=body)


def gateway_stream(stack: Stack, body: Dict[str, Any], *, token: Optional[str] = None) -> List[str]:
    headers = {"Authorization": f"Bearer {token or GATEWAY_ROUTE_TOKEN}"}
    frames: List[str] = []
    with httpx.Client(base_url=stack.url("gateway"), timeout=120.0) as client:
        with client.stream("POST", f"/internal/{SERVICE}/chat/completions", headers=headers, json=body) as response:
            assert response.status_code == 200, response.read()[:400]
            for line in response.iter_lines():
                if line.startswith("data:"):
                    frames.append(line[5:].strip())
    return frames


def sse_objects(frames: List[str]) -> List[Any]:
    out: List[Any] = []
    for frame in frames:
        if frame == "[DONE]":
            out.append("[DONE]")
            try:
                out.append(json.loads(frame))
            except ValueError:
                out.append(frame)
            continue
        try:
            out.append(json.loads(frame))
        except ValueError:
            out.append(frame)
    return out


def delivered_text(frames: List[str]) -> str:
    text = ""
    for obj in sse_objects(frames):
        if isinstance(obj, dict) and obj.get("choices"):
            delta = obj["choices"][0].get("delta") or {}
            if isinstance(delta.get("content"), str):
                text += delta["content"]
    return text


def usage_totals(stack: Stack) -> Dict[str, int]:
    import sqlite3

    path = stack.root / "gateway" / "usage.sqlite3"
    if not path.exists():
        return {}
    with sqlite3.connect(path, timeout=5) as connection:
        return {key: value for key, value in connection.execute("SELECT key, value FROM totals")}


# =======================================================================================
# WP-07.1 Gateway
# =======================================================================================
class TestWp07GatewayChat:
    def test_environment_is_measured_first(self, stack, measurement):
        info = measurement.environment(stack)
        assert set(stack.processes) == {"gateway", "agtools", "agcore"}
        assert len({process.pid for process in stack.processes.values()}) == 3
        assert len({stack.ports[name] for name in stack.processes}) == 3
        assert info["cpu_count"] and info["python"]
        assert info["processes"]["gateway"]["rss_kb"] > 0

    def test_chat_completion_is_a_real_provider_call(self, stack, provider):
        response = gateway_chat(
            stack, {"messages": [{"role": "user", "content": "안녕"}], "stream": False}
        )
        assert response.status_code == 200, response.text[:400]
        body = response.json()
        assert body["choices"][0]["message"]["content"] == ANSWER_TEXT
        assert body["choices"][0]["finish_reason"] == "stop"
        assert body["usage"]["prompt_tokens"] == 31 and body["usage"]["completion_tokens"] == 7
        assert body["model_label"] == "fake-chat-1"

        calls = provider.chat_calls()
        assert len(calls) == 1
        call = calls[0]
        assert call["authorization"] == f"Bearer {PROVIDER_KEY_PRIMARY}"  # the provider key, not the route token
        assert GATEWAY_ROUTE_TOKEN not in json.dumps(call)
        assert call["model"] == "fake-chat-1"
        # The route persona is injected by the Gateway, not by the caller.
        assert call["system_prompt"] and "WP-05~07 qualification persona" in call["system_prompt"]

    def test_streaming_delivers_every_chunk_in_order(self, stack, provider):
        provider.chunks = 10
        frames = gateway_stream(stack, {"messages": [{"role": "user", "content": "stream"}], "stream": True})
        assert frames[-1] == "[DONE]"
        assert delivered_text(frames) == ANSWER_TEXT
        statuses = [obj.get("status") for obj in sse_objects(frames) if isinstance(obj, dict)]
        assert statuses[:2] == ["queued", "generating"]
        terminal = next(
            obj for obj in sse_objects(frames)
            if isinstance(obj, dict) and obj.get("gateway_complete")
        )
        assert terminal["choices"][0]["finish_reason"] == "stop"

    def test_contract_accumulates_the_stream_and_can_be_polled(self, stack, provider):
        provider.chunks = 4
        provider.chunk_delay_seconds = 0.02
        frames = gateway_stream(
            stack,
            {"messages": [{"role": "user", "content": "contract"}], "stream": True, "contract_id": "wp07c1"},
        )
        assert delivered_text(frames) == ANSWER_TEXT
        contract = httpx.get(
            f"{stack.url('gateway')}/internal/{SERVICE}/contract/wp07c1",
            headers={"Authorization": f"Bearer {GATEWAY_ROUTE_TOKEN}"},
            timeout=10,
        )
        assert contract.status_code == 200
        assert contract.json()["status"] == "completed"
        assert contract.json()["content"] == ANSWER_TEXT

    def test_tool_calling_is_passed_through(self, stack, provider):
        provider.emit_tool_calls = True
        tools = [
            {
                "type": "function",
                "function": {"name": "lookup", "description": "look up", "parameters": {"type": "object"}},
            }
        ]
        response = gateway_chat(
            stack,
            {"messages": [{"role": "user", "content": "find"}], "stream": False, "tools": tools, "tool_choice": "auto"},
        )
        assert response.status_code == 200, response.text[:400]
        choice = response.json()["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        assert choice["message"]["tool_calls"][0]["function"]["name"] == "lookup"
        assert provider.chat_calls()[0]["tools"] == ["lookup"]

    def test_vision_parts_reach_the_provider(self, stack, provider):
        image = "data:image/png;base64," + "A" * 64
        response = gateway_chat(
            stack,
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "what is this"},
                            {"type": "image_url", "image_url": {"url": image}},
                        ],
                    }
                ],
                "stream": False,
            },
        )
        assert response.status_code == 200, response.text[:400]
        assert "VISION_IMAGE_SEEN" in response.json()["choices"][0]["message"]["content"]
        assert provider.chat_calls()[0]["has_image_part"] is True

    def test_embedding_is_served_from_the_capability_binding(self, stack, provider):
        response = httpx.post(
            f"{stack.url('gateway')}/internal/{SERVICE}/embeddings",
            headers={"Authorization": f"Bearer {GATEWAY_ROUTE_TOKEN}"},
            json={"input": ["alpha", "beta", "감마"]},
            timeout=30,
        )
        assert response.status_code == 200, response.text[:400]
        body = response.json()
        assert len(body["embeddings"]) == 3
        assert body["dimensions"] == 64
        embedding_calls = [call for call in provider.calls if call["path"].endswith("/embeddings")]
        assert embedding_calls and embedding_calls[0]["authorization"] == f"Bearer {PROVIDER_KEY_EMBED}"

    def test_model_capability_is_enforced_before_the_provider(self, stack, policy, provider):
        stack.write_policy(image=False, tools=False)
        image = "data:image/png;base64," + "A" * 64
        image_response = gateway_chat(
            stack,
            {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": image}}]}],
             "stream": False},
        )
        assert image_response.status_code == 422
        assert image_response.json()["code"] == "model_incompatible"

        tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
        tool_response = gateway_chat(
            stack, {"messages": [{"role": "user", "content": "x"}], "stream": False, "tools": tools}
        )
        assert tool_response.status_code == 422
        assert tool_response.json()["code"] == "model_incompatible"
        assert provider.chat_calls() == [], "the provider must not be called for an unsupported feature"

    def test_route_limits_and_status_reflect_the_policy(self, stack):
        limits = httpx.get(
            f"{stack.url('gateway')}/internal/{SERVICE}/limits",
            headers={"Authorization": f"Bearer {GATEWAY_ROUTE_TOKEN}"},
            timeout=10,
        )
        assert limits.status_code == 200
        assert limits.json()["context_tokens"] == 16384
        assert limits.json()["max_output_tokens"] == 1024
        status = httpx.get(
            f"{stack.url('gateway')}/internal/{SERVICE}/status",
            headers={"Authorization": f"Bearer {GATEWAY_ROUTE_TOKEN}"},
            timeout=10,
        )
        assert status.status_code == 200
        assert status.json()["ready"] is True


class TestWp07GatewayFailureModes:
    def test_provider_503_fails_over_to_the_fallback_model(self, stack, provider):
        provider.fail_status = {"fake-chat-1": 503}
        response = gateway_chat(stack, {"messages": [{"role": "user", "content": "failover"}], "stream": False})
        assert response.status_code == 200, response.text[:400]
        body = response.json()
        assert body["model_label"] == "fake-chat-2"
        models = [call["model"] for call in provider.chat_calls()]
        assert models == ["fake-chat-1", "fake-chat-2"]
        totals = usage_totals(stack)
        assert totals.get(f"{SERVICE}:fallbacks", 0) >= 1

    def test_bad_route_token_unknown_route_and_provider_denied(self, stack, provider):
        denied = gateway_chat(stack, {"messages": [{"role": "user", "content": "x"}], "stream": False}, token="wrong")
        assert denied.status_code == 403

        unknown = httpx.post(
            f"{stack.url('gateway')}/internal/no-such-route/chat/completions",
            headers={"Authorization": f"Bearer {GATEWAY_ROUTE_TOKEN}"},
            json={"messages": [{"role": "user", "content": "x"}]},
            timeout=10,
        )
        assert unknown.status_code == 404

        provider.fail_status = {"fake-chat-1": 401, "fake-chat-2": 401}
        provider_denied = gateway_chat(stack, {"messages": [{"role": "user", "content": "x"}], "stream": False})
        assert provider_denied.status_code == 503
        assert provider_denied.json()["code"] == "provider_denied"

    def test_timeout_is_a_typed_error(self, stack, policy, provider):
        # The product's schema floor for timeout_seconds is 15s, so the provider is asked to
        # take 25s and the Gateway must give up at ~15s with a typed timeout.
        stack.write_policy(limits={"concurrency": 4, "timeout_seconds": 15, "keep_alive": "5m"})
        provider.before_response_seconds = 25
        started = time.perf_counter()
        response = gateway_chat(stack, {"messages": [{"role": "user", "content": "slow"}], "stream": False})
        elapsed = time.perf_counter() - started
        assert response.status_code == 503, response.text[:400]
        assert response.json()["code"] == "timeout"
        assert 14 <= elapsed < 24, elapsed

    def test_concurrency_limit_answers_429(self, stack, policy, provider):
        stack.write_policy(limits={"concurrency": 1, "timeout_seconds": 30, "keep_alive": "5m"})
        provider.before_response_seconds = 1.5
        results: List[int] = []
        barrier = threading.Barrier(2)

        def call() -> None:
            barrier.wait()
            with httpx.Client(base_url=stack.url("gateway"), timeout=30.0) as client:
                response = client.post(
                    f"/internal/{SERVICE}/chat/completions",
                    headers={"Authorization": f"Bearer {GATEWAY_ROUTE_TOKEN}"},
                    json={"messages": [{"role": "user", "content": "x"}], "stream": False},
                )
            results.append(response.status_code)

        threads = [threading.Thread(target=call) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert sorted(results) == [200, 429], results

    def test_mid_stream_failure_is_reported_as_an_error_frame(self, stack, provider):
        provider.chunks = 5
        provider.cut_after_chunks = 2
        frames = gateway_stream(stack, {"messages": [{"role": "user", "content": "cut"}], "stream": True})
        payloads = [obj for obj in sse_objects(frames) if isinstance(obj, dict)]
        errors = [obj for obj in payloads if obj.get("error")]
        assert errors, frames
        assert errors[0]["code"] == "stream_interrupted"

    def test_context_is_trimmed_and_output_limit_is_typed(self, stack, provider):
        huge = "가" * 60_000
        trimmed = gateway_chat(stack, {"messages": [{"role": "user", "content": huge}], "stream": False})
        assert trimmed.status_code == 200, trimmed.text[:400]
        assert trimmed.json()["context_truncated"] is True
        sent = provider.chat_calls()[-1]["max_tokens"]
        assert isinstance(sent, int) and sent == 1024  # the card's output budget, not the request's

        provider.empty_answer = True
        provider.finish_reason = "length"
        limited = gateway_chat(
            stack, {"messages": [{"role": "user", "content": "x"}], "stream": False, "max_tokens": 8}
        )
        assert limited.status_code == 422
        assert limited.json()["code"] == "output_limit"

        provider.empty_answer = False
        provider.text = "cut off"
        truncated = gateway_chat(
            stack, {"messages": [{"role": "user", "content": "x"}], "stream": False, "max_tokens": 8}
        )
        assert truncated.status_code == 200
        assert truncated.json()["choices"][0]["finish_reason"] == "length"

    def test_context_exceeded_is_typed_when_trimming_is_disabled(self):
        """``history_overflow=reject`` routes refuse instead of trimming (engine contract)."""
        cfg = {
            "context_tokens": 1024,
            "max_output_tokens": 128,
            "history_overflow": "reject",
        }
        messages = [{"role": "user", "content": "가" * 4000}]
        import sys as _sys

        # The engine under test lives in the resolved Gateway checkout (QP-10 harness fix:
        # no hard-coded worktree path, so a relocated/cleaned worktree cannot fail the suite).
        from tests.qualification.wp0507_stack import GATEWAY_ROOT

        gateway_root = str(GATEWAY_ROOT)
        _sys.path.insert(0, gateway_root)
        try:
            pytest.importorskip("engine", reason="needs the AI Gateway (AGPilot0010) on sys.path")
            from engine import EngineError as _EngineError, budget as _budget

            with pytest.raises(_EngineError) as excinfo:
                _budget(messages, "hd2ai-admin", cfg)
            assert excinfo.value.code == "context_exceeded"
        finally:
            _sys.path.remove(gateway_root)

    def test_token_usage_is_accounted_in_the_usage_store(self, stack, provider):
        before = usage_totals(stack)
        for _ in range(3):
            assert gateway_chat(stack, {"messages": [{"role": "user", "content": "usage"}], "stream": False}).status_code == 200
        after = usage_totals(stack)
        prompt_delta = after.get(f"{SERVICE}:prompt_tokens", 0) - before.get(f"{SERVICE}:prompt_tokens", 0)
        completion_delta = after.get(f"{SERVICE}:completion_tokens", 0) - before.get(f"{SERVICE}:completion_tokens", 0)
        assert prompt_delta >= 3 * 31, (before, after)
        assert completion_delta >= 3 * 7, (before, after)
        requests_delta = after.get(f"{SERVICE}:requests", 0) - before.get(f"{SERVICE}:requests", 0)
        assert requests_delta >= 3


# =======================================================================================
# WP-07.2 Runtime stability & measurement
# =======================================================================================
def agent_chat(stack: Stack, message: str = "간단히 답해줘", *, owner: str = OWNER) -> str:
    """Run one real chat through AGCore (agent API -> Gateway -> provider) and return the answer."""
    with httpx.Client(base_url=stack.url("agcore"), timeout=120.0) as client:
        response = client.post(
            "/api/v1/agent/runs",
            headers=stack.user_headers(owner=owner),
            json={"message": message, "stream": False, "execution_mode": "chat"},
        )
        assert response.status_code in (200, 202), response.text[:400]
        run_id = response.json()["run_id"]
        deadline = time.time() + 60
        while time.time() < deadline:
            poll = client.get(f"/api/v1/agent/runs/{run_id}", headers=stack.user_headers(owner=owner))
            body = poll.json()
            if body.get("status") not in ("queued", "running"):
                return body
            time.sleep(0.2)
    raise AssertionError("agent run did not finish")


class TestWp07Runtime:
    def test_fast_path_does_not_call_a_model(self, stack, provider):
        with httpx.Client(base_url=stack.url("agcore"), timeout=60.0) as client:
            response = client.post(
                "/api/v1/agent/workflows/runs",
                headers=stack.user_headers(),
                json={"query": "안녕", "execution_mode": "auto"},
            )
        assert response.status_code == 200, response.text[:400]
        body = response.json()
        assert body["status"] == "direct_chat"
        assert body["token_usage"]["model_calls"] == 0
        assert provider.chat_calls() == []

    def test_chat_through_the_whole_stack(self, stack, provider):
        body = agent_chat(stack)
        assert body["status"] == "completed", body
        assert body["answer"] == ANSWER_TEXT
        assert provider.chat_calls(), "AGCore must reach the Gateway, which must reach the provider"

    def test_concurrent_users_get_independent_answers(self, stack, provider, measurement):
        # Six simultaneous users against a four-slot Gateway would legitimately answer 429;
        # this test measures independent answers, the concurrency limit has its own test.
        stack.write_policy(limits={"concurrency": 10, "timeout_seconds": 60, "keep_alive": "5m"})
        provider.chunk_delay_seconds = 0.0
        owners = [OWNER, OTHER_OWNER]
        results: List[Dict[str, Any]] = []
        lock = threading.Lock()

        def worker(index: int) -> None:
            owner = owners[index % len(owners)]
            started = time.perf_counter()
            body = agent_chat(stack, f"동시 사용자 {index}", owner=owner)
            with lock:
                results.append({"index": index, "status": body.get("status"), "answer": body.get("answer"),
                                "seconds": round(time.perf_counter() - started, 3)})

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(6)]
        started = time.perf_counter()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        elapsed = round(time.perf_counter() - started, 3)

        assert len(results) == 6
        assert all(result["status"] == "completed" for result in results), results
        assert all(result["answer"] == ANSWER_TEXT for result in results)
        measurement.record(
            "concurrent_users",
            users=6,
            wall_seconds=elapsed,
            p50_seconds=percentile([r["seconds"] for r in results], 0.5),
            p95_seconds=percentile([r["seconds"] for r in results], 0.95),
        )

    def test_gateway_failure_surfaces_instead_of_a_mock_answer(self, stack, provider):
        """With the development mock fallback disabled, a provider outage is an error.

        (The default development setting ``AGCORE_ALLOW_MOCK_FALLBACK=true`` would replace
        the failure with a canned completion; production forces it off.)
        """
        provider.fail_status = {"fake-chat-1": 503, "fake-chat-2": 503}
        body = agent_chat(stack, "장애 확인")
        assert body["status"] != "completed", body
        assert body.get("error"), body
        assert ANSWER_TEXT not in json.dumps(body)

    def test_development_mock_fallback_is_dev_only(self):
        # WO-INT-03 FIX-04 (QP-18): the mock fallback is off by default everywhere; development may
        # opt in explicitly, production forbids it even when asked.
        import os
        import subprocess

        code = (
            "import os,sys; sys.path.insert(0,%r);"
            "from app.config import settings;"
            "print(int(settings.ALLOW_MOCK_FALLBACK))"
        ) % str(Path(__file__).resolve().parents[1])
        base = {key: value for key, value in os.environ.items() if key != "AGCORE_ALLOW_MOCK_FALLBACK"}

        def flag(**env):
            out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**base, **env})
            return out.stdout.strip(), out.stderr[-300:]

        assert flag(AGCORE_ENV="development")[0] == "0"
        assert flag(AGCORE_ENV="development", AGCORE_ALLOW_MOCK_FALLBACK="true")[0] == "1"
        assert flag(AGCORE_ENV="production", AGCORE_ALLOW_MOCK_FALLBACK="true")[0] == "0"

    def test_latency_distribution_of_the_gateway(self, stack, provider, measurement):
        provider.chunks = 4
        samples: List[float] = []
        stream_samples: List[float] = []
        for _ in range(15):
            started = time.perf_counter()
            response = gateway_chat(stack, {"messages": [{"role": "user", "content": "latency"}], "stream": False})
            samples.append((time.perf_counter() - started) * 1000)
            assert response.status_code == 200
        for _ in range(15):
            started = time.perf_counter()
            frames = gateway_stream(stack, {"messages": [{"role": "user", "content": "latency"}], "stream": True})
            stream_samples.append((time.perf_counter() - started) * 1000)
            assert delivered_text(frames) == ANSWER_TEXT
        record = measurement.record(
            "gateway_latency_ms",
            non_stream={"n": len(samples), "p50": percentile(samples, 0.5), "p95": percentile(samples, 0.95),
                        "mean": round(statistics.mean(samples), 2), "max": round(max(samples), 2)},
            stream={"n": len(stream_samples), "p50": percentile(stream_samples, 0.5),
                    "p95": percentile(stream_samples, 0.95), "mean": round(statistics.mean(stream_samples), 2),
                    "max": round(max(stream_samples), 2)},
        )
        assert record["non_stream"]["p50"] > 0

    def test_memory_and_cpu_footprint(self, stack, provider, measurement):
        rss_before = {name: stack.rss_kb(name) for name in stack.processes}
        cpu_before = {name: stack.cpu_seconds(name) for name in stack.processes}
        for _ in range(10):
            assert gateway_chat(stack, {"messages": [{"role": "user", "content": "load"}], "stream": False}).status_code == 200
        body = agent_chat(stack, "메모리 측정")
        assert body["status"] == "completed"
        rss_after = {name: stack.rss_kb(name) for name in stack.processes}
        cpu_after = {name: stack.cpu_seconds(name) for name in stack.processes}
        record = measurement.record(
            "rss_cpu",
            rss_kb_before=rss_before,
            rss_kb_after=rss_after,
            rss_delta_kb={name: rss_after[name] - rss_before[name] for name in rss_before},
            peak_rss_kb={name: stack.peak_rss_kb(name) for name in stack.processes},
            cpu_seconds_delta={name: round(cpu_after[name] - cpu_before[name], 3) for name in cpu_before},
            threads={name: stack.thread_count(name) for name in stack.processes},
            requests=11,
        )
        # 10 gateway chats + 1 agent chat must not balloon either process.
        assert record["rss_delta_kb"]["gateway"] < 200 * 1024
        assert record["rss_delta_kb"]["agcore"] < 300 * 1024

    def test_large_file_is_indexed_within_a_bounded_footprint(self, stack, ag, measurement):
        workspace_id = ag.create_workspace("wp07-large")
        paragraphs = "\n".join(f"단락 {index}: 대용량 문서 본문 토큰 token-{index}" for index in range(90_000))
        payload = paragraphs.encode("utf-8")
        assert 4 * 1024 * 1024 < len(payload) < 8 * 1024 * 1024, len(payload)
        rss_before = stack.rss_kb("agcore")
        started = time.perf_counter()
        uploaded = ag.upload(workspace_id, "large.md", payload, "text/markdown")
        state = ag.wait_indexed(workspace_id, uploaded["file_id"], timeout=300)
        elapsed = round(time.perf_counter() - started, 2)
        rss_after = stack.rss_kb("agcore")
        assert state["index_status"] == "READY", state
        hits = ag.search(query="token-89999", workspace_id=workspace_id, top_k=3)
        assert hits["total_matches"] >= 1
        measurement.record(
            "large_file",
            bytes=len(payload),
            index_seconds=elapsed,
            rss_delta_kb=rss_after - rss_before,
            chunks=int(state.get("chunk_count") or 0) if isinstance(state.get("chunk_count"), int) else None,
        )
        assert rss_after - rss_before < 400 * 1024

    def test_cancel_releases_gateway_resources(self, stack, provider):
        provider.chunks = 20
        provider.chunk_delay_seconds = 0.15
        headers = {"Authorization": f"Bearer {GATEWAY_ROUTE_TOKEN}"}
        with httpx.Client(base_url=stack.url("gateway"), timeout=30.0) as client:
            with client.stream(
                "POST",
                f"/internal/{SERVICE}/chat/completions",
                headers=headers,
                json={"messages": [{"role": "user", "content": "cancel"}], "stream": True, "contract_id": "wp07cancel"},
            ) as response:
                assert response.status_code == 200
                seen = 0
                for line in response.iter_lines():
                    if line.startswith("data:"):
                        seen += 1
                        if seen >= 3:
                            break
            cancelled = client.delete(f"/internal/{SERVICE}/contract/wp07cancel", headers=headers)
            assert cancelled.status_code == 200
            assert cancelled.json()["status"] == "cancelled"

            provider.chunk_delay_seconds = 0.0
            provider.chunks = 3
            after = client.post(
                f"/internal/{SERVICE}/chat/completions",
                headers=headers,
                json={"messages": [{"role": "user", "content": "after cancel"}], "stream": False},
                timeout=30,
            )
        assert after.status_code == 200, after.text[:300]
        assert after.json()["choices"][0]["message"]["content"] == ANSWER_TEXT

    def test_restart_restores_a_pending_approval(self, stack, ag):
        from test_wo_int_02_wp06_security_integrity import gated_write_body, reset_client

        workspace_id = ag.create_workspace("wp07-restart")
        with httpx.Client(base_url=stack.url("agcore"), timeout=120.0) as client:
            created = client.post(
                "/api/v1/agent/workflows/runs", headers=stack.user_headers(),
                json=gated_write_body(workspace_id, "reports/restart.md"),
            )
        assert created.status_code == 202, created.text[:300]
        run_id = created.json()["run_id"]

        stack.restart("agcore")
        reset_client(ag, stack)
        state = ag.get(f"/api/v1/agent/workflows/runs/{run_id}")
        assert state.status_code == 200, state.text[:300]
        checkpoint = state.json()["checkpoint"]
        assert checkpoint["status"] == "awaiting_approval"
        assert checkpoint["pending_approval_id"], checkpoint

        approved = ag.post(f"/api/v1/agent/workflows/runs/{run_id}/approve", {})
        assert approved.status_code in (200, 202), approved.text[:300]
        token = approved.json()["approval"]
        resumed = ag.post(f"/api/v1/agent/workflows/runs/{run_id}/resume", {"approval": token})
        assert resumed.status_code in (200, 202), resumed.text[:300]
        names = [item["name"] for item in ag.get(
            f"/api/v1/workspaces/{workspace_id}/files", params={"recursive": "true"}
        ).json()["items"]]
        assert "restart.md" in names

    def test_sqlite_stays_usable_under_concurrent_writes(self, stack, ag, measurement):
        workspace_id = ag.create_workspace("wp07-sqlite")
        statuses: List[int] = []
        lock = threading.Lock()
        barrier = threading.Barrier(12)

        def writer(index: int) -> None:
            barrier.wait()
            with httpx.Client(base_url=stack.url("agcore"), timeout=60.0) as client:
                response = client.put(
                    f"/api/v1/workspaces/{workspace_id}/file",
                    headers=stack.user_headers(),
                    json={"path": f"concurrent-{index}.md", "content": f"body {index}", "overwrite": True},
                )
            with lock:
                statuses.append(response.status_code)

        def reader(_index: int) -> None:
            barrier.wait()
            with httpx.Client(base_url=stack.url("agcore"), timeout=60.0) as client:
                response = client.get(
                    f"/api/v1/workspaces/{workspace_id}/files",
                    headers=stack.user_headers(),
                    params={"recursive": "true"},
                )
            with lock:
                statuses.append(response.status_code)

        started = time.perf_counter()
        threads = [threading.Thread(target=writer, args=(index,)) for index in range(8)]
        threads += [threading.Thread(target=reader, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        elapsed = round(time.perf_counter() - started, 3)

        assert len(statuses) == 12
        assert all(status == 200 for status in statuses), (statuses, stack.tail("agcore", 25))
        listing = ag.get(f"/api/v1/workspaces/{workspace_id}/files", params={"recursive": "true"}).json()["items"]
        assert sum(1 for item in listing if item["name"].startswith("concurrent-")) == 8
        measurement.record("sqlite_concurrency", writers=8, readers=4, seconds=elapsed, statuses=statuses)

    def test_qp16_concurrent_writes_into_the_same_new_folder(self, stack, ag):
        """QP-16, closed by the WP-10 workspace write critical section (see QP-14)."""
        workspace_id = ag.create_workspace("wp07-folder-race")
        statuses: List[int] = []
        barrier = threading.Barrier(8)

        def writer(index: int) -> None:
            barrier.wait()
            with httpx.Client(base_url=stack.url("agcore"), timeout=60.0) as client:
                response = client.put(
                    f"/api/v1/workspaces/{workspace_id}/file",
                    headers=stack.user_headers(),
                    json={"path": f"shared-folder/doc-{index}.md", "content": f"body {index}", "overwrite": True},
                )
            statuses.append(response.status_code)

        threads = [threading.Thread(target=writer, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        assert all(status < 500 for status in statuses), (statuses, stack.tail("agcore", 25))
        assert len([status for status in statuses if status == 200]) == 8

    def test_long_run_state_stays_consistent(self, stack, ag, measurement):
        import sqlite3

        workspace_id = ag.create_workspace("wp07-longrun")
        uploaded = ag.upload(workspace_id, "source.md", b"# facts\n\nlong run body\n", "text/markdown")
        ag.wait_indexed(workspace_id, uploaded["file_id"], timeout=60)

        started = time.perf_counter()
        for index in range(6):
            body = agent_chat(stack, f"반복 {index}")
            assert body["status"] == "completed", body
        for index in range(4):
            with httpx.Client(base_url=stack.url("agcore"), timeout=120.0) as client:
                response = client.post(
                    "/api/v1/agent/workflows/runs",
                    headers=stack.user_headers(),
                    json={
                        "query": "read the source",
                        "execution_mode": "workflow",
                        "capabilities": ["workspace.rag.search"],
                        "context": {"workspace_id": workspace_id},
                        "plan_steps": [
                            {"step_id": "s1", "capability": "workspace.rag.search",
                             "input_bindings": {"workspace_id": workspace_id, "query": f"facts {index}"}}
                        ],
                    },
                )
            assert response.status_code == 200, response.text[:300]
            assert response.json()["status"] == "completed", response.json()["failures"]
        elapsed = round(time.perf_counter() - started, 2)

        checkpoint_db = stack.root / "agcore" / "workflow_checkpoints.db"
        with sqlite3.connect(checkpoint_db, timeout=10) as connection:
            statuses = [row[0] for row in connection.execute("SELECT status FROM workflow_checkpoints")]
        assert len(statuses) >= 4, statuses  # only workflow runs own a checkpoint
        assert not [status for status in statuses if status in ("running", "queued")], statuses
        totals = usage_totals(stack)
        assert totals.get(f"{SERVICE}:requests", 0) >= 10
        measurement.record("long_run", runs=10, seconds=elapsed, checkpoint_statuses=sorted(set(statuses)))

    def test_gateway_restart_preserves_policy_and_usage(self, stack, provider):
        before = usage_totals(stack)
        assert gateway_chat(stack, {"messages": [{"role": "user", "content": "before restart"}], "stream": False}).status_code == 200
        stack.restart("gateway")
        try:
            health = httpx.get(f"{stack.url('gateway')}/health", timeout=10)
            assert health.status_code == 200 and health.json() == {"ready": True}
            limits = httpx.get(
                f"{stack.url('gateway')}/internal/{SERVICE}/limits",
                headers={"Authorization": f"Bearer {GATEWAY_ROUTE_TOKEN}"},
                timeout=10,
            )
            assert limits.status_code == 200
            assert limits.json()["context_tokens"] == 16384
            after = usage_totals(stack)
            assert after.get(f"{SERVICE}:requests", 0) >= before.get(f"{SERVICE}:requests", 0) + 1
            probe = gateway_chat(stack, {"messages": [{"role": "user", "content": "after restart"}], "stream": False})
            assert probe.status_code == 200
        finally:
            pass
