"""WO-INT-02 / WP-05~07 qualification stack (real processes, provider stand-in only at the end).

Processes
---------
* **AI Gateway** — ``gateway:create_app`` from ``AGPilot0010`` @ ``97e248b``
  (worktree ``worktrees/r3/qual-gw-07``), real FastAPI/uvicorn process on loopback.
* **AGTools** — ``app.main:app`` from ``AGPilot0006`` @ ``11cd1e6`` (real document engine).
* **AGCore** — ``app.main:app`` from this repository (``AGPilot0005`` @ the qualification base),
  its real workflow runtime, workspace/knowledge engine, checkpoint and ledger stores.

The only substitution is the **model provider** at the far end of the Gateway
(:class:`Provider`): there is no external LLM credential in this container.  Everything in
front of it (Gateway routing/policy/auth/SSE/usage, Gateway→provider HTTP, AGCore→Gateway HTTP,
AGCore↔AGTools HTTP, SQLite, filesystem, Office/PDF engines) runs for real.

Measurement helpers (:meth:`Stack.rss_kb`, :meth:`Stack.cpu_seconds`) read the real
``/proc`` entries of the spawned processes, so the numbers in the report come from the
processes that served the requests, not from estimates.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Defaults only; an explicit ``QUAL_GATEWAY_ROOT``/``QUAL_AGTOOLS_ROOT`` always wins.  When the
#: historical worktree is gone the checkout is discovered by revision (see
#: :func:`qualification.live_stack.resolve_companion_root`) instead of failing with
#: ``FileNotFoundError``.
from qualification.live_stack import (  # noqa: E402 - module constants follow the import block
    QUALIFIED_AGTOOLS_REVISION,
    QUALIFIED_GATEWAY_REVISION,
    QualificationStackUnavailable,
    resolve_companion_root,
)

_DEFAULT_GATEWAY_ROOT = Path("/workspace/worktrees/r3/qual-gw-07")
_DEFAULT_AGTOOLS_ROOT = Path("/workspace/worktrees/r3/qual-agtools-wp07")


def _resolve(name: str, default: Path, repo: str, marker: str, revision: str) -> Path:
    """Resolve at import time; a missing checkout is reported when a stack is built."""
    try:
        return resolve_companion_root(name, default, repo, marker, revision)
    except QualificationStackUnavailable as exc:
        _RESOLUTION_ERRORS.append(str(exc))
        return default


_RESOLUTION_ERRORS: List[str] = []


GATEWAY_ROOT = _resolve("QUAL_GATEWAY_ROOT", _DEFAULT_GATEWAY_ROOT, "AGPilot0010", "gateway.py", QUALIFIED_GATEWAY_REVISION)
AGTOOLS_ROOT = _resolve("QUAL_AGTOOLS_ROOT", _DEFAULT_AGTOOLS_ROOT, "AGPilot0006", "app/main.py", QUALIFIED_AGTOOLS_REVISION)

EMBEDDING_DIMENSION = 64

TRUSTED_PROXY_SECRET = "wp0507-proxy-" + hashlib.sha256(b"wp0507-proxy").hexdigest()[:24]
GATEWAY_ROUTE_TOKEN = "wp0507-gw-" + hashlib.sha256(b"wp0507-gateway").hexdigest()[:40]
GATEWAY_REGISTRY_TOKEN = "wp0507-reg-" + hashlib.sha256(b"wp0507-registry").hexdigest()[:32]
AGCORE_OFFICE_TOKEN = "wp0507-agcore-" + hashlib.sha256(b"wp0507-agcore").hexdigest()[:32]
AGTOOLS_SERVICE_TOKEN = "wp0507-agtools-" + hashlib.sha256(b"wp0507-agtools").hexdigest()[:32]
PROVIDER_KEY_PRIMARY = "provider-key-primary-" + hashlib.sha256(b"pk1").hexdigest()[:16]
PROVIDER_KEY_FALLBACK = "provider-key-fallback-" + hashlib.sha256(b"pk2").hexdigest()[:16]
PROVIDER_KEY_EMBED = "provider-key-embed-" + hashlib.sha256(b"pk3").hexdigest()[:16]

TENANT = "wp0507-tenant"
OWNER = "wp0507-owner"
OTHER_OWNER = "wp0507-owner-2"
SERVICE = "agcore-test"
OTHER_SERVICE = "hd2ai-public"

ANSWER_TEXT = "WP0507_STANDIN_ANSWER"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def deterministic_vector(text: str, dimension: int = EMBEDDING_DIMENSION) -> List[float]:
    buckets = [0.0] * dimension
    for token in re.findall(r"[0-9A-Za-z가-힣]+", (text or "").lower()):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % dimension
        buckets[index] += 1.0 if digest[4] % 2 else -1.0
    norm = math.sqrt(sum(value * value for value in buckets))
    if norm == 0:
        return [0.0] * dimension
    return [round(value / norm, 6) for value in buckets]


class Provider:
    """OpenAI-compatible provider stand-in with controllable behaviour.

    Every request is recorded (path, model, headers, body) so a test can prove what the
    Gateway actually forwarded — including that it sent the *provider* key and not the
    Gateway route token, and that a vision part reached the provider as an image part.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: List[Dict[str, Any]] = []
        self.text = ANSWER_TEXT
        self.chunks = 3
        self.chunk_delay_seconds = 0.0
        self.before_response_seconds = 0.0
        self.fail_status: Dict[str, int] = {}
        self.fail_body = {"error": {"code": "provider_unavailable", "message": "standin failure"}}
        self.cut_after_chunks: Optional[int] = None
        self.emit_tool_calls = False
        self.empty_answer = False
        self.finish_reason: Optional[str] = None
        self.usage = {"prompt_tokens": 31, "completion_tokens": 7}
        self.embed_dimension = EMBEDDING_DIMENSION
        self._server: Optional[ThreadingHTTPServer] = None

    # -- lifecycle -------------------------------------------------------------------
    def start(self) -> "Provider":
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):  # silence
                return

            def _json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                if self.path.rstrip("/").endswith("/models"):
                    self._json(200, {"data": [{"id": "fake-chat-1"}, {"id": "fake-chat-2"}, {"id": "fake-embed-1"}]})
                    return
                self._json(404, {"error": {"code": "not_found"}})

            def _write(self, data: bytes) -> bool:
                try:
                    self.wfile.write(data)
                    self.wfile.flush()
                    return True
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                    return False

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {}
                model = str(body.get("model") or "")
                record = {
                    "path": self.path,
                    "model": model,
                    "authorization": self.headers.get("authorization"),
                    "message_roles": [m.get("role") for m in body.get("messages") or []],
                    "has_image_part": any(
                        isinstance(m.get("content"), list)
                        and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
                        for m in body.get("messages") or []
                    ),
                    "stream": bool(body.get("stream")),
                    "tools": [t.get("function", {}).get("name") for t in body.get("tools") or []],
                    "max_tokens": body.get("max_tokens"),
                    "system_prompt": next(
                        (m.get("content") for m in body.get("messages") or [] if m.get("role") == "system"),
                        None,
                    ),
                }
                if self.path.endswith("/embeddings"):
                    record["input_count"] = len(body.get("input") or [])
                with provider.lock:
                    provider.calls.append(record)
                if provider.before_response_seconds:
                    time.sleep(provider.before_response_seconds)

                with provider.lock:
                    failing = provider.fail_status.get(model)
                if failing:
                    self._json(failing, provider.fail_body)
                    return

                if self.path.endswith("/embeddings"):
                    texts = body.get("input") or []
                    if isinstance(texts, str):
                        texts = [texts]
                    self._json(
                        200,
                        {
                            "object": "list",
                            "data": [
                                {"object": "embedding", "index": i, "embedding": deterministic_vector(t, provider.embed_dimension)}
                                for i, t in enumerate(texts)
                            ],
                            "model": model,
                            "usage": {"prompt_tokens": 6 * len(texts), "total_tokens": 6 * len(texts)},
                        },
                    )
                    return
                if not self.path.endswith("/chat/completions"):
                    self._json(404, {"error": {"code": "not_found"}})
                    return

                text = provider.text
                if record["has_image_part"]:
                    text = text + " VISION_IMAGE_SEEN"
                if provider.empty_answer:
                    text = ""

                if not body.get("stream"):
                    message: Dict[str, Any] = {"role": "assistant", "content": text or None}
                    finish = provider.finish_reason or "stop"
                    if provider.emit_tool_calls:
                        message["tool_calls"] = [
                            {
                                "id": "call_wp0507",
                                "type": "function",
                                "function": {"name": (record["tools"] or ["tool"])[0], "arguments": "{\"q\": \"x\"}"},
                            }
                        ]
                        finish = "tool_calls"
                    self._json(
                        200,
                        {
                            "id": "chatcmpl-wp0507",
                            "object": "chat.completion",
                            "model": model,
                            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                            "usage": {**provider.usage, "total_tokens": provider.usage["prompt_tokens"] + provider.usage["completion_tokens"]},
                        },
                    )
                    return

                # -- streaming (SSE) --------------------------------------------------
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("cache-control", "no-store")
                self.send_header("connection", "close")
                self.end_headers()
                if provider.emit_tool_calls:
                    chunk = {
                        "id": "chatcmpl-wp0507",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_wp0507",
                                            "type": "function",
                                            "function": {"name": (record["tools"] or ["tool"])[0], "arguments": "{\"q\": \"x\"}"},
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                    self._write(f"data: {json.dumps(chunk)}\n\n".encode())
                    self._write(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n')
                    self._write(b"data: [DONE]\n\n")
                    return
                pieces = _split(text, provider.chunks)
                sent = 0
                for index, piece in enumerate(pieces):
                    if provider.cut_after_chunks is not None and sent >= provider.cut_after_chunks:
                        self.close_connection = True
                        return
                    chunk = {"id": "chatcmpl-wp0507", "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
                    if provider.cut_after_chunks is not None and sent == provider.cut_after_chunks - 1:
                        self._write(f"data: {json.dumps(chunk)}\n\n".encode())
                        self.close_connection = True
                        return
                    if not self._write(f"data: {json.dumps(chunk)}\n\n".encode()):
                        return
                    sent += 1
                    if provider.chunk_delay_seconds:
                        time.sleep(provider.chunk_delay_seconds)
                finish = provider.finish_reason or "stop"
                self._write(f'data: {{"choices":[{{"index":0,"delta":{{}},"finish_reason":"{finish}"}}]}}\n\n'.encode())
                self._write(b"data: [DONE]\n\n")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    @property
    def base_url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def reset(self) -> None:
        """Back to the documented default stand-in behaviour (text included)."""
        with self.lock:
            self.calls.clear()
        self.text = ANSWER_TEXT
        self.chunks = 3
        self.chunk_delay_seconds = 0.0
        self.before_response_seconds = 0.0
        self.fail_status = {}
        self.fail_body = {"error": {"code": "provider_unavailable", "message": "standin failure"}}
        self.cut_after_chunks = None
        self.emit_tool_calls = False
        self.empty_answer = False
        self.finish_reason = None
        self.usage = {"prompt_tokens": 31, "completion_tokens": 7}
        self.embed_dimension = EMBEDDING_DIMENSION

    def chat_calls(self) -> List[Dict[str, Any]]:
        with self.lock:
            return [call for call in self.calls if call["path"].endswith("/chat/completions")]

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


def _split(text: str, pieces: int) -> List[str]:
    if not text:
        return [""]
    pieces = max(1, int(pieces))
    size = max(1, math.ceil(len(text) / pieces))
    return [text[i : i + size] for i in range(0, len(text), size)] or [text]


class Stack:
    """Gateway + AGTools + AGCore real processes plus the provider stand-in."""

    def __init__(self, root: Path, *, with_agtools: bool = True) -> None:
        if _RESOLUTION_ERRORS:
            raise QualificationStackUnavailable(" ".join(_RESOLUTION_ERRORS))
        self.root = Path(root)
        self.with_agtools = with_agtools
        self.provider = Provider()
        self.ports: Dict[str, int] = {}
        self.processes: Dict[str, subprocess.Popen] = {}
        self.logs: Dict[str, Path] = {}
        self._spawn_specs: Dict[str, Tuple[List[str], Path, Dict[str, str]]] = {}
        self._policy_kwargs: Dict[str, Any] = {}

    # -- files -----------------------------------------------------------------------
    def _write_json(self, name: str, payload: Any) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        return path

    def _legacy_policy(self, *, limits: Optional[Dict[str, Any]] = None, caps: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        route = {
            "engine": "custom",
            "model": "fakechat",
            "enabled": True,
            "context_tokens": 16384,
            "max_output_tokens": 1024,
            "version": 1,
            "persona": "WP-05~07 qualification persona.",
            "temperature": 0.2,
            "reasoning_effort": "off",
            "display_name": "WP0507 route",
            "allowed_engines": ["custom"],
            "allowed_models": ["*"],
            "history_overflow": "trim",
            "system_prompt_mode": "override",
            "allow_task_instructions": True,
            "no_think_suffix": "",
            "thinking_param_style": "none",
            "fallback_models": ["custom/fakechatb"],
            "fallback_on": ["503", "connect_error", "timeout", "429", "502"],
        }
        return {
            "schema": 3,
            "revision": 1,
            "local_models": ["qwen3:4b-instruct"],
            "routes": {SERVICE: route},
            "custom_engines": [
                {"id": "fakechat", "name": "standin primary", "base_url": self.provider.base_url, "model": "fake-chat-1", "key_ref": "fakechat"},
                {"id": "fakechatb", "name": "standin fallback", "base_url": self.provider.base_url, "model": "fake-chat-2", "key_ref": "fakechatb"},
                {"id": "fakeembed", "name": "standin embedding", "base_url": self.provider.base_url, "model": "fake-embed-1", "key_ref": "fakeembed"},
            ],
            "limits": limits or {"concurrency": 4, "timeout_seconds": 60, "keep_alive": "5m"},
        }

    @staticmethod
    def _capabilities(*, image: bool = True, tools: bool = True) -> Dict[str, Any]:
        return {
            "custom/fakechat": {"enabled": True, "text": True, "image": image, "tools": tools, "reasoning": False, "embedding": False},
            "custom/fakechatb": {"enabled": True, "text": True, "image": image, "tools": tools, "reasoning": False, "embedding": False},
            "custom/fakeembed": {"enabled": True, "text": False, "image": False, "tools": False, "reasoning": False, "embedding": True},
        }

    def write_policy(self, *, limits: Optional[Dict[str, Any]] = None, image: bool = True, tools: bool = True) -> Path:
        """Rewrite the Gateway policy (schema-7) with the product's own migration.

        ``Policies.read_snapshot`` re-reads the file on every request, so a rewrite takes
        effect for the next request without restarting the Gateway — the same file an
        operator would edit.
        """
        self._policy_kwargs = {"limits": limits, "image": image, "tools": tools}
        legacy = self._write_json("gateway/policy.legacy.json", self._legacy_policy(limits=limits))
        capability_path = self._write_json("gateway/capabilities.request.json", self._capabilities(image=image, tools=tools))
        target = self.root / "gateway/policy.json"
        code = (
            "import json, policy, profile_migration\n"
            "legacy = policy.validate(json.load(open(%r)))\n"
            "migrated = profile_migration.migrate_policy(legacy)\n"
            "migrated['model_capabilities'] = json.load(open(%r))\n"
            "json.dump(migrated, open(%r, 'w'), ensure_ascii=False, indent=1)\n"
        ) % (str(legacy), str(capability_path), str(target))
        result = subprocess.run([sys.executable, "-c", code], cwd=str(GATEWAY_ROOT), capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"gateway policy write failed: {result.stderr[-2000:]}")
        return target

    def _capability_payload(self) -> Dict[str, Any]:
        return {
            "schema": 1,
            "source": "gateway:model-capabilities",
            "policy_revision": 1,
            "embedding_models": ["custom/fakeembed"],
            "vision": {"available": True, "models": ["custom/fakechat"], "selected": "custom/fakechat"},
            "selected": {"model": "custom/fakechat", "vision": True, "vision_state": "supported", "image_input": True},
            "models": [
                {"id": "custom/fakechat", "capabilities": ["text", "vision", "image", "tools"], "vision": True, "embedding": False, "enabled": True},
                {"id": "custom/fakeembed", "capabilities": ["embedding"], "vision": False, "embedding": True, "enabled": True},
            ],
            "ocr_fallback": False,
        }

    # -- environment -----------------------------------------------------------------
    def _gateway_env(self) -> Dict[str, str]:
        self.write_policy()
        policy_dir = self.root / "gateway"
        callers = self._write_json("gateway/callers.json", {SERVICE: GATEWAY_ROUTE_TOKEN, OTHER_SERVICE: GATEWAY_ROUTE_TOKEN})
        credential = self._write_json(
            "gateway/credential.json",
            {
                "custom_keys": {
                    "fakechat": PROVIDER_KEY_PRIMARY,
                    "fakechatb": PROVIDER_KEY_FALLBACK,
                    "fakeembed": PROVIDER_KEY_EMBED,
                }
            },
        )
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/workspace"),
            "PYTHONPATH": str(GATEWAY_ROOT),
            "PYTHONUNBUFFERED": "1",
            "GATEWAY_POLICY": str(policy_dir / "policy.json"),
            "GATEWAY_PROFILE_STATE": str(policy_dir / "profile-state.json"),
            "GATEWAY_CALLERS": str(callers),
            "GATEWAY_NVIDIA_CONFIG": str(credential),
            "GATEWAY_DYNAMIC_KEYS": str(policy_dir / "custom-keys.json"),
            "GATEWAY_REGISTRY_TOKEN": GATEWAY_REGISTRY_TOKEN,
            "GATEWAY_OLLAMA_URL": "http://192.168.219.110:11434",
        }
        return env

    def _agtools_payload(self) -> Dict[str, Any]:
        return self._capability_payload()

    def _agtools_env(self) -> Dict[str, str]:
        data_dir = self.root / "agtools"
        data_dir.mkdir(parents=True, exist_ok=True)
        capability_file = self._write_json("capabilities.json", self._agtools_payload())
        return {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/workspace"),
            "PYTHONPATH": str(AGTOOLS_ROOT),
            "PYTHONUNBUFFERED": "1",
            "APP_ENV": "development",
            "HD2_DATA_DIR": str(data_dir),
            "HD2_KNOWLEDGE_DIR": str(data_dir / "knowledge"),
            "DOCUMENT_SERVICE_TOKEN": AGTOOLS_SERVICE_TOKEN,
            "AUTH_REQUIRED": "true",
            "BYPASS_AUTH_IN_DEV": "false",
            "KNOWLEDGE_ENABLED": "true",
            "KNOWLEDGE_VISION_CAPABILITY_FILE": str(capability_file),
            "KNOWLEDGE_VISION_GATEWAY_URL": f"http://127.0.0.1:{self.ports['gateway']}",
            "KNOWLEDGE_VISION_GATEWAY_ROUTE": SERVICE,
            "KNOWLEDGE_VISION_GATEWAY_TOKEN": GATEWAY_ROUTE_TOKEN,
            "KNOWLEDGE_VISION_TIMEOUT_SECONDS": "30",
        }

    def _agcore_env(self) -> Dict[str, str]:
        state = self.root / "agcore"
        state.mkdir(parents=True, exist_ok=True)
        capability_file = self.root / "capabilities.json"
        scopes = {
            "r3-office": {
                "allowed_services": [SERVICE],
                "allowed_roles": ["service"],
                "allowed_tenants": [TENANT],
                "owner_delegation": True,
                "principal_kind": "machine",
            }
        }
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/workspace"),
            "PYTHONPATH": str(REPO_ROOT),
            "PYTHONUNBUFFERED": "1",
            "AGCORE_ENV": "development",
            # Honest mode for qualification: a Gateway/provider failure must surface instead
            # of being replaced by the development mock completion (default is "true").
            "AGCORE_ALLOW_MOCK_FALLBACK": "false",
            "AGCORE_HOST": "127.0.0.1",
            "AGCORE_PORT": str(self.ports["agcore"]),
            "AGCORE_GATEWAY_URL": f"http://127.0.0.1:{self.ports['gateway']}",
            "AGCORE_GATEWAY_ROUTE": SERVICE,
            # WO-R3.2: no built-in tool-policy binding; the stack declares its own.
            "AGCORE_TOOL_POLICY_SERVICE_BINDINGS": f"{SERVICE}=admin-full,{OTHER_SERVICE}=public-safe",
            "AGCORE_GATEWAY_TOKEN": GATEWAY_ROUTE_TOKEN,
            "AGCORE_TRUSTED_PROXY_IPS": "127.0.0.1,::1",
            "AGCORE_TRUSTED_PROXY_SECRET": TRUSTED_PROXY_SECRET,
            "AGCORE_CREDENTIAL_SCOPES": json.dumps(scopes),
            "AGCORE_CREDENTIAL_SECRETS": json.dumps({"r3-office": [AGCORE_OFFICE_TOKEN]}),
            "AGCORE_CORS_ALLOW_ORIGINS": "*",
            "AGCORE_MAX_REQUEST_BODY_BYTES": str(64 * 1024 * 1024),
            "AGCORE_WORKSPACE_ENABLED": "true",
            "AGCORE_WORKSPACE_ALLOWED_SERVICES": SERVICE,
            "AGCORE_WORKSPACE_DB_PATH": str(state / "workspace.db"),
            "AGCORE_WORKSPACE_STORAGE_ROOT": str(state / "workspace-storage"),
            "AGCORE_WORKSPACE_MAX_FILE_BYTES": str(8 * 1024 * 1024),
            "AGCORE_WORKSPACE_EMBEDDING_PROVIDER": "gateway",
            "AGCORE_WORKSPACE_EMBEDDING_CAPABILITY_FILE": str(capability_file),
            "AGCORE_WORKSPACE_EMBEDDING_GATEWAY_URL": f"http://127.0.0.1:{self.ports['gateway']}",
            "AGCORE_WORKSPACE_EMBEDDING_GATEWAY_ROUTE": SERVICE,
            "AGCORE_WORKSPACE_EMBEDDING_GATEWAY_TOKEN": GATEWAY_ROUTE_TOKEN,
            "AGCORE_WORKSPACE_EMBEDDING_DIMENSION": str(EMBEDDING_DIMENSION),
            "AGCORE_WORKSPACE_AGTOOLS_URL": f"http://127.0.0.1:{self.ports['agtools']}/api/v1",
            "AGCORE_WORKSPACE_AGTOOLS_TOKEN": AGTOOLS_SERVICE_TOKEN,
            "AGCORE_WORKSPACE_WATCH_ENABLED": "false",
            "AGCORE_KNOWLEDGE_ENABLED": "true",
            "AGCORE_KNOWLEDGE_ALLOWED_SERVICES": SERVICE,
            "AGCORE_SESSION_ATTACHMENT_SERVICES": SERVICE,
            "AGCORE_AGTOOLS_ENABLED": "true",
            "AGCORE_AGTOOLS_URL": f"http://127.0.0.1:{self.ports['agtools']}/api/v1",
            "AGCORE_AGTOOLS_TOKEN": AGTOOLS_SERVICE_TOKEN,
            "AGCORE_AGTOOLS_TENANT": TENANT,
            "AGCORE_R3_OFFICE_ADAPTER": "runtime",
            "AGCORE_R3_OFFICE_AGCORE_URL": f"http://127.0.0.1:{self.ports['agcore']}",
            "AGCORE_R3_OFFICE_AGTOOLS_URL": f"http://127.0.0.1:{self.ports['agtools']}",
            "AGCORE_R3_OFFICE_AGCORE_TOKEN": AGCORE_OFFICE_TOKEN,
            "AGCORE_R3_OFFICE_AGTOOLS_TOKEN": AGTOOLS_SERVICE_TOKEN,
            "AGCORE_R3_CHECKPOINT_DB": str(state / "workflow_checkpoints.db"),
            "AGCORE_R3_LEDGER_DB": str(state / "workflow_ledger.db"),
            "AGCORE_TRAJECTORY_DB_PATH": str(state / "trajectory.db"),
            "AGCORE_ANALYSIS_DIR": str(state / "analysis"),
            "AGCORE_TOOL_POLICY_FILE": str(state / "tool_policy.json"),
            "AGCORE_RUNTIME_CONFIG_PATH": str(state / "runtime_config.json"),
            "AGCORE_R3_LLM_PLANNER": "on",
        }
        if not self.with_agtools:
            env["AGCORE_AGTOOLS_ENABLED"] = "false"
        return env

    # -- lifecycle -------------------------------------------------------------------
    def _spawn(self, name: str, args: List[str], cwd: Path, env: Dict[str, str]) -> None:
        log_path = self.root / f"{name}.log"
        self.logs[name] = log_path
        self._spawn_specs[name] = (list(args), cwd, env)
        handle = open(log_path, "ab")
        self.processes[name] = subprocess.Popen(
            args, cwd=str(cwd), env=env, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True
        )

    def _wait_http(self, name: str, url: str, *, headers: Optional[Dict[str, str]] = None, timeout: float = 90.0) -> None:
        deadline = time.time() + timeout
        last: Optional[str] = None
        while time.time() < deadline:
            process = self.processes[name]
            if process.poll() is not None:
                raise RuntimeError(f"{name} exited with {process.returncode}:\n{self.tail(name)}")
            try:
                response = httpx.get(url, headers=headers or {}, timeout=2.0)
                if response.status_code < 400:
                    return
                last = f"HTTP {response.status_code}"
            except Exception as exc:  # noqa: BLE001 - still booting
                last = type(exc).__name__
            time.sleep(0.2)
        raise RuntimeError(f"{name} did not become ready ({last}):\n{self.tail(name)}")

    def start(self) -> "Stack":
        self.root.mkdir(parents=True, exist_ok=True)
        self.provider.start()
        names = ("gateway", "agtools", "agcore") if self.with_agtools else ("gateway", "agcore")
        self.ports = {name: _free_port() for name in names}
        python = sys.executable
        self._spawn(
            "gateway",
            [python, "-m", "uvicorn", "gateway:create_app", "--factory", "--host", "127.0.0.1",
             "--port", str(self.ports["gateway"]), "--log-level", "warning"],
            GATEWAY_ROOT,
            self._gateway_env(),
        )
        self._wait_http("gateway", f"{self.url('gateway')}/health")
        if self.with_agtools:
            self._spawn(
                "agtools",
                [python, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                 "--port", str(self.ports["agtools"]), "--log-level", "warning"],
                AGTOOLS_ROOT,
                self._agtools_env(),
            )
            self._wait_http(
                "agtools", f"{self.url('agtools')}/api/v1/r3/office/capabilities", headers=self.agtools_headers()
            )
        self._spawn(
            "agcore",
            [python, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(self.ports["agcore"]), "--log-level", "warning"],
            REPO_ROOT,
            self._agcore_env(),
        )
        self._wait_http("agcore", f"{self.url('agcore')}/api/v1/health", headers=self.user_headers())
        return self

    def restart(self, name: str, *, timeout: float = 90.0) -> None:
        args, cwd, env = self._spawn_specs[name]
        process = self.processes.get(name)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
        self._spawn(name, args, cwd, env)
        if name == "gateway":
            self._wait_http(name, f"{self.url(name)}/health", timeout=timeout)
        elif name == "agtools":
            self._wait_http(
                name, f"{self.url(name)}/api/v1/r3/office/capabilities", headers=self.agtools_headers(), timeout=timeout
            )
        else:
            self._wait_http(name, f"{self.url(name)}/api/v1/health", headers=self.user_headers(), timeout=timeout)

    def kill(self, name: str, sig: int = 9) -> None:
        process = self.processes.get(name)
        if process is not None and process.poll() is None:
            try:
                os.kill(process.pid, sig)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                pass

    def stop(self) -> None:
        for name, process in list(self.processes.items()):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
        self.processes.clear()
        self.provider.stop()

    def tail(self, name: str, lines: int = 80) -> str:
        path = self.logs.get(name)
        if path is None or not path.exists():
            return ""
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])

    # -- measurement -----------------------------------------------------------------
    def pid(self, name: str) -> int:
        return int(self.processes[name].pid)

    def rss_kb(self, name: str) -> int:
        text = Path(f"/proc/{self.pid(name)}/status").read_text()
        for line in text.splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
        return 0

    def peak_rss_kb(self, name: str) -> int:
        text = Path(f"/proc/{self.pid(name)}/status").read_text()
        for line in text.splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
        return 0

    def cpu_seconds(self, name: str) -> float:
        fields = Path(f"/proc/{self.pid(name)}/stat").read_text().split()
        ticks = os.sysconf("SC_CLK_TCK")
        return (float(fields[13]) + float(fields[14])) / ticks

    def thread_count(self, name: str) -> int:
        text = Path(f"/proc/{self.pid(name)}/status").read_text()
        for line in text.splitlines():
            if line.startswith("Threads:"):
                return int(line.split()[1])
        return 0

    # -- addresses / identities ------------------------------------------------------
    def url(self, service: str) -> str:
        return f"http://127.0.0.1:{self.ports[service]}"

    def user_headers(
        self, *, owner: str = OWNER, service: str = SERVICE, role: str = "user", tenant: str = TENANT
    ) -> Dict[str, str]:
        return {
            "X-HD2Lab-User": owner,
            "X-HD2Lab-Service": service,
            "X-HD2Lab-Tenant": tenant,
            "X-HD2Lab-Role": role,
            "X-Trusted-Proxy-Secret": TRUSTED_PROXY_SECRET,
        }

    def admin_headers(
        self, *, owner: str = OWNER, service: str = SERVICE, tenant: str = TENANT
    ) -> Dict[str, str]:
        """A verified administrator caller (role + the admin scope headers the proxy sets)."""
        headers = self.user_headers(owner=owner, service=service, role="admin", tenant=tenant)
        headers["X-HD2Lab-Admin-Tenants"] = tenant
        headers["X-HD2Lab-Admin-Services"] = service
        return headers

    def agtools_headers(self, *, owner: str = OWNER, tenant: str = TENANT, scope: str = "read_write") -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {AGTOOLS_SERVICE_TOKEN}",
            "X-Owner-Id": owner,
            "X-Tenant-Id": tenant,
            "X-Access-Scope": scope,
        }

    def gateway_headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {GATEWAY_ROUTE_TOKEN}"}
