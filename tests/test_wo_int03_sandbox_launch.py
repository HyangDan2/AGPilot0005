"""WO-INT-03: sandboxed stdio launchers start on a real merged-/usr host (found on the Pi).

A virtualenv's bin/python is a symlink into /usr/bin; bwrap execs the unresolved path, so the venv
root must be exposed read-only, and /lib -> usr/lib style links must exist for the ELF loader.
"""

from __future__ import annotations

import os

from app.workflow import isolation
from app.workflow.isolation import SandboxCapability, build_sandboxed_argv, sandbox_read_paths


def _venv(tmp_path):
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    target = tmp_path / "real-python"
    target.write_text("")
    os.symlink(target, venv / "bin" / "python")
    return venv


def test_venv_root_is_exposed_read_only(tmp_path):
    venv = _venv(tmp_path)
    exposed = sandbox_read_paths(str(venv / "bin" / "python"), protected=())
    assert os.path.realpath(venv) in exposed


def test_plain_interpreter_exposes_no_extra_root(tmp_path):
    target = tmp_path / "python3"
    target.write_text("")
    exposed = sandbox_read_paths(str(target), protected=())
    assert str(tmp_path) in exposed and os.path.realpath(tmp_path.parent) not in exposed


def test_bwrap_argv_recreates_merged_usr_links(monkeypatch, tmp_path):
    monkeypatch.setattr(isolation, "_which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    monkeypatch.setattr(isolation, "_MERGED_USR_LINKS", (str(tmp_path / "lib"),))
    os.symlink("usr/lib", tmp_path / "lib")
    work = tmp_path / "work"
    work.mkdir()
    capability = SandboxCapability(platform="linux", mechanism="bwrap", network_isolation=True,
                                   filesystem_isolation=True, process_isolation=True)
    argv = build_sandboxed_argv(capability, "/usr/bin/python3", ["-c", "pass"], workdir=str(work), protected=())
    index = argv.index("--symlink")
    assert argv[index + 1:index + 3] == ["usr/lib", str(tmp_path / "lib")]
