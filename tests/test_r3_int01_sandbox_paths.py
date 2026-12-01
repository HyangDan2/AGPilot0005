"""WO-INT-01 Mandatory #4 — every path an MCP declaration may allow is protected-checked.

FIX-05 closed ``resource_roots``, ``working_dir`` and ``workdir_root``.  An MCP declaration
carries more allowlists than that, and each one can hand a third-party child process a host
path:

===============  ==========================================================
``resource_roots``   read-only bind of a directory (FIX-05)
``working_dir``      child cwd, bound read-write (FIX-05)
``workdir_root``     parent of the private work directory (FIX-05)
``script_roots``     where an argument may name a script (WO-INT-01)
``trusted_bin_dirs`` where the launcher is resolved from (WO-INT-01)
argument paths       ``/x/y`` and ``--key=/x/y`` in the command line (WO-INT-01)
``sandbox_read_paths`` the final allowlist handed to bwrap (WO-INT-01)
===============  ==========================================================

Every one of them goes through ``protected_overlap()`` in both directions (the path itself,
inside a protected tree, or a *parent* that carries one, symlinks resolved first).  The
repository root, ``/``, ``<repo>/data`` and ``<repo>/workspace`` stand in for the real
protected set here: checkpoints, ledgers, credentials and user documents live there.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from app.workflow.isolation import (
    MCPSecurityError,
    assert_not_protected,
    create_sandbox_workdir,
    protected_overlap,
    sandbox_read_paths,
    validate_allowed_root,
    validate_exec_arguments,
    validate_resource_root,
    validate_workdir,
)
from app.workflow.mcp import MCPServerConfig

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"
WORKSPACE_DIR = REPO_ROOT / "workspace"
COMMAND = f"{os.path.realpath(sys.executable)} server.py"


def _overlap_cases() -> list:
    """Paths that expose a protected tree: the tree, its inside, and parents of it."""
    return [str(DATA_DIR), str(DATA_DIR / "checkpoints"), str(REPO_ROOT), "/"]


# ======================================================================================
# The shared rule
# ======================================================================================
class TestProtectedOverlapRule:
    def test_both_directions_are_recognised(self, tmp_path):
        assert protected_overlap(str(DATA_DIR)) == "protected"
        assert protected_overlap(str(DATA_DIR / "x.db")) in ("descendant", "protected")
        assert protected_overlap(str(REPO_ROOT)) == "ancestor"
        assert protected_overlap("/") == "ancestor"
        share = tmp_path / "share"
        share.mkdir()
        assert protected_overlap(str(share)) is None

    def test_a_symlink_to_a_protected_parent_is_resolved_first(self, tmp_path):
        link = tmp_path / "innocent"
        os.symlink(str(REPO_ROOT), str(link))
        assert protected_overlap(str(link)) == "ancestor"
        with pytest.raises(MCPSecurityError) as excinfo:
            validate_allowed_root(str(link), role="script_roots")
        assert excinfo.value.code == "mcp_resource_path_forbidden"

    def test_a_declared_allowlist_entry_must_be_absolute(self):
        with pytest.raises(MCPSecurityError) as excinfo:
            validate_allowed_root("relative/dir", role="script_roots")
        assert excinfo.value.code == "mcp_allowed_path_relative_forbidden"
        with pytest.raises(MCPSecurityError) as excinfo:
            validate_allowed_root("", role="script_roots")
        assert excinfo.value.code == "mcp_allowed_path_missing"


# ======================================================================================
# script_roots — the directory arguments may name a script from
# ======================================================================================
class TestScriptRoots:
    @pytest.mark.parametrize("root", _overlap_cases())
    def test_a_protected_script_root_never_authorises_a_script(self, root):
        with pytest.raises(MCPSecurityError) as excinfo:
            validate_exec_arguments([], script_roots=[root])
        assert excinfo.value.code == "mcp_resource_path_forbidden"

    @pytest.mark.parametrize("root", [str(REPO_ROOT), str(DATA_DIR), "/"])
    def test_registration_refuses_a_protected_script_root(self, root):
        with pytest.raises(ValueError) as excinfo:
            MCPServerConfig(
                server_id="leaky-scripts", transport="stdio", command_or_url=COMMAND,
                script_roots=[root],
            )
        assert "mcp_resource_path_forbidden" in str(excinfo.value)

    def test_a_legitimate_script_root_still_works(self, tmp_path):
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        script = scripts / "server.py"
        script.write_text("print(1)", encoding="utf-8")
        validate_exec_arguments([str(script)], script_roots=[str(scripts)])
        config = MCPServerConfig(
            server_id="fine-scripts", transport="stdio", command_or_url=COMMAND,
            script_roots=[str(scripts)],
        )
        assert config.script_roots == (str(scripts),)

    def test_a_script_inside_a_protected_tree_is_refused(self):
        inside = DATA_DIR / "server.py"
        with pytest.raises(MCPSecurityError) as excinfo:
            validate_exec_arguments([str(inside)], script_roots=[str(DATA_DIR.parent)])
        # Either the argument or the root fails; both are the protected rule.
        assert excinfo.value.code in ("mcp_command_path_forbidden", "mcp_resource_path_forbidden")


# ======================================================================================
# trusted_bin_dirs — where the launcher binary is resolved from
# ======================================================================================
class TestTrustedBinDirs:
    @pytest.mark.parametrize("directory", [str(REPO_ROOT), str(DATA_DIR), "/"])
    def test_registration_refuses_a_protected_launcher_directory(self, directory):
        with pytest.raises(ValueError) as excinfo:
            MCPServerConfig(
                server_id="leaky-bin", transport="stdio", command_or_url=COMMAND,
                trusted_bin_dirs=[directory],
            )
        assert "mcp_resource_path_forbidden" in str(excinfo.value)

    def test_a_legitimate_launcher_directory_is_accepted(self):
        interpreter_dir = os.path.dirname(os.path.realpath(sys.executable))
        config = MCPServerConfig(
            server_id="fine-bin", transport="stdio", command_or_url=COMMAND,
            trusted_bin_dirs=[interpreter_dir],
        )
        assert config.trusted_bin_dirs == (interpreter_dir,)

    async def test_the_transport_also_refuses_it(self):
        from app.workflow.transport import MCPTransportError, StdioMCPClient

        client = StdioMCPClient(
            COMMAND, timeout_seconds=5, require_sandbox=False,
            allow_unsandboxed_stdio=True, trusted_bin_dirs=[str(DATA_DIR)],
        )
        with pytest.raises(MCPTransportError) as excinfo:
            await client.initialize()
        # WO-R3.2: Windows refuses stdio before any path check (fail-closed, no sandbox).
        assert excinfo.value.code == ("mcp_sandbox_unavailable" if os.name == "nt" else "mcp_resource_path_forbidden")
        assert client.pid is None


# ======================================================================================
# MCP argument paths — an argument that names a protected file
# ======================================================================================
class TestArgumentPaths:
    @pytest.mark.parametrize("argument", [
        str(DATA_DIR / "state.db"),
        f"--config={DATA_DIR / 'state.db'}",
        f"--db={DATA_DIR}",
        str(REPO_ROOT),
    ])
    def test_an_argument_naming_a_protected_path_is_refused(self, argument):
        with pytest.raises(MCPSecurityError) as excinfo:
            validate_exec_arguments([argument])
        assert excinfo.value.code == "mcp_command_path_forbidden"

    def test_registration_refuses_a_command_argument_naming_a_protected_path(self):
        command = f"{COMMAND} --config={DATA_DIR / 'state.db'}"
        with pytest.raises(ValueError) as excinfo:
            MCPServerConfig(server_id="arg-leak", transport="stdio", command_or_url=command)
        assert "mcp_command_path_forbidden" in str(excinfo.value)

    def test_a_harmless_argument_is_still_accepted(self, tmp_path):
        share = tmp_path / "share"
        share.mkdir()
        validate_exec_arguments([str(share / "data.json"), "--verbose", "0.5"])


# ======================================================================================
# sandbox_read_paths — the final allowlist handed to the sandbox
# ======================================================================================
class TestSandboxReadPaths:
    def test_a_launcher_directory_inside_a_protected_tree_is_filtered_out(self):
        interpreter_dir = os.path.dirname(os.path.realpath(sys.executable))
        exposed = sandbox_read_paths(sys.executable, protected=[interpreter_dir])
        assert interpreter_dir not in exposed

    def test_the_final_list_is_filtered_in_both_directions(self, tmp_path):
        # A protected root inside the declared share: the share is an ancestor of it.
        protected_root = tmp_path / "share" / "secret"
        protected_root.mkdir(parents=True)
        share = tmp_path / "share"
        with pytest.raises(MCPSecurityError) as excinfo:
            sandbox_read_paths(sys.executable, extra_read=[str(share)], protected=[str(protected_root)])
        assert excinfo.value.code == "mcp_resource_path_forbidden"

    def test_a_disjoint_share_is_still_exposed(self, tmp_path):
        share = tmp_path / "share"
        share.mkdir()
        protected_root = tmp_path / "vault"
        protected_root.mkdir()
        exposed = sandbox_read_paths(
            sys.executable, extra_read=[str(share)], protected=[str(protected_root)],
        )
        assert os.path.realpath(share) in exposed


# ======================================================================================
# working_dir / workdir_root — the FIX-05 rules, kept intact
# ======================================================================================
class TestWorkdirRules:
    def test_workdir_root_may_be_a_parent_but_never_a_protected_tree_itself(self, tmp_path):
        # A parent of a protected tree is fine: only a *new* child directory is created and
        # bound, so nothing protected is exposed.  The rationale is recorded in §21.1.
        with pytest.raises(ValueError) as excinfo:
            MCPServerConfig(
                server_id="root-inside", transport="stdio", command_or_url=COMMAND,
                workdir_root=str(DATA_DIR),
            )
        assert "mcp_resource_path_forbidden" in str(excinfo.value)
        assert protected_overlap(str(DATA_DIR / "x")) is not None
        # A disjoint root is accepted and a private directory created under it.
        root = tmp_path / "workdirs"
        root.mkdir()
        config = MCPServerConfig(
            server_id="root-fine", transport="stdio", command_or_url=COMMAND,
            workdir_root=str(root),
        )
        assert config.workdir_root == str(root)
        created = create_sandbox_workdir(root=str(root))
        try:
            assert protected_overlap(created) is None
        finally:
            os.rmdir(created)

    def test_a_working_directory_inside_a_protected_tree_is_refused(self):
        with pytest.raises(MCPSecurityError) as excinfo:
            validate_workdir(str(WORKSPACE_DIR))
        assert excinfo.value.code == "mcp_resource_path_forbidden"

    def test_resource_root_rule_is_unchanged(self):
        with pytest.raises(MCPSecurityError):
            validate_resource_root(str(DATA_DIR))
        with pytest.raises(MCPSecurityError):
            validate_resource_root(str(REPO_ROOT))
        assert assert_not_protected(str(REPO_ROOT / "tests")) == os.path.realpath(REPO_ROOT / "tests")
