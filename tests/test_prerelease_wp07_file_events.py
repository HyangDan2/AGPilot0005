"""WO-PRERELEASE-01 WP-07: only files a workspace write really produced are announced."""
from __future__ import annotations

import json
from types import SimpleNamespace

from app.runtime import langgraph_r1
from app.workspace.contracts import LocalBrowserEntry  # noqa: F401  (import check)

from tests.test_r2_workspace_am01_folder import _by_rel, _make_folder, _open, env  # noqa: F401


def _tool(name, payload, call="c1"):
    return SimpleNamespace(role="tool", name=name, content=json.dumps(payload), tool_call_id=call)


def test_written_files_come_from_the_workspace_not_the_payload(env, monkeypatch):  # noqa: F811
    folder = _make_folder(env["allowed"], "out", {"reports/plan.md": "# plan\n"})
    workspace = _open(env, folder)
    real = _by_rel(env, workspace.workspace_id)["reports/plan.md"]
    monkeypatch.setattr("app.workspace.runtime.get_runtime", lambda: SimpleNamespace(manager=env["manager"]))
    st = SimpleNamespace(workspace_id=workspace.workspace_id, execution_scope=env["scope"])
    events = langgraph_r1._written_files(st, [
        _tool("workspace_create_document", {"saved": True, "file_id": real.file_id, "path": "fake/other.docx"}),
        _tool("builtin.workspace_patch_file", {"result": {"file_id": real.file_id}}, "c2"),
        _tool("workspace_create_document", {"saved": False, "file_id": real.file_id}, "c3"),
        _tool("workspace_create_document", {"pending_client_write": True, "path": "x.docx"}, "c4"),
        _tool("workspace_create_file", {"saved": True, "file_id": "wf_does_not_exist"}, "c5"),
        _tool("workspace_read_file", {"file_id": real.file_id}, "c6"),
        _tool("workspace_create_file", {"error": "denied", "file_id": real.file_id}, "c7"),
    ])
    assert [event["tool_call_id"] for event in events] == ["c1", "c2"]
    assert events[0]["path"] == "reports/plan.md" and events[0]["name"] == "plan.md"
    assert events[0]["operation"] == "create" and events[1]["operation"] == "update"
    assert events[0]["revision"] == real.revision and events[0]["workspace_id"] == workspace.workspace_id


def test_no_workspace_no_events():
    st = SimpleNamespace(workspace_id=None, execution_scope=None)
    assert langgraph_r1._written_files(st, [_tool("workspace_create_file", {"file_id": "x"})]) == []
