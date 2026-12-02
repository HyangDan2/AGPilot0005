"""WO-INT-02 / WP-02: a real three-process qualification stack.

This module builds the integration environment the work order asks for and nothing about
it is a wire double:

* **AI Gateway** — the real ``gateway:create_app`` FastAPI process (AGPilot0010).
* **AGTools** — the real ``app.main:app`` FastAPI process (AGPilot0006).
* **AGCore** — the real ``app.main:app`` FastAPI process (AGPilot0005) with its LangGraph
  workflow runtime.

Each runs under its own ``uvicorn`` process, on its own loopback port, with an independent
workspace store, knowledge store, checkpoint DB, execution-ledger DB and trajectory DB.

The only permitted substitution (the work order allows exactly this) is the *model provider*
upstream of the Gateway: there is no external LLM/OpenAI credential in this container, so
``FakeProvider`` stands in for the OpenAI-compatible provider at the far end of the Gateway.
Everything in front of it — Gateway routing/policy/authentication, Gateway→provider HTTP,
AGCore→Gateway HTTP, AGCore↔AGTools HTTP, SQLite, filesystem, Office engines — executes for
real.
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
from typing import Any, Dict, List, Optional

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_AGTOOLS_ROOT = Path("/workspace/worktrees/r3/qual-live-agtools")
DEFAULT_GATEWAY_ROOT = Path("/workspace/worktrees/r3/qual-live-gateway")

#: Where a checkout of each companion repository normally lives in this workspace.  A stale
#: default path used to make `pytest` die with ``FileNotFoundError`` during fixture setup when
#: the work order's temporary worktrees had already been cleaned up.  Resolution is now
#: explicit: the environment variable, then the historical default, then a live clone under
#: /workspace/repos, then the r3 worktrees; when none of them is a checkout, the fixture
#: skips with instructions instead of failing the run.
REPO_SEARCH_ROOTS = (
    Path("/workspace/repos"),
    Path("/workspace/worktrees/r3"),
)


def _looks_like_checkout(path: Path, marker: str) -> bool:
    try:
        return (path / marker).exists()
    except OSError:
        return False


def _git_head(path: Path) -> Optional[str]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=15, check=False,
        )
        return (completed.stdout or "").strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


class QualificationStackUnavailable(RuntimeError):
    """The real three-process qualification cannot run here (never a bare FileNotFoundError)."""


#: The companion revisions this qualification was written and qualified against.
QUALIFIED_AGTOOLS_REVISION = "fd12642"
QUALIFIED_GATEWAY_REVISION = "97e248b"


def resolve_companion_root(
    env_var: str, default_path: Path, repo_name: str, marker: str, revision: str
) -> Path:
    """Find a usable checkout of a companion repository at the qualified revision.

    An explicitly set environment variable always wins (the operator says which checkout the
    run should use).  A discovered path is only accepted when its ``HEAD`` is the revision
    this suite was qualified against - otherwise the suite would silently test different code
    and report someone else's defects.
    """
    explicit = (os.environ.get(env_var) or "").strip()
    if explicit:
        candidate = Path(explicit)
        if not _looks_like_checkout(candidate, marker):
            raise QualificationStackUnavailable(
                f"{env_var}={explicit} is not a {repo_name} checkout (missing {marker})."
            )
        return candidate

    discovered: List[tuple[Path, Optional[str]]] = []
    for candidate in [default_path, *[base / repo_name for base in REPO_SEARCH_ROOTS]]:
        if not _looks_like_checkout(candidate, marker):
            continue
        head = _git_head(candidate)
        if head and head.startswith(revision):
            return candidate
        discovered.append((candidate, head))

    seen = ", ".join(f"{path}@{head or 'unknown'}" for path, head in discovered) or "none"
    raise QualificationStackUnavailable(
        f"No {repo_name} checkout at {revision} was found (searched: {env_var}, {default_path}, "
        f"{', '.join(str(base / repo_name) for base in REPO_SEARCH_ROOTS)}; found: {seen}). "
        f"Create one with `git -C /workspace/repos/{repo_name} worktree add /tmp/{repo_name} "
        f"--detach {revision}` and set {env_var} to it, or run without the live stack suites."
    )

EMBEDDING_DIMENSION = 64

#: One shared secret for every "browser behind nginx" call in the suite (the trusted proxy
#: path).  The Gateway route token, the AGCore office credential and the AGTools service
#: token are deliberately *different* values: a call that borrows another service's secret
#: must fail, and that is a test.
TRUSTED_PROXY_SECRET = "qual-proxy-" + hashlib.sha256(b"wp02-04-proxy").hexdigest()[:24]
GATEWAY_ROUTE_TOKEN = "qual-gw-" + hashlib.sha256(b"wp02-04-gateway").hexdigest()[:40]
AGCORE_OFFICE_TOKEN = "qual-agcore-" + hashlib.sha256(b"wp02-04-agcore").hexdigest()[:36]
AGTOOLS_SERVICE_TOKEN = "qual-agtools-" + hashlib.sha256(b"wp02-04-agtools").hexdigest()[:36]
GATEWAY_REGISTRY_TOKEN = "qual-registry-" + hashlib.sha256(b"wp02-04-registry").hexdigest()[:36]

TENANT = "qual-tenant"
OWNER = "qual-owner"
SERVICE = "agcore-test"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _vector(text: str, dimension: int = EMBEDDING_DIMENSION) -> List[float]:
    """Deterministic bag-of-words hashing embedding.

    A real model would do better; this stands in for the *provider*, and it keeps the
    property the search tests rely on: texts that share terms are close, texts that do not
    are far apart.
    """

    buckets = [0.0] * dimension
    for token in re.findall(r"[0-9A-Za-z가-힣]+", text.lower()):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % dimension
        sign = 1.0 if digest[4] % 2 else -1.0
        buckets[index] += sign
    norm = math.sqrt(sum(value * value for value in buckets))
    if norm == 0:
        return [0.0] * dimension
    return [round(value / norm, 6) for value in buckets]


class FakeProvider:
    """OpenAI-compatible model provider standing in for an external LLM API.

    Not part of the product: it is the far end of the Gateway's provider hop.  It records
    every call (path, auth header, model) so tests can prove the Gateway really forwarded the
    request and that no provider credential leaked.
    """

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.chat_text = "QUALIFICATION_MODEL_ANSWER"
        self.fail_embeddings = False
        self.fail_chat = False
        self.dimension = EMBEDDING_DIMENSION
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle ------------------------------------------------------------------
    def start(self) -> "FakeProvider":
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):  # noqa: D401 - silence the default logger
                return

            def _send(self, status: int, payload: Dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802 - stdlib naming
                if self.path.rstrip("/") in ("/v1/models", "/models"):
                    self._send(200, {"data": [{"id": "fake-chat-1"}, {"id": "fake-embed-1"}]})
                    return
                self._send(404, {"error": {"code": "not_found"}})

            def do_POST(self):  # noqa: N802 - stdlib naming
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {}
                provider.requests.append(
                    {
                        "path": self.path,
                        "authorization": self.headers.get("authorization"),
                        "model": body.get("model"),
                        "body": body,
                    }
                )
                if self.path.endswith("/embeddings"):
                    if provider.fail_embeddings:
                        self._send(500, {"error": {"code": "provider_unavailable"}})
                        return
                    texts = body.get("input")
                    if isinstance(texts, str):
                        texts = [texts]
                    vectors = [_vector(str(text), provider.dimension) for text in (texts or [])]
                    self._send(
                        200,
                        {
                            "object": "list",
                            "data": [
                                {"object": "embedding", "index": index, "embedding": vector}
                                for index, vector in enumerate(vectors)
                            ],
                            "model": body.get("model"),
                            "usage": {"prompt_tokens": 8 * len(vectors), "total_tokens": 8 * len(vectors)},
                        },
                    )
                    return
                if self.path.endswith("/chat/completions"):
                    if provider.fail_chat:
                        self._send(503, {"error": {"code": "provider_unavailable"}})
                        return
                    text = provider.chat_text
                    if body.get("stream"):
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        for piece in (text[: max(1, len(text) // 2)], text[max(1, len(text) // 2) :]):
                            chunk = {
                                "id": "chatcmpl-fake",
                                "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
                            }
                            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        self.wfile.write(
                            b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                        )
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                        return
                    self._send(
                        200,
                        {
                            "id": "chatcmpl-fake",
                            "object": "chat.completion",
                            "model": body.get("model"),
                            "choices": [
                                {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
                            ],
                            "usage": {"prompt_tokens": 32, "completion_tokens": 8, "total_tokens": 40},
                        },
                    )
                    return
                self._send(404, {"error": {"code": "not_found"}})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    @property
    def base_url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def restart(self, name: str, *, timeout: float = 90.0) -> None:
        """Stop and start one service again with the environment it booted with.

        Used by tests that change a deployment file the service reads at boot (the Gateway
        capability snapshot): a real restart is what a deployment does, so the test does the
        same instead of patching a live object.
        """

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
                name,
                f"{self.url(name)}/api/v1/r3/office/capabilities",
                headers=self.agtools_headers(),
                timeout=timeout,
            )
        else:
            self._wait_http(name, f"{self.url(name)}/api/v1/health", headers=self.user_headers(), timeout=timeout)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


class LiveStack:
    """The three real processes plus the stores they own."""

    def __init__(self, root: Path, *, agtools_root: Optional[Path] = None, gateway_root: Optional[Path] = None):
        self.root = Path(root)
        self.agcore_root = REPO_ROOT
        self.agtools_root = Path(
            agtools_root
            or resolve_companion_root(
                "QUAL_AGTOOLS_ROOT", DEFAULT_AGTOOLS_ROOT, "AGPilot0006", "app/main.py", QUALIFIED_AGTOOLS_REVISION
            )
        )
        self.gateway_root = Path(
            gateway_root
            or resolve_companion_root(
                "QUAL_GATEWAY_ROOT", DEFAULT_GATEWAY_ROOT, "AGPilot0010", "gateway.py", QUALIFIED_GATEWAY_REVISION
            )
        )
        self.provider = FakeProvider()
        self.ports: Dict[str, int] = {}
        self.processes: Dict[str, subprocess.Popen] = {}
        self.logs: Dict[str, Path] = {}
        self.credentials = {
            "trusted_proxy_secret": TRUSTED_PROXY_SECRET,
            "gateway_route_token": GATEWAY_ROUTE_TOKEN,
            "agcore_office_token": AGCORE_OFFICE_TOKEN,
            "agtools_service_token": AGTOOLS_SERVICE_TOKEN,
        }

    # -- files ----------------------------------------------------------------------
    def _write_json(self, name: str, payload: Any) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        return path

    def _gateway_policy(self) -> Dict[str, Any]:
        route = {
            "engine": "custom",
            "model": "fakechat",
            "enabled": True,
            "context_tokens": 32768,
            "max_output_tokens": 4096,
            "version": 1,
            "persona": "Qualification persona: answer briefly and factually.",
            "temperature": 0.2,
            "reasoning_effort": "off",
            "display_name": "Qualification Route",
            "allowed_engines": ["custom"],
            "allowed_models": ["*"],
            "history_overflow": "trim",
            "system_prompt_mode": "override",
            "allow_task_instructions": True,
            "no_think_suffix": "",
            "thinking_param_style": "none",
            "fallback_models": [],
            "fallback_on": ["503", "connect_error", "timeout", "429", "502"],
        }
        return {
            "schema": 3,
            "revision": 1,
            "local_models": ["qwen3:4b-instruct"],
            "routes": {SERVICE: route},
            "custom_engines": [
                {
                    "id": "fakechat",
                    "name": "Qualification chat provider",
                    "base_url": self.provider.base_url,
                    "model": "fake-chat-1",
                    "key_ref": "fakechat",
                },
                {
                    "id": "fakeembed",
                    "name": "Qualification embedding provider",
                    "base_url": self.provider.base_url,
                    "model": "fake-embed-1",
                    "key_ref": "fakeembed",
                },
            ],
            "limits": {"concurrency": 4, "timeout_seconds": 60, "keep_alive": "5m"},
            "model_capabilities": {
                "custom/fakechat": {
                    "enabled": True,
                    "text": True,
                    "image": True,
                    "tools": True,
                    "reasoning": False,
                    "embedding": False,
                    "context_tokens": 32768,
                    "max_output_tokens": 4096,
                },
                "custom/fakeembed": {
                    "enabled": True,
                    "text": False,
                    "image": False,
                    "tools": False,
                    "reasoning": False,
                    "embedding": True,
                    "context_tokens": 8192,
                    "max_output_tokens": 256,
                },
            },
        }

    def _capability_payload(self) -> Dict[str, Any]:
        """The Gateway-owned capability snapshot both AGTools and AGCore read.

        Same shape the Gateway serves at ``/admin/ai-gateway/api/capabilities``; here it is
        materialised once at boot so both services read one identical file.
        """

        return {
            "schema": 1,
            "source": "gateway:model-capabilities",
            "policy_revision": 1,
            "embedding_models": ["custom/fakeembed"],
            "vision": {"available": True, "models": ["custom/fakechat"], "selected": "custom/fakechat"},
            "selected": {
                "model": "custom/fakechat",
                "vision": True,
                "vision_state": "supported",
                "image_input": True,
            },
            "models": [
                {
                    "id": "custom/fakechat",
                    "capabilities": ["text", "vision", "image", "tools"],
                    "vision": True,
                    "embedding": False,
                    "enabled": True,
                },
                {
                    "id": "custom/fakeembed",
                    "capabilities": ["embedding"],
                    "vision": False,
                    "embedding": True,
                    "enabled": True,
                },
            ],
            "ocr_fallback": False,
        }

    # -- environment ----------------------------------------------------------------
    def _migrate_gateway_policy(self, legacy: Path, target: Path, capabilities: Dict[str, Any]) -> None:
        """Let the Gateway's own migration produce its schema-7 policy document.

        The Gateway only boots from a profile policy (schema 7) or migrates a legacy one on
        read; hand-writing the profile/preset graph would be a second implementation of a
        product rule, so the product's own ``migrate_policy`` runs as a one-shot subprocess.
        """

        code = (
            "import json, policy, profile_migration\n"
            "src, dst, caps = %r, %r, %r\n"
            "legacy = policy.validate(json.load(open(src)))\n"
            "migrated = profile_migration.migrate_policy(legacy)\n"
            "migrated['model_capabilities'] = caps\n"
            "json.dump(migrated, open(dst, 'w'), ensure_ascii=False, indent=1)\n"
        ) % (str(legacy), str(target), capabilities)
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=str(self.gateway_root), capture_output=True, text=True
        )
        if result.returncode != 0:
            raise RuntimeError(f"gateway policy migration failed: {result.stderr[-2000:]}")

    def _gateway_env(self) -> Dict[str, str]:
        policy_dir = self.root / "gateway"
        policy_dir.mkdir(parents=True, exist_ok=True)
        raw = self._gateway_policy()
        capabilities = raw.pop("model_capabilities")
        legacy = self._write_json("gateway/policy.legacy.json", raw)
        policy = policy_dir / "policy.json"
        self._migrate_gateway_policy(legacy, policy, capabilities)
        callers = self._write_json("gateway/callers.json", {SERVICE: GATEWAY_ROUTE_TOKEN})
        credential = self._write_json(
            "gateway/credential.json",
            {"custom_keys": {"fakechat": "provider-key-chat", "fakeembed": "provider-key-embed"}},
        )
        dynamic = policy_dir / "custom-keys.json"
        env = dict(os.environ)
        env.update(
            {
                "PYTHONPATH": str(self.gateway_root),
                "GATEWAY_POLICY": str(policy),
            "GATEWAY_PROFILE_STATE": str(policy_dir / "profile-state.json"),
                "GATEWAY_CALLERS": str(callers),
                "GATEWAY_NVIDIA_CONFIG": str(credential),
                "GATEWAY_DYNAMIC_KEYS": str(dynamic),
                "GATEWAY_REGISTRY_TOKEN": GATEWAY_REGISTRY_TOKEN,
                "GATEWAY_OLLAMA_URL": "http://192.168.219.110:11434",
            }
        )
        return env

    def _agtools_env(self) -> Dict[str, str]:
        data_dir = self.root / "agtools"
        data_dir.mkdir(parents=True, exist_ok=True)
        capability_file = self._write_json("capabilities.json", self._capability_payload())
        env = dict(os.environ)
        env.update(
            {
                "PYTHONPATH": str(self.agtools_root),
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
        )
        return env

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
        secrets = {"r3-office": [AGCORE_OFFICE_TOKEN]}
        env = dict(os.environ)
        env.update(
            {
                "PYTHONPATH": str(self.agcore_root),
                "AGCORE_ENV": "development",
                # Honest stack: a Gateway failure must surface, never a canned completion (QP-18).
                "AGCORE_ALLOW_MOCK_FALLBACK": "false",
                "AGCORE_HOST": "127.0.0.1",
                "AGCORE_PORT": str(self.ports["agcore"]),
                # model provider: through the real Gateway
                "AGCORE_GATEWAY_URL": f"http://127.0.0.1:{self.ports['gateway']}",
                "AGCORE_GATEWAY_ROUTE": SERVICE,
                # WO-R3.2: no built-in tool-policy binding; the stack declares its own.
                "AGCORE_TOOL_POLICY_SERVICE_BINDINGS": f"{SERVICE}=admin-full",
                "AGCORE_GATEWAY_TOKEN": GATEWAY_ROUTE_TOKEN,
                # caller identity: verified trusted proxy (the nginx contract) + one machine
                # credential used by the R3 office adapter for the AGCore half.
                "AGCORE_TRUSTED_PROXY_IPS": "127.0.0.1,::1",
                "AGCORE_TRUSTED_PROXY_SECRET": TRUSTED_PROXY_SECRET,
                "AGCORE_CREDENTIAL_SCOPES": json.dumps(scopes),
                "AGCORE_CREDENTIAL_SECRETS": json.dumps(secrets),
                "AGCORE_CORS_ALLOW_ORIGINS": "*",
                # workspace + knowledge engines (independent store for this qualification)
                "AGCORE_WORKSPACE_ENABLED": "true",
                "AGCORE_WORKSPACE_DB_PATH": str(state / "workspace.db"),
                "AGCORE_WORKSPACE_STORAGE_ROOT": str(state / "workspace-storage"),
                # managed-folder workspaces must live in the stack's state, not the repo's data/
                "AGCORE_WORKSPACE_ALLOWED_ROOTS": str(state / "workspace-roots"),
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
                # AGTools as the document parser / office capability owner
                "AGCORE_AGTOOLS_ENABLED": "true",
                "AGCORE_AGTOOLS_URL": f"http://127.0.0.1:{self.ports['agtools']}/api/v1",
                "AGCORE_AGTOOLS_TOKEN": AGTOOLS_SERVICE_TOKEN,
                "AGCORE_AGTOOLS_TENANT": TENANT,
                # R3 office adapter, one root + one credential per owning service
                "AGCORE_R3_OFFICE_ADAPTER": "runtime",
                "AGCORE_R3_OFFICE_AGCORE_URL": f"http://127.0.0.1:{self.ports['agcore']}",
                "AGCORE_R3_OFFICE_AGTOOLS_URL": f"http://127.0.0.1:{self.ports['agtools']}",
                "AGCORE_R3_OFFICE_AGCORE_TOKEN": AGCORE_OFFICE_TOKEN,
                "AGCORE_R3_OFFICE_AGTOOLS_TOKEN": AGTOOLS_SERVICE_TOKEN,
                # independent checkpoint / execution ledger / trajectory stores
                "AGCORE_R3_CHECKPOINT_DB": str(state / "workflow_checkpoints.db"),
                "AGCORE_R3_LEDGER_DB": str(state / "workflow_ledger.db"),
                "AGCORE_TRAJECTORY_DB_PATH": str(state / "trajectory.db"),
                "AGCORE_ANALYSIS_DIR": str(state / "analysis"),
                # WO-R33: Library overlay, product memory, learning proposals, verification evidence
                "AGCORE_STATE_DIR": str(state),
                "AGCORE_TOOL_POLICY_FILE": str(state / "tool_policy.json"),
                "AGCORE_RUNTIME_CONFIG_PATH": str(state / "runtime_config.json"),
                # the LLM planner is on: the Gateway hop is real, the provider is the stand-in
                "AGCORE_R3_LLM_PLANNER": "on",
                "AGCORE_MAX_REQUEST_BODY_BYTES": str(16 * 1024 * 1024),
            }
        )
        return env

    # -- lifecycle ------------------------------------------------------------------
    def _spawn(self, name: str, args: List[str], cwd: Path, env: Dict[str, str]) -> None:
        log_path = self.root / f"{name}.log"
        self.logs[name] = log_path
        self._spawn_specs = getattr(self, "_spawn_specs", {})
        self._spawn_specs[name] = (list(args), cwd, env)
        handle = open(log_path, "ab")
        self.processes[name] = subprocess.Popen(
            args,
            cwd=str(cwd),
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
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
            time.sleep(0.25)
        raise RuntimeError(f"{name} did not become ready ({last}):\n{self.tail(name)}")

    def tail(self, name: str, lines: int = 60) -> str:
        path = self.logs.get(name)
        if path is None or not path.exists():
            return ""
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])

    def start(self) -> "LiveStack":
        self.root.mkdir(parents=True, exist_ok=True)
        self.provider.start()
        self.ports = {name: _free_port() for name in ("gateway", "agtools", "agcore")}
        python = sys.executable
        self._spawn(
            "gateway",
            [python, "-m", "uvicorn", "gateway:create_app", "--factory", "--host", "127.0.0.1", "--port", str(self.ports["gateway"]), "--log-level", "warning"],
            self.gateway_root,
            self._gateway_env(),
        )
        self._spawn(
            "agtools",
            [python, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.ports["agtools"]), "--log-level", "warning"],
            self.agtools_root,
            self._agtools_env(),
        )
        self._spawn(
            "agcore",
            [python, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.ports["agcore"]), "--log-level", "warning"],
            self.agcore_root,
            self._agcore_env(),
        )
        self._wait_http("gateway", f"{self.url('gateway')}/health")
        self._wait_http(
            "agtools",
            f"{self.url('agtools')}/api/v1/r3/office/capabilities",
            headers=self.agtools_headers(),
        )
        self._wait_http(
            "agcore",
            f"{self.url('agcore')}/api/v1/health",
            headers=self.user_headers(),
        )
        return self

    def restart(self, name: str, *, timeout: float = 90.0) -> None:
        """Stop and start one service again with the environment it booted with.

        Used by tests that change a deployment file the service reads at boot (the Gateway
        capability snapshot): a real restart is what a deployment does, so the test does the
        same instead of patching a live object.
        """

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
                name,
                f"{self.url(name)}/api/v1/r3/office/capabilities",
                headers=self.agtools_headers(),
                timeout=timeout,
            )
        else:
            self._wait_http(name, f"{self.url(name)}/api/v1/health", headers=self.user_headers(), timeout=timeout)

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

    # -- addresses / identities -----------------------------------------------------
    def url(self, service: str) -> str:
        return f"http://127.0.0.1:{self.ports[service]}"

    def user_headers(
        self,
        *,
        owner: str = OWNER,
        service: str = SERVICE,
        role: str = "user",
        tenant: str = TENANT,
    ) -> Dict[str, str]:
        """A real nginx-fronted user call: the trusted-proxy contract, with its secret."""

        return {
            "X-HD2Lab-User": owner,
            "X-HD2Lab-Service": service,
            "X-HD2Lab-Tenant": tenant,
            "X-HD2Lab-Role": role,
            "X-Trusted-Proxy-Secret": TRUSTED_PROXY_SECRET,
        }

    def agtools_headers(self, *, owner: str = OWNER, tenant: str = TENANT, scope: str = "read_write") -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {AGTOOLS_SERVICE_TOKEN}",
            "X-Owner-Id": owner,
            "X-Tenant-Id": tenant,
            "X-Access-Scope": scope,
        }

    def agcore_machine_headers(self, *, owner: str = OWNER, tenant: str = TENANT) -> Dict[str, str]:
        """The R3 office adapter's machine credential (the AGCore half)."""

        return {
            "X-Service-Token": AGCORE_OFFICE_TOKEN,
            "X-HD2Lab-User": owner,
            "X-HD2Lab-Service": SERVICE,
            "X-HD2Lab-Tenant": tenant,
            "X-HD2Lab-Role": "service",
        }

    def gateway_headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {GATEWAY_ROUTE_TOKEN}"}
