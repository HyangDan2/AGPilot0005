"""WO-R3.1 WO-03: the tools show "/spec.pdf"; that same form must be accepted back.

Production UAT: the model passed "/spec.pdf" (as displayed), got invalid_path, and retried.
"""

from __future__ import annotations

from app.workspace.tools import ToolInvocationContext

from tests.test_wo_uat01_reader import Scope, _upload, env  # noqa: F401  (fixture)


def _info(tools, ws, path):
    return tools.invoke("workspace_get_file_info", {"workspace_id": ws, "path": path},
                        ToolInvocationContext(scope=Scope(), context_budget=32000))


def test_workspace_rooted_path_is_accepted_and_reported(env):
    manager, tools, ws, _, _ = env
    file_id = _upload(manager, ws, "spec.pdf")
    out = _info(tools, ws, "/spec.pdf")
    assert out["status"] == "ok", out
    assert out["result"]["path_normalized"] == [{"argument": "path", "given": "/spec.pdf", "used": "spec.pdf"}]
    assert file_id in str(out["result"])


def test_paths_that_leave_the_workspace_are_still_rejected(env):
    manager, tools, ws, _, _ = env
    _upload(manager, ws, "spec.pdf")
    for bad in ("/../etc/passwd", "../spec.pdf", "//server/share/spec.pdf"):
        out = _info(tools, ws, bad)
        assert out["status"] == "error", (bad, out)
