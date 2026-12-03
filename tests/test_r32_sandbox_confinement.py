"""WO-R3.2 item 2: a real sandboxed Python child starts, and still cannot read or connect.

Runs on every host whose probe reports read confinement (Linux bwrap, macOS sandbox-exec).
Before WO-R3.2 the macOS profile aborted every Python child (SIGABRT) because the root
directory entry and the interpreter's base ``lib`` were unreadable, so stdio MCP never worked
on macOS; widening the profile must not open the protected paths.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.workflow.isolation import build_sandboxed_argv, probe_sandbox
from tests.conftest import SANDBOX_HOST

REPO_ROOT = Path(__file__).resolve().parents[1]

CHILD = r'''
import json, socket, sys
out = {"stdlib": __import__("decimal").Decimal("1.5") * 2 == 3}
for name, path in (("repo_file", sys.argv[1]), ("secret", sys.argv[2])):
    try:
        open(path, "rb").read(1)
        out[name] = "readable"
    except OSError as exc:
        out[name] = type(exc).__name__
try:
    socket.create_connection(("1.1.1.1", 53), timeout=2).close()
    out["network"] = "connected"
except OSError as exc:
    out["network"] = type(exc).__name__
open("written.txt", "w").write("ok")
out["workdir_write"] = open("written.txt").read() == "ok"
print(json.dumps(out))
'''


@pytest.mark.skipif(not SANDBOX_HOST, reason="needs a read-confining sandbox (bwrap or sandbox-exec)")
def test_sandboxed_python_runs_but_cannot_read_protected_paths_or_connect(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    # A private file outside every exposed path (the QA account on the Pi has no home directory).
    secret = tmp_path / "private" / "credential.txt"
    secret.parent.mkdir()
    secret.write_text("secret", encoding="utf-8")
    try:
        argv = build_sandboxed_argv(
            probe_sandbox(refresh=True), sys.executable,
            ["-I", "-c", CHILD, str(REPO_ROOT / "app" / "config.py"), str(secret)], workdir=str(work),
        )
        done = subprocess.run(argv, cwd=work, capture_output=True, text=True, timeout=60, env={"PATH": "/usr/bin:/bin"})
    finally:
        secret.unlink()
    assert done.returncode == 0, done.stderr[-1500:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["stdlib"] is True and out["workdir_write"] is True
    assert out["repo_file"] != "readable"
    assert out["secret"] != "readable"
    assert out["network"] != "connected"


def test_windows_refuses_stdio_even_with_the_development_opt_in(monkeypatch):
    """WO-R3.2: no read-confining sandbox and no process groups on Windows -> fail-closed always."""
    from app.workflow import isolation

    monkeypatch.setattr(isolation, "_windows", lambda: True)
    assert isolation.stdio_allowed_without_sandbox(allow_unsandboxed=True) is False
    monkeypatch.setenv("AGCORE_MCP_STDIO_ALLOW_UNSANDBOXED", "true")
    assert isolation.stdio_allowed_without_sandbox() is False


def test_macos_python_framework_runtime_exposes_only_the_selected_binary(tmp_path, monkeypatch):
    from app.workflow import isolation

    framework = tmp_path / "Python.framework"
    version = framework / "Versions" / "3.12"
    real_launcher = version / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    real_launcher.parent.mkdir(parents=True)
    real_launcher.touch()
    launcher = version / "bin" / "python3.12"
    launcher.parent.mkdir()
    launcher.symlink_to(real_launcher)
    (version / "lib").mkdir()
    library = version / "Python"
    library.touch()
    other_version = framework / "Versions" / "3.13"
    other_version.mkdir()
    (other_version / "Python").touch()
    monkeypatch.setattr(isolation.platform, "system", lambda: "Darwin")

    paths = isolation.sandbox_read_paths(str(launcher), protected=())
    assert str(library) in paths
    assert str(version / "bin") in paths
    assert str(version / "lib") in paths
    assert str(framework) not in paths
    assert str(version) not in paths
    assert str(other_version / "Python") not in paths
    assert str(library) not in isolation.sandbox_read_paths(str(launcher), protected=(str(framework),))
