"""Fixtures for the R2 Canvas test modules (CP-01 … CP-06).

The Canvas engine reads its paths and limits from ``AGCORE_CANVAS_*`` environment variables at
service-construction time, so each test gets a throw-away data directory and a fresh singleton.
"""
from __future__ import annotations

# --- WO-INT-03 test isolation guard -----------------------------------------------------------
# Must run before any ``app`` import: several settings are resolved at import time and silently
# fall back to the production state directory when it is writable (incident 2026-11-30).
import os
import tempfile
from pathlib import Path

_PROD_PREFIXES = ("/var/lib/hd2lab", "/run/hd2lab", "/var/lib/hd2ai", "/etc/hd2lab", "/var/www")
_PROD_STATE_DIRS = ("/var/lib/hd2lab-agcore", "/var/lib/hd2lab-agtools", "/var/lib/hd2lab-admin")


#: Test-only Gateway route / service identity (WO-R3.2). Not a product route.
TEST_ROUTE = "agcore-test"
#: Services the suite exercises and the built-in profiles they bind to.
TEST_SERVICE_BINDINGS = f"{TEST_ROUTE}=admin-full,hd2ai-beta=admin-full,hd2ai-public=public-safe,demo-console=public-safe"


def _isolate_test_environment() -> Path:
    for directory in _PROD_STATE_DIRS:
        if os.path.isdir(directory) and os.access(directory, os.W_OK):
            raise SystemExit(
                f"[test-isolation] refusing to run: the current account can write production state {directory}. "
                "Run the suite as an account without production write access."
            )
    root = Path(os.environ.get("AGCORE_TEST_STATE_ROOT") or tempfile.mkdtemp(prefix="agcore-tests-"))
    root.mkdir(parents=True, exist_ok=True)
    # Runtime config: a scratch copy of the repository default (what a dev checkout falls back to),
    # so tests never write the tracked data/runtime_config.json either.
    seed = Path(__file__).resolve().parents[1] / "data" / "runtime_config.json"
    runtime_config = root / "runtime_config.json"
    if seed.exists() and not runtime_config.exists():
        runtime_config.write_bytes(seed.read_bytes())
    # Tool policy: an unwritable directory keeps the policy in memory only (save() hits OSError),
    # matching a host without a policy file; a shared on-disk file leaks state between tests.
    # WO-R3.2: a regular file as the parent "directory" makes save() fail on every OS (chmod 0o555
    # does not stop writes on Windows, where the policy then leaked between tests).
    policy_dir = root / "policy-blocker"
    policy_dir.write_text("not a directory", encoding="utf-8")
    unreachable = "http://127.0.0.1:9"  # discard port: never a production service
    pinned = {
        "AGCORE_STATE_DIR": str(root),
        "AGCORE_RUNTIME_CONFIG_PATH": str(runtime_config),
        "AGCORE_TOOL_POLICY_FILE": str(policy_dir / "tool_policy.json"),
        "AGCORE_TRAJECTORY_DB_PATH": str(root / "trajectory.db"),
        "AGCORE_ANALYSIS_DIR": str(root / "analysis"),
        "AGCORE_CANVAS_DATA_DIR": str(root / "canvas"),
        "AGCORE_WORKSPACE_DB_PATH": str(root / "workspace" / "workspace.db"),
        "AGCORE_WORKSPACE_STORAGE_ROOT": str(root / "workspace" / "storage"),
        "AGCORE_WORKSPACE_ALLOWED_ROOTS": str(root / "workspace" / "roots"),
        "AGCORE_GATEWAY_SOCKET": str(root / "no-gateway.sock"),
        "AGCORE_AGTOOLS_URL": unreachable + "/api/v1",
        "AGCORE_WORKSPACE_AGTOOLS_URL": unreachable + "/api/v1",
    }
    # WO-R3.2: the runtime has no built-in route, service or tool-policy binding. The suite's
    # identities are fixtures injected here, never product defaults.
    os.environ["AGCORE_GATEWAY_ROUTE"] = TEST_ROUTE
    os.environ["AGCORE_DEFAULT_SERVICE"] = TEST_ROUTE
    os.environ["AGCORE_TOOL_POLICY_SERVICE_BINDINGS"] = TEST_SERVICE_BINDINGS
    # FIX-04 (QP-18): the product default is "no mock fallback". Unit tests that exercise the
    # development fallback opt in explicitly here; qualification stacks set their own value.
    os.environ.setdefault("AGCORE_ALLOW_MOCK_FALLBACK", "true")
    for name, value in pinned.items():
        current = os.environ.get(name, "")
        if not current or current.startswith(_PROD_PREFIXES) or ":8006" in current or ":8200" in current:
            os.environ[name] = value
    return root


TEST_STATE_ROOT = _isolate_test_environment()
# ------------------------------------------------------------------------------------------------

import pytest  # noqa: E402

from tests.r2_canvas_support import configure  # noqa: E402


@pytest.fixture(autouse=True, scope="session")
def _assert_no_production_paths():
    """Fail loudly if anything still resolves to a production location after app import."""
    from app.config import STATE_DIR, settings
    from app.core import runtime_config
    from app.tools import policy

    resolved = {
        "state": str(STATE_DIR),
        "trajectory": str(settings.TRAJECTORY_DB_PATH),
        "analysis": str(settings.ANALYSIS_DIR),
        "gateway_socket": str(settings.GATEWAY_SOCKET),
        "runtime_config": str(runtime_config._resolve_config_path()),
        "tool_policy": str(policy.POLICY_PATH),
    }
    leaked = {k: v for k, v in resolved.items() if v.startswith(_PROD_PREFIXES)}
    assert not leaked, f"[test-isolation] production paths leaked into tests: {leaked}"
    yield


@pytest.fixture()
def canvas(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    from app.canvas.service import get_canvas_service

    service = get_canvas_service()
    yield service
    from app.canvas.service import reset_canvas_service

    reset_canvas_service()


@pytest.fixture()
def configured(tmp_path, monkeypatch):
    def _apply(**env):
        configure(monkeypatch, tmp_path, **env)
        from app.canvas.service import get_canvas_service

        return get_canvas_service()

    yield _apply
    from app.canvas.service import reset_canvas_service

    reset_canvas_service()


# WO-R3.1 WO-07: tests that describe one host class run only there; each class has its own tests.
def _host_confines_reads() -> bool:
    try:
        from app.workflow.isolation import probe_sandbox

        return bool(probe_sandbox(refresh=True).confines_reads)
    except Exception:  # pragma: no cover - probe failure means "no sandbox"
        return False


SANDBOX_HOST = _host_confines_reads()


def _host_has_pid_namespace() -> bool:
    try:
        from app.workflow.isolation import probe_sandbox

        return bool(probe_sandbox().process_isolation)
    except Exception:
        return False


#: WO-R3.2: read confinement is not process isolation. bwrap gives both; macOS sandbox-exec
#: confines reads but runs the server in the host PID space.
PID_NAMESPACE_HOST = _host_has_pid_namespace()

#: WO-R3.2: stdio MCP is fail-closed on Windows (no read-confining sandbox, no process groups);
#: tests that spawn a real stdio server or build another platform's sandbox argv do not apply there.
posix_only = pytest.mark.skipif(os.name == "nt", reason="stdio MCP / POSIX sandbox: unsupported on Windows (fail-closed)")
only_without_sandbox = pytest.mark.skipif(
    SANDBOX_HOST, reason="host has a read-confining sandbox (bwrap); covered by the sandbox-host tests")
only_with_sandbox = pytest.mark.skipif(
    not SANDBOX_HOST, reason="needs a read-confining sandbox (Linux bwrap/unshare)")


@pytest.fixture(autouse=True)
def _mock_provider_contract_fixture(monkeypatch):
    """G-02: Explicit test-side Mock Provider Contract fixture for legacy unit tests.

    Production code defaults to fail-closed ``require_provider_contract=True`` with zero
    test-env bypasses; tests that exercise fail-closed behavior inject their own failing client.
    Teardown restores runtime_config token_budgets so mock contracts never leak across tests.
    """
    from app.core.runtime_config import get_runtime_config
    from app.gateway.client import gateway_client

    prev_budgets = dict(get_runtime_config().token_budgets)

    async def _mock_limits(route=None):
        return {
            "route": route or getattr(gateway_client, "route", "agcore-test") or "agcore-test",
            "provider_id": "test-mock-provider",
            "model": "test-mock-model",
            "context_tokens": 32768,
            "max_output_tokens": 4096,
        }

    monkeypatch.setattr(gateway_client, "get_route_limits", _mock_limits)
    yield
    get_runtime_config().token_budgets = prev_budgets
