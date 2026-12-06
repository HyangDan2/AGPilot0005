"""Desktop Launcher — owns CDXPilot0007 Provider Adapter lifecycle, local auth token, and port.

Desktop topology (no Server Gateway process, no admin UI, no auth.sock):
    Local AGCore (route="provider-adapter") -> CDXPilot0007 (loopback) -> Providers
"""
from __future__ import annotations

import os
import secrets
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

import httpx


def allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class DesktopStackConfig:
    state_dir: Path
    python_executable: str = field(default_factory=lambda: sys.executable)
    adapter_port: Optional[int] = None
    adapter_token: Optional[str] = None
    agtools_port: Optional[int] = None
    agcore_port: Optional[int] = None
    agtools_root: Optional[Path] = None
    agcore_root: Optional[Path] = None
    extra_pythonpath: tuple[str, ...] = ()


class DesktopAdapterProcess:
    """Manages ``python -m provider_adapter.cli`` without any Server Gateway dependency."""

    def __init__(
        self,
        *,
        state_dir: Path,
        port: Optional[int] = None,
        token: Optional[str] = None,
        python_executable: str = sys.executable,
        extra_pythonpath: tuple[str, ...] = (),
    ) -> None:
        self.state_dir = Path(state_dir)
        self.port = int(port) if port else allocate_loopback_port()
        self.token = token or secrets.token_urlsafe(32)
        self.python_executable = python_executable
        self.extra_pythonpath = extra_pythonpath
        self.registry_path = self.state_dir / "provider-registry.json"
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._proc: Optional[subprocess.Popen] = None
        self._log_file = None

    def _build_env(self) -> Dict[str, str]:
        env = dict(os.environ)
        # Never leak Server Gateway checkout or server Ollama env into Desktop shipping runtime.
        for forbidden in (
            "PROVIDER_ADAPTER_GATEWAY_ROOT",
            "GATEWAY_OLLAMA_URL",
            "AGCORE_GATEWAY_SOCKET",
        ):
            env.pop(forbidden, None)
        env["PROVIDER_ADAPTER_TOKEN"] = self.token
        env["PROVIDER_ADAPTER_REGISTRY_PATH"] = str(self.registry_path)
        if self.extra_pythonpath:
            existing = env.get("PYTHONPATH", "")
            parts = list(self.extra_pythonpath) + ([existing] if existing else [])
            env["PYTHONPATH"] = os.pathsep.join(parts)
        return env

    def start(self, *, timeout_seconds: float = 20.0) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self.state_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            self.python_executable,
            "-m",
            "provider_adapter.cli",
            "--port",
            str(self.port),
            "--registry",
            str(self.registry_path),
        ]
        self._log_file = open(self.state_dir / "provider-adapter.log", "ab")
        self._proc = subprocess.Popen(
            cmd,
            env=self._build_env(),
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
        )
        self.wait_healthy(timeout_seconds=timeout_seconds)

    def wait_healthy(self, *, timeout_seconds: float = 20.0) -> Dict[str, object]:
        deadline = time.monotonic() + timeout_seconds
        last_err = ""
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                raise RuntimeError(f"provider_adapter_exited:{self._proc.returncode}")
            try:
                resp = httpx.get(f"{self.base_url}/health", timeout=2.0, trust_env=False)
                if resp.status_code == 200:
                    return resp.json()
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(0.15)
        raise TimeoutError(f"provider_adapter_health_timeout: {last_err}")

    def limits(self) -> Optional[Dict[str, object]]:
        """Read limits separately from /health (health is never a model qualification verdict)."""
        resp = httpx.get(
            f"{self.base_url}/internal/provider-adapter/limits",
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=5.0,
            trust_env=False,
        )
        if resp.status_code != 200:
            return None
        return resp.json()

    def agcore_env(self) -> Dict[str, str]:
        """Environment variables binding Local AGCore directly to this Desktop Provider Adapter."""
        return {
            "AGCORE_GATEWAY_URL": self.base_url,
            "AGCORE_GATEWAY_ROUTE": "provider-adapter",
            "AGCORE_GATEWAY_TOKEN": self.token,
            "AGCORE_GATEWAY_SOCKET": str(self.state_dir / "no-gateway.sock"),
        }

    def stop(self, *, timeout_seconds: float = 10.0) -> None:
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=timeout_seconds)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=5.0)
            self._proc = None
        if self._log_file is not None:
            try:
                self._log_file.close()
            finally:
                self._log_file = None


class DesktopStackLauncher:
    """Coordinates Desktop Adapter + AGTools + Local AGCore without any Server Gateway process."""

    def __init__(self, config: DesktopStackConfig) -> None:
        self.config = config
        self.adapter = DesktopAdapterProcess(
            state_dir=config.state_dir / "adapter",
            port=config.adapter_port,
            token=config.adapter_token,
            python_executable=config.python_executable,
            extra_pythonpath=config.extra_pythonpath,
        )
        self.agtools_port = int(config.agtools_port) if config.agtools_port else allocate_loopback_port()
        self.agtools_token = "agtools-" + secrets.token_hex(16)
        self.agcore_port = int(config.agcore_port) if config.agcore_port else allocate_loopback_port()
        self._children: list[tuple[str, subprocess.Popen, object]] = []

    @property
    def agtools_url(self) -> str:
        return f"http://127.0.0.1:{self.agtools_port}"

    @property
    def agcore_url(self) -> str:
        return f"http://127.0.0.1:{self.agcore_port}"

    def start(self, *, timeout_seconds: float = 30.0) -> Dict[str, str]:
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        self.adapter.start(timeout_seconds=timeout_seconds)
        if self.config.agtools_root is not None:
            self._start_agtools(timeout_seconds=timeout_seconds)
        if self.config.agcore_root is not None:
            self._start_agcore(timeout_seconds=timeout_seconds)
        return {
            "adapter_url": self.adapter.base_url,
            "agtools_url": self.agtools_url,
            "agcore_url": self.agcore_url,
            "route": "provider-adapter",
        }

    def _start_agtools(self, *, timeout_seconds: float) -> None:
        st = self.config.state_dir / "agtools"
        st.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env.update(
            {
                "APP_ENV": "development",
                "HD2_DATA_DIR": str(st),
                "HD2_KNOWLEDGE_DIR": str(st / "knowledge"),
                "DOCUMENT_SERVICE_TOKEN": self.agtools_token,
                "PYTHONPATH": str(self.config.agtools_root),
            }
        )
        log = open(st / "agtools.log", "ab")
        proc = subprocess.Popen(
            [
                self.config.python_executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.agtools_port),
            ],
            cwd=str(self.config.agtools_root),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self._children.append(("agtools", proc, log))
        self._wait_url(f"{self.agtools_url}/", proc, timeout_seconds)

    def _start_agcore(self, *, timeout_seconds: float) -> None:
        st = self.config.state_dir / "agcore"
        st.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env.update(self.adapter.agcore_env())
        env.update(
            {
                "AGCORE_ENV": "development",
                "AGCORE_STATE_DIR": str(st),
                "AGCORE_RUNTIME_CONFIG_PATH": str(st / "runtime_config.json"),
                "AGCORE_TRAJECTORY_DB_PATH": str(st / "trajectory.db"),
                "AGCORE_ANALYSIS_DIR": str(st / "analysis"),
                "AGCORE_CANVAS_DATA_DIR": str(st / "canvas"),
                "AGCORE_WORKSPACE_DB_PATH": str(st / "workspace" / "workspace.db"),
                "AGCORE_WORKSPACE_STORAGE_ROOT": str(st / "workspace" / "storage"),
                "AGCORE_WORKSPACE_ALLOWED_ROOTS": str(st / "workspace" / "roots"),
                "AGCORE_AGTOOLS_ENABLED": "true",
                "AGCORE_AGTOOLS_URL": f"{self.agtools_url}/api/v1",
                "AGCORE_AGTOOLS_TOKEN": self.agtools_token,
                "AGCORE_WORKSPACE_AGTOOLS_URL": f"{self.agtools_url}/api/v1",
                "AGCORE_WORKSPACE_AGTOOLS_TOKEN": self.agtools_token,
                "AGCORE_DEFAULT_SERVICE": "provider-adapter",
                "AGCORE_TOOL_POLICY_SERVICE_BINDINGS": "provider-adapter=admin-full",
                "AGCORE_ALLOW_MOCK_FALLBACK": "false",
                "PYTHONPATH": str(self.config.agcore_root),
            }
        )
        log = open(st / "agcore.log", "ab")
        proc = subprocess.Popen(
            [
                self.config.python_executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.agcore_port),
            ],
            cwd=str(self.config.agcore_root),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self._children.append(("agcore", proc, log))
        self._wait_url(f"{self.agcore_url}/api/v1/health", proc, timeout_seconds)

    @staticmethod
    def _wait_url(url: str, proc: subprocess.Popen, timeout_seconds: float) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"child_exited:{url}:{proc.returncode}")
            try:
                resp = httpx.get(url, timeout=2.0, trust_env=False)
                if resp.status_code == 200:
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.2)
        raise TimeoutError(f"child_health_timeout:{url}")

    def stop(self) -> None:
        for _name, proc, log in reversed(self._children):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5.0)
            try:
                log.close()
            except Exception:  # noqa: BLE001
                pass
        self._children.clear()
        self.adapter.stop()
