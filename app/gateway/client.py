"""AI Gateway Adapter and Protocol Client."""
import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple, Union
import httpx
from app.config import settings
from app.gateway.streaming import SSEStreamParser, ToolCallAccumulator
from app.gateway.wire import ToolNameCodec
from app.schemas.gateway import (
    GatewayChatRequest,
    GatewayMessage,
    ToolCall,
    ToolDefinition,
    ModelReply,
)

class GatewayRouteNotConfigured(RuntimeError):
    """No Gateway route is configured (``AGCORE_GATEWAY_ROUTE`` unset). WO-R3.2: never a default."""

    def __init__(self) -> None:
        super().__init__("gateway_route_not_configured")


class GatewayStreamError(RuntimeError):
    """Stable gateway code only; never include a provider body or credentials."""
    def __init__(self, code):
        self.code = code if isinstance(code, str) and re.fullmatch(r'[a-z0-9_]{1,60}', code) else 'stream_failed'
        super().__init__('gateway_' + self.code)


class GatewayContextExceeded(RuntimeError):
    """Pre-dispatch budget rejection; metadata only, never provider text."""
    code = 'context_exceeded'

    def __init__(self, details):
        self.details = {key: details[key] for key in (
            'estimated_input_tokens', 'max_input_tokens', 'reserved_output_tokens',
            'context_window_tokens', 'estimation_method', 'provider_dispatched',
        ) if key in details}
        self.provider_dispatched = details.get('provider_dispatched') is not False
        super().__init__('gateway_context_exceeded')


def _raise_context_rejection(response):
    if response.status_code != 422:
        return
    try:
        body = response.json()
        error = body.get('error')
    except (ValueError, AttributeError):
        return
    if isinstance(error, dict) and error.get('code') == 'context_exceeded':
        raise GatewayContextExceeded(error)


def _separate_think_tags(text: Optional[str]) -> Tuple[str, str]:
    """Strip any <think>...</think> or unclosed <think>... blocks from content.
    Returns (clean_content, extracted_reasoning).
    """
    if not text:
        return "", ""
    reasoning_parts: List[str] = []

    def _collect(match: re.Match) -> str:
        reasoning_parts.append(match.group(1))
        return ""

    cleaned = re.sub(r"<think>([\s\S]*?)</think>", _collect, text, flags=re.I)
    unclosed = re.search(r"<think>([\s\S]*)$", cleaned, flags=re.I)
    if unclosed:
        reasoning_parts.append(unclosed.group(1))
        cleaned = cleaned[:unclosed.start()]
    return cleaned, "".join(reasoning_parts)


class _ThinkTagStreamSplitter:
    """Stateful real-time splitter for `<think>...</think>` blocks across SSE chunks.

    Prevents internal reasoning from leaking into `on_content_delta` (WO-B01-S04-NATIVE-HF01 / UAT-011).
    """

    _OPEN = "<think>"
    _CLOSE = "</think>"

    def __init__(self) -> None:
        self._in_think = False
        self._buf = ""

    @staticmethod
    def _partial_tag_tail(text: str, tag: str) -> int:
        lower = text.lower()
        max_len = min(len(tag) - 1, len(lower))
        for n in range(max_len, 0, -1):
            if lower.endswith(tag[:n]):
                return n
        return 0

    def feed(self, chunk: str) -> Tuple[str, str]:
        """Return `(visible_content, reasoning_content)` safe to emit immediately."""
        if not chunk:
            return "", ""
        self._buf += chunk
        vis: List[str] = []
        reas: List[str] = []
        while self._buf:
            lower = self._buf.lower()
            if self._in_think:
                idx = lower.find(self._CLOSE)
                if idx != -1:
                    if idx > 0:
                        reas.append(self._buf[:idx])
                    self._buf = self._buf[idx + len(self._CLOSE):]
                    self._in_think = False
                    continue
                keep = self._partial_tag_tail(self._buf, self._CLOSE)
                emit_len = len(self._buf) - keep
                if emit_len > 0:
                    reas.append(self._buf[:emit_len])
                    self._buf = self._buf[emit_len:]
                break
            else:
                idx = lower.find(self._OPEN)
                if idx != -1:
                    if idx > 0:
                        vis.append(self._buf[:idx])
                    self._buf = self._buf[idx + len(self._OPEN):]
                    self._in_think = True
                    continue
                keep = self._partial_tag_tail(self._buf, self._OPEN)
                emit_len = len(self._buf) - keep
                if emit_len > 0:
                    vis.append(self._buf[:emit_len])
                    self._buf = self._buf[emit_len:]
                break
        return "".join(vis), "".join(reas)

    def flush(self) -> Tuple[str, str]:
        """Flush buffered tail at stream end; unclosed `<think>` tail stays in reasoning."""
        tail = self._buf
        self._buf = ""
        if not tail:
            return "", ""
        return ("", tail) if self._in_think else (tail, "")


def _is_loopback_url(url: str) -> bool:
    """True when URL targets local loopback (bypass host HTTP_PROXY via trust_env=False)."""
    lower = (url or "").strip().lower()
    return (
        lower.startswith("http://127.0.0.1")
        or lower.startswith("http://localhost")
        or lower.startswith("http://[::1]")
    )


def safe_model_label(value):
    if isinstance(value, str) and '://' not in value and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}', value):
        return value
    return None


class AIGatewayClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        socket_path: Optional[str] = None,
        token: Optional[str] = None,
        route: Optional[str] = None,
        mock_mode: bool = False,
        require_real: bool = False,
    ):
        if mock_mode and require_real:
            raise ValueError('real_model_required')
        self.base_url = (base_url or settings.GATEWAY_URL).rstrip("/")
        self.socket_path = socket_path or settings.GATEWAY_SOCKET
        self.route = route or settings.GATEWAY_ROUTE
        self.token = token or settings.GATEWAY_TOKEN
        self.mock_mode = mock_mode
        self.require_real = require_real

    def _get_transport(self) -> Optional[httpx.AsyncHTTPTransport]:
        if os.path.exists(self.socket_path):
            return httpx.AsyncHTTPTransport(uds=self.socket_path)
        return None

    def _get_headers(self) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def execute(
        self,
        messages: List[GatewayMessage],
        tools: Optional[List[ToolDefinition]] = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = "auto",
        temperature: float = 0.2,
        stream: bool = False,
        on_content_delta: Optional[Any] = None,
        on_reasoning_delta: Optional[Any] = None,
        timeout_seconds: Optional[float] = None,
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        task_instructions: Optional[str] = None,
        include_persona: Optional[bool] = None,
        response_format: Optional[Dict[str, Any]] = None,
        _structured: bool = False,
        on_model_label=None,
    ) -> Tuple[Optional[str], List[ToolCall], str]:
        """
        Executes a completion through AI Gateway.
        Returns:
            Tuple[Optional[str], List[ToolCall], finish_reason]
        """
        if self.mock_mode:
            result = await self._mock_completion(messages, tools, on_content_delta)
            return ModelReply(content=result[0], tool_calls=result[1], finish_reason=result[2],
                              provider_id='mock', model_label='mock-gateway') if _structured else result

        if not self.route:
            raise GatewayRouteNotConfigured()
        url = f"{self.base_url}/internal/{self.route}/chat/completions"
        transport = self._get_transport()

        codec = ToolNameCodec(tools)
        # WO-B01-INT04-HF02-R1 C1: the route identifier travels only in the URL path. The body carries
        # no model identifier, so the runtime uses the model assigned to the route (Server Gateway route
        # policy; Desktop Provider Adapter assigned-model contract). A route id is not a model id.
        req_body = {
            "messages": codec.messages(messages),
            "stream": stream,
            "temperature": temperature,
        }
        if max_tokens is not None:
            req_body["max_tokens"] = max_tokens
        if reasoning_effort is not None:
            req_body["reasoning_effort"] = reasoning_effort
        if task_instructions is not None:
            req_body["task_instructions"] = task_instructions
        if include_persona is not None:
            req_body["include_persona"] = include_persona
        if response_format is not None:
            req_body["response_format"] = response_format
        if tools:
            req_body["tools"] = codec.tools(tools)
            if tool_choice:
                req_body["tool_choice"] = tool_choice

        from app.gateway import dispatch_budget

        # U2.6 PRE-GATE FIX-05: checked and charged before the request leaves AGCore (no-op unless configured)
        reservation = dispatch_budget.reserve(req_body) if dispatch_budget.active() else None
        try:
            async with httpx.AsyncClient(
                transport=transport,
                timeout=httpx.Timeout(timeout_seconds or settings.RUN_TIMEOUT_SECONDS, connect=5),
                trust_env=not _is_loopback_url(self.base_url),
            ) as client:
                if stream:
                    result = await self._stream_request(client, url, req_body, on_content_delta, codec, on_reasoning_delta, _structured, on_model_label)
                else:
                    result = await self._unary_request(client, url, req_body, codec, structured=_structured, on_reasoning_delta=on_reasoning_delta, on_model_label=on_model_label)
            if reservation is not None:
                dispatch_budget.settle(reservation, result if isinstance(result, ModelReply) else None)
            return result
        except BaseException as exc:
            if reservation is not None and not isinstance(exc, dispatch_budget.DispatchBudgetExceeded):
                dispatch_budget.settle(reservation, None, failed=True)
                if isinstance(exc, (httpx.HTTPError, OSError)):
                    raise  # with a metered budget there is no simulated fallback
            if not isinstance(exc, (httpx.HTTPError, OSError)):
                raise
            from app.runtime.delegation import require_provider_result

            if (self.require_real or require_provider_result.get()
                    or not settings.ALLOW_MOCK_FALLBACK or isinstance(exc, httpx.HTTPStatusError)):
                raise
            # Fallback to simulated execution if mock mode or explicitly allowed in local dev/test environment
            result = await self._mock_completion(messages, tools, on_content_delta)
            return ModelReply(content=result[0], tool_calls=result[1], finish_reason=result[2],
                              provider_id='mock', model_label='mock-gateway') if _structured else result

    async def complete(self, **kwargs) -> ModelReply:
        """Typed nonstreaming port; legacy execute tuple contract stays compatible."""
        stream = kwargs.pop('stream', False)
        return await self.execute(**kwargs, stream=stream, _structured=True)

    async def _unary_request(
        self,
        client: httpx.AsyncClient,
        url: str,
        body: Dict[str, Any],
        codec: ToolNameCodec,
        structured: bool = False,
        on_reasoning_delta: Optional[Any] = None,
        on_model_label=None,
    ) -> Tuple[Optional[str], List[ToolCall], str]:
        r = await client.post(url, json=body, headers=self._get_headers())
        _raise_context_rejection(r)
        r.raise_for_status()
        data = r.json()
        model_label = safe_model_label(data.get("model_label"))
        if on_model_label:
            on_model_label(model_label)
        choice = data.get("choices", [{}])[0]
        msg = choice.get("message", {})
        raw_content = msg.get("content") if isinstance(msg.get("content"), str) else None
        clean_content, tag_reasoning = _separate_think_tags(raw_content)
        reasoning_field = msg.get("reasoning_content") or msg.get("thinking") or ""
        if not isinstance(reasoning_field, str):
            reasoning_field = ""
        full_reasoning = reasoning_field + tag_reasoning
        if full_reasoning and on_reasoning_delta and callable(on_reasoning_delta):
            res = on_reasoning_delta(full_reasoning)
            if asyncio.iscoroutine(res):
                await res
        content = clean_content if clean_content.strip() else None
        finish_reason = choice.get("finish_reason") or "stop"
        
        tool_calls = []
        if "tool_calls" in msg and msg["tool_calls"]:
            for tc in msg["tool_calls"]:
                tool_calls.append(ToolCall(**tc))
        decoded = codec.decode_calls(tool_calls)
        if structured:
            return ModelReply(
                content=content,
                tool_calls=decoded,
                finish_reason=finish_reason,
                context_truncated=bool(data.get("context_truncated")),
                usage=data.get("usage"),
                reasoning_length=len(full_reasoning),
                stream_incomplete=False,
                model_label=model_label,
                provider_id=safe_model_label(data.get("provider_id")),
                prompt_estimate=data.get("prompt_estimate") if type(data.get("prompt_estimate")) is int else None,
            )
        return content, decoded, finish_reason

    async def _stream_request(
        self,
        client: httpx.AsyncClient,
        url: str,
        body: Dict[str, Any],
        on_content_delta: Optional[Any],
        codec: ToolNameCodec,
        on_reasoning_delta=None,
        structured=False,
        on_model_label=None,
    ) -> Tuple[Optional[str], List[ToolCall], str]:
        accumulator = ToolCallAccumulator()
        think_splitter = _ThinkTagStreamSplitter()
        full_content = ""
        finish_reason = "stop"
        context_truncated = False
        usage = None
        reasoning_length = 0
        saw_done = False
        model_label = None
        provider_id = None
        prompt_estimate = None

        async with client.stream("POST", url, json=body, headers=self._get_headers()) as response:
            if response.status_code >= 400:
                # Read the (small) error body first so the caller can surface the Gateway's typed
                # code and Korean detail instead of a generic failure (WO-INT-03 FIX-04).
                await response.aread()
                _raise_context_rejection(response)
            response.raise_for_status()
            async for line in response.aiter_lines():
                parsed = SSEStreamParser.parse_line(line)
                if not parsed:
                    continue
                evt_type, payload = parsed
                if evt_type == "[DONE]":
                    saw_done = True
                    break
                if not payload:
                    continue
                if payload.get('error'):
                    raise GatewayStreamError(payload.get('code'))
                context_truncated = context_truncated or bool(payload.get('context_truncated'))
                usage = payload.get('usage') or usage
                if payload.get('gateway_complete'):
                    model_label = safe_model_label(payload.get('model_label'))
                    provider_id = safe_model_label(payload.get('provider_id'))
                    if type(payload.get('prompt_estimate')) is int:
                        prompt_estimate = payload['prompt_estimate']

                choice = payload.get("choices", [{}])[0] if payload.get("choices") else {}
                delta = choice.get("delta", {})
                reasoning = delta.get('reasoning_content') or delta.get('thinking')
                if isinstance(reasoning, str) and reasoning:
                    reasoning_length += len(reasoning)
                    if on_reasoning_delta:
                        result = on_reasoning_delta(reasoning)
                        if asyncio.iscoroutine(result):
                            await result
                if "content" in delta and isinstance(delta["content"], str) and delta["content"]:
                    chunk = delta["content"]
                    full_content += chunk
                    vis_chunk, reas_chunk = think_splitter.feed(chunk)
                    if reas_chunk:
                        reasoning_length += len(reas_chunk)
                        if on_reasoning_delta:
                            result = on_reasoning_delta(reas_chunk)
                            if asyncio.iscoroutine(result):
                                await result
                    if vis_chunk and on_content_delta and callable(on_content_delta):
                        if asyncio.iscoroutinefunction(on_content_delta):
                            await on_content_delta(vis_chunk)
                        else:
                            on_content_delta(vis_chunk)

                if "tool_calls" in delta and delta["tool_calls"]:
                    accumulator.feed_delta(delta["tool_calls"])

                if "finish_reason" in choice and choice["finish_reason"]:
                    finish_reason = choice["finish_reason"]

        vis_tail, reas_tail = think_splitter.flush()
        if reas_tail:
            reasoning_length += len(reas_tail)
            if on_reasoning_delta:
                result = on_reasoning_delta(reas_tail)
                if asyncio.iscoroutine(result):
                    await result
        if vis_tail and on_content_delta and callable(on_content_delta):
            if asyncio.iscoroutinefunction(on_content_delta):
                await on_content_delta(vis_tail)
            else:
                on_content_delta(vis_tail)

        clean_content, _ = _separate_think_tags(full_content)
        final_text = clean_content if clean_content.strip() else None

        tool_calls = codec.decode_calls(accumulator.get_tool_calls())
        if not saw_done:
            finish_reason = "stream_interrupted"
        elif tool_calls and (not finish_reason or finish_reason == "stop"):
            finish_reason = "tool_calls"
        model_label = model_label if saw_done else None
        if on_model_label:
            on_model_label(model_label)
        if structured:
            return ModelReply(
                content=final_text,
                tool_calls=tool_calls,
                finish_reason=finish_reason,
                context_truncated=context_truncated,
                usage=usage,
                reasoning_length=reasoning_length,
                stream_incomplete=not saw_done,
                model_label=model_label,
                provider_id=provider_id if saw_done else None,
                prompt_estimate=prompt_estimate if saw_done else None,
            )
        return final_text, tool_calls, finish_reason

    async def _mock_completion(
        self,
        messages: List[GatewayMessage],
        tools: Optional[List[ToolDefinition]],
        on_content_delta: Optional[Any],
    ) -> Tuple[Optional[str], List[ToolCall], str]:
        """Deterministic Mock logic for test coverage & standalone verification."""
        await asyncio.sleep(0.01)
        last_msg = messages[-1] if messages else None
        
        # 1. Check if last message was a tool result
        if last_msg and last_msg.role == "tool":
            # Synthesize final answer from tool result
            tool_content = last_msg.content or ""
            answer = f"도구 실행 결과에 따른 안내입니다: {tool_content}"
            if on_content_delta:
                await on_content_delta(answer)
            return answer, [], "stop"

        # 2. Check user prompt keywords to trigger tools
        user_text = ""
        for m in reversed(messages):
            if m.role == "user" and m.content:
                user_text = m.content
                break

        if "날짜" in user_text or "시간" in user_text or "datetime" in user_text:
            return None, [
                ToolCall(
                    id="call_datetime_01",
                    function={"name": "system.get_datetime", "arguments": json.dumps({"timezone": "Asia/Seoul"})},
                )
            ], "tool_calls"

        if any(op in user_text for op in ["계산", "+", "-", "*", "/", "sqrt"]):
            expr = "25 * 40"
            for token in user_text.split():
                if any(c in token for c in "+-*/0123456789"):
                    expr = token
                    break
            return None, [
                ToolCall(
                    id="call_math_01",
                    function={"name": "math.calculate", "arguments": json.dumps({"expression": expr})},
                )
            ], "tool_calls"

        if "개요" in user_text or "목차" in user_text or "outline" in user_text:
            return None, [
                ToolCall(
                    id="call_doc_01",
                    function={"name": "document.get_outline", "arguments": json.dumps({"doc_id": "hd2lab-guide"})},
                )
            ], "tool_calls"

        # General conversation (No tools needed)
        greeting = "안녕하세요! HD2Lab 범용 에이전트입니다. 무엇을 도와드릴까요?"
        if on_content_delta:
            await on_content_delta(greeting)
        return greeting, [], "stop"

    async def get_route_status(self, route: Optional[str] = None) -> Dict[str, Any]:
        """Fetch live readiness and model label for a route from AI Gateway."""
        target = (route or self.route or "").strip()
        if not target:
            return {"ok": False, "status_code": 400, "route": "", "error": "라우트가 지정되지 않았습니다."}
        if self.mock_mode:
            # HF02-R1 FIX-01: mock mode has no model runtime behind it, so it is never reported
            # as a ready provider.
            return {
                "ok": True,
                "status_code": 200,
                "route": target,
                "data": {"ready": False, "reason": "mock_mode", "readiness_source": "mock", "model_label": None},
            }
        url = f"{self.base_url}/internal/{target}/status"
        transport = self._get_transport()
        try:
            async with httpx.AsyncClient(
                transport=transport,
                timeout=5.0,
                trust_env=not _is_loopback_url(self.base_url),
            ) as client:
                resp = await client.get(url, headers=self._get_headers())
                if resp.status_code == 404 and target == "provider-adapter":
                    # Desktop Provider Adapter separates process /health from /limits (no Gateway /status).
                    health_resp = await client.get(f"{self.base_url}/health")
                    if health_resp.status_code != 200:
                        return {
                            "ok": False,
                            "status_code": health_resp.status_code,
                            "route": target,
                            "error": f"Desktop Provider Adapter health 오류 (HTTP {health_resp.status_code})",
                        }
                    # WO-B01-INT04-HF02-R1: fail closed. Ready only when the adapter's own ``/ready``
                    # verdict (routes.chat.ready) is true AND ``/limits`` returns a valid execution
                    # contract. A missing, malformed or mismatched ``/ready`` is Not Ready.
                    chat_readiness = _adapter_chat_readiness(await client.get(f"{self.base_url}/ready"))
                    limits_resp = await client.get(
                        f"{self.base_url}/internal/{target}/limits",
                        headers=self._get_headers(),
                    )
                    limits_data = limits_resp.json() if limits_resp.status_code == 200 else {}
                    if not isinstance(limits_data, dict):
                        limits_data = {}
                    has_limits = limits_resp.status_code == 200 and all(
                        isinstance(limits_data.get(key), int) and not isinstance(limits_data.get(key), bool)
                        and limits_data[key] > 0
                        for key in ("context_tokens", "max_output_tokens")
                    )
                    if chat_readiness is None:
                        ready, reason = False, "model_readiness_unavailable"
                    elif not chat_readiness["ready"]:
                        ready, reason = False, chat_readiness["reason"] or "model_not_ready"
                    elif not has_limits:
                        ready, reason = False, _reason_code(_response_detail(limits_resp)) or "model_contract_unavailable"
                    else:
                        ready, reason = True, None
                    reasoning_available = limits_data.get("reasoning_available")
                    return {
                        "ok": True,
                        "status_code": 200,
                        "route": target,
                        "data": {
                            "ready": ready,
                            "reason": reason,
                            "readiness_source": "adapter_ready",
                            "reasoning_available": reasoning_available if isinstance(reasoning_available, bool) else None,
                            "health": "ok",
                            "model_label": safe_model_label(limits_data.get("model_label"))
                            or safe_model_label(limits_data.get("model")),
                            "context_tokens": limits_data.get("context_tokens"),
                            "max_output_tokens": limits_data.get("max_output_tokens"),
                            "reasoning_effort": limits_data.get("reasoning_effort"),
                            "version": limits_data.get("version"),
                            "revision": limits_data.get("revision"),
                        },
                    }
                if resp.status_code != 200:
                    return {
                        "ok": False,
                        "status_code": resp.status_code,
                        "route": target,
                        "error": f"AI Gateway 응답 오류 (HTTP {resp.status_code})",
                    }
                data = resp.json()
                if not isinstance(data, dict):
                    return {"ok": False, "status_code": 502, "route": target, "error": "AI Gateway 응답 형식이 올바르지 않습니다."}
                safe_data = {
                    "ready": bool(data.get("ready")),
                    "model_label": safe_model_label(data.get("model_label")),
                    "context_tokens": data.get("context_tokens"),
                    "max_output_tokens": data.get("max_output_tokens"),
                    "reasoning_effort": data.get("reasoning_effort"),
                    "version": data.get("version"),
                    "revision": data.get("revision"),
                }
                return {"ok": True, "status_code": 200, "route": target, "data": safe_data}
        except Exception as e:
            return {"ok": False, "status_code": 503, "route": target, "error": f"AI Gateway 통신 실패: {type(e).__name__}"}

    async def rerank(
        self,
        query: str,
        documents: List[str],
        *,
        model: Optional[str] = None,
        top_n: Optional[int] = None,
        route: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Call ``POST /internal/{route}/rerank`` on the Desktop Provider Adapter or Gateway."""
        if self.mock_mode:
            return {
                "results": [{"index": idx, "relevance_score": round(1.0 / (idx + 1), 4)} for idx in range(len(documents))],
            }
        target = (route or self.route or "").strip()
        if not target:
            raise GatewayRouteNotConfigured()
        payload: Dict[str, Any] = {"query": query, "documents": list(documents)}
        if model:
            payload["model"] = model
        if top_n is not None:
            payload["top_n"] = int(top_n)
        url = f"{self.base_url}/internal/{target}/rerank"
        transport = self._get_transport()
        async with httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(30.0, connect=5.0),
            trust_env=not _is_loopback_url(self.base_url),
        ) as client:
            resp = await client.post(url, json=payload, headers=self._get_headers())
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else {"results": []}

    async def get_route_limits(self, route: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Fetch active token limits for a route from AI Gateway."""
        if self.mock_mode:
            return None
        target = (route or self.route or "").strip()
        if not target:
            return None
        url = f"{self.base_url}/internal/{target}/limits"
        transport = self._get_transport()
        try:
            async with httpx.AsyncClient(
                transport=transport,
                timeout=5.0,
                trust_env=not _is_loopback_url(self.base_url),
            ) as client:
                resp = await client.get(url, headers=self._get_headers())
                if resp.status_code != 200:
                    return None
                data = resp.json()
                if isinstance(data, dict) and "context_tokens" in data and "max_output_tokens" in data:
                    return data
        except Exception:
            return None
        return None


def _reason_code(value: Any) -> Optional[str]:
    """A machine reason code from the model runtime, or None (never free text)."""
    return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,60}", value) else None


def _response_detail(resp: httpx.Response) -> Any:
    try:
        body = resp.json()
    except ValueError:
        return None
    return body.get("detail") if isinstance(body, dict) else None


def _adapter_chat_readiness(resp: httpx.Response) -> Optional[Dict[str, Any]]:
    """Read the Desktop Provider Adapter ``/ready`` verdict for the chat route (200 or 503 body)."""
    if resp.status_code not in (200, 503):
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    routes = body.get("routes") if isinstance(body, dict) else None
    chat = routes.get("chat") if isinstance(routes, dict) else None
    if not isinstance(chat, dict) or not isinstance(chat.get("ready"), bool) or not isinstance(chat.get("assigned"), bool):
        return None
    if chat["ready"] and not chat["assigned"]:  # contradicts the DTA contract: treat as schema mismatch
        return None
    return {"ready": chat["ready"], "reason": _reason_code(chat.get("reason"))}

gateway_client = AIGatewayClient()

_beta_gateway = None
_beta_token_path = os.environ.get("AGCORE_BETA_GATEWAY_TOKEN_FILE")
if _beta_token_path:
    _beta_token = Path(_beta_token_path).read_text(encoding="utf-8").strip()
    if not _beta_token:
        raise RuntimeError("Beta Gateway credential is empty")
    _beta_gateway = AIGatewayClient(route="hd2ai-beta", token=_beta_token)


def gateway_for_service(service_id, default=None):
    if service_id == "hd2ai-beta" and _beta_gateway is not None:
        return _beta_gateway
    return gateway_client if default is None else default


def authorized_gateway_clients() -> Dict[str, AIGatewayClient]:
    """Return only AI Gateway clients for routes AGCore holds explicit credentials for."""
    clients: Dict[str, AIGatewayClient] = {}
    if gateway_client.route:
        clients[gateway_client.route] = gateway_client
    if _beta_gateway is not None and _beta_gateway.route:
        clients[_beta_gateway.route] = _beta_gateway
    return clients
