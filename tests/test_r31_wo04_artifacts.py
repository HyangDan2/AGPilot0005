"""WO-R3.1 WO-04: office artifacts are saved into the workspace, verified, or reported as not saved."""

from __future__ import annotations

import io

import pytest
from openpyxl import Workbook, load_workbook

from app.workspace.tools import ToolInvocationContext

from tests.test_wo_uat01_reader import Scope, _upload, env  # noqa: F401  (fixture)


def _xlsx(rows) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class FakeEngine:
    """Stands in for the AGTools knowledge engine: real XLSX bytes, owner-scoped temp documents."""

    def __init__(self, *, corrupt=False, applied=True):
        self.docs, self.deleted, self.calls = {}, [], []
        self.corrupt, self.applied = corrupt, applied

    def create_as(self, payload, *, tenant, owner):
        self.calls.append(("create", tenant, owner))
        rows = [b.get("rows") for b in payload["blocks"] if b["kind"] == "table"][0]
        self.docs["d1"] = b"not a zip" if self.corrupt else _xlsx(rows)
        return {"document": {"document_id": "d1", "revision": 1}, "warnings": []}

    def upload(self, name, mime, data, *, tenant, owner):
        self.docs["d2"] = data
        return {"document": {"document_id": "d2", "revision": 1}}

    def update_as(self, doc_id, payload, *, tenant, owner):
        if not self.applied:
            return {"applied": [], "skipped": ["set_cell Sheet1!Z9: sheet locked"], "warnings": []}
        wb = load_workbook(io.BytesIO(self.docs[doc_id]))
        for op in payload["operations"]:
            wb[op["sheet"]][op["cell"]] = op["value"]
        buf = io.BytesIO()
        wb.save(buf)
        self.docs[doc_id] = buf.getvalue()
        return {"applied": ["set_cell"], "skipped": [], "warnings": [], "diff_summary": "1 cell"}

    def download(self, doc_id, *, tenant, owner):
        return self.docs[doc_id]

    def delete(self, doc_id, *, tenant, owner):
        self.deleted.append(doc_id)

    def read_inline(self, *, name, mime_type, data, request):
        load_workbook(io.BytesIO(data))  # raises if the bytes do not open


def _call(tools, name, **arguments):
    return tools.invoke(name, arguments, ToolInvocationContext(scope=Scope(), context_budget=32000))


def _bytes(manager, ws, file_id):
    record = manager.store.get_file(ws, file_id)
    return manager.read_revision_bytes(manager.store.get_workspace(ws), record, int(record["revision"]))[0]


@pytest.fixture()
def office(env):
    manager, tools, ws, _, indexer = env
    engine = FakeEngine()
    tools._agtools = engine
    return manager, tools, ws, engine, indexer


def test_created_document_is_saved_verified_and_visible_in_the_workspace(office):
    manager, tools, ws, engine, _ = office
    out = _call(tools, "workspace_create_document", workspace_id=ws, path="reports/sales.xlsx",
                blocks=[{"kind": "table", "rows": [["분기", "매출"], ["Q1", 120]]}])
    assert out["status"] == "ok", out
    result = out["result"]
    assert result["saved"] is True and result["path"] == "reports/sales.xlsx"
    assert result["revision"] == 1 and result["content_hash"].startswith("sha256:")
    assert result["download_url"].endswith(f"/files/{result['file_id']}/content?revision=1")
    assert result["index_status"] in ("PENDING", "INDEXING", "READY")
    # It is in the explorer listing, and the stored bytes open as the workbook that was asked for.
    listed = {f.path for f in manager.list_files(ws, Scope(), recursive=True)}
    assert "/reports/sales.xlsx" in listed
    wb = load_workbook(io.BytesIO(_bytes(manager, ws, result["file_id"])))
    assert wb["Sheet1"]["B2"].value == 120
    assert engine.deleted == ["d1"] and engine.calls[0][1:] == (Scope.tenant_id, Scope.owner_id)  # caller-scoped temp doc


def test_a_file_that_does_not_open_is_never_saved(office):
    manager, tools, ws, engine, _ = office
    engine.corrupt = True
    out = _call(tools, "workspace_create_document", workspace_id=ws, path="bad.xlsx",
                blocks=[{"kind": "table", "rows": [["a"]]}])
    assert out["status"] == "error"
    assert out["error"]["context"]["saved"] is False and out["error"]["context"]["reason"] == "invalid_document"
    assert not [f for f in manager.list_files(ws, Scope(), recursive=True) if f.name == "bad.xlsx"]
    assert engine.deleted == ["d1"]  # temporary engine copy removed on failure too


def test_existing_target_needs_explicit_overwrite_approval(office):
    manager, tools, ws, _, _ = office
    _upload(manager, ws, "sales.xlsx", _xlsx([["a"]]))
    out = _call(tools, "workspace_create_document", workspace_id=ws, path="sales.xlsx",
                blocks=[{"kind": "table", "rows": [["b"]]}])
    assert out["status"] == "approval_required"


def test_edit_to_a_new_file_keeps_the_original_and_preserves_untouched_cells(office):
    manager, tools, ws, _, _ = office
    source_id = _upload(manager, ws, "sales.xlsx", _xlsx([["분기", "매출", "목표"], ["Q4", 180, 250]]))
    original = _bytes(manager, ws, source_id)

    out = _call(tools, "workspace_update_document", workspace_id=ws, file_id=source_id,
                operations=[{"op": "set_cell", "sheet": "Sheet1", "cell": "B2", "value": 260}],
                output_path="sales-v2.xlsx")
    assert out["status"] == "ok", out
    result = out["result"]
    assert result["saved"] and result["applied"] == ["set_cell"] and result["skipped"] == []
    assert result["source"]["file_id"] == source_id
    assert _bytes(manager, ws, source_id) == original  # original untouched
    edited = load_workbook(io.BytesIO(_bytes(manager, ws, result["file_id"])))["Sheet1"]
    assert edited["B2"].value == 260 and edited["C2"].value == 250 and edited["A1"].value == "분기"


def test_in_place_edit_needs_approval_and_then_keeps_the_previous_revision(office):
    manager, tools, ws, _, _ = office
    file_id = _upload(manager, ws, "sales.xlsx", _xlsx([["x", 1]]))
    op = [{"op": "set_cell", "sheet": "Sheet1", "cell": "B1", "value": 2}]
    assert _call(tools, "workspace_update_document", workspace_id=ws, file_id=file_id, operations=op)["status"] == "approval_required"

    out = _call(tools, "workspace_update_document", workspace_id=ws, file_id=file_id, operations=op,
                overwrite=True, confirm_overwrite=True)
    assert out["status"] == "ok", out
    assert out["result"]["revision"] == 2 and out["result"]["previous_revision"] == 1


def test_stale_revision_and_nothing_applied_are_reported_not_saved(office):
    manager, tools, ws, engine, _ = office
    file_id = _upload(manager, ws, "sales.xlsx", _xlsx([["x"]]))
    stale = _call(tools, "workspace_update_document", workspace_id=ws, file_id=file_id, expected_revision=7,
                  operations=[{"op": "set_cell", "sheet": "Sheet1", "cell": "A1", "value": 1}], output_path="o.xlsx")
    assert stale["error"]["context"]["reason"] == "revision_conflict"

    engine.applied = False
    none = _call(tools, "workspace_update_document", workspace_id=ws, file_id=file_id, output_path="o.xlsx",
                 operations=[{"op": "set_cell", "sheet": "Sheet1", "cell": "Z9", "value": 1}])
    assert none["error"]["context"]["reason"] == "no_change_applied"
    assert none["error"]["context"]["skipped"] == ["set_cell Sheet1!Z9: sheet locked"]


def test_rebuilding_a_workbook_from_a_read_display_is_refused(office):
    """Live R31-05: the model re-created sales-v2.xlsx from read text; formulas became "=B2/C2 -> ∅",
    numbers became strings and the sheet name was lost. That path is refused with a pointer to
    workspace_update_document."""
    _, tools, ws, _, _ = office
    out = _call(tools, "workspace_create_document", workspace_id=ws, path="sales-v2.xlsx",
                blocks=[{"kind": "table", "rows": [["분기", "매출", "달성률"], ["Q1", "120", "=B2/C2 -> ∅"]]}])
    assert out["status"] == "error" and out["error"]["context"]["reason"] == "use_update_document"


def test_numeric_strings_become_spreadsheet_numbers_but_codes_stay_text(office):
    manager, tools, ws, _, _ = office
    out = _call(tools, "workspace_create_document", workspace_id=ws, path="t.xlsx",
                blocks=[{"kind": "table", "rows": [["code", "n", "x"], ["007", "120", "1.5"]]}])
    sheet = load_workbook(io.BytesIO(_bytes(manager, ws, out["result"]["file_id"])))["Sheet1"]
    assert sheet["A2"].value == "007" and sheet["B2"].value == 120 and sheet["C2"].value == 1.5


def test_a_text_write_cannot_create_an_office_file(office):
    """Live R31-05 follow-up: text written into sales-v2.xlsx produced a file that is not a zip."""
    _, tools, ws, _, _ = office
    out = _call(tools, "workspace_create_file", workspace_id=ws, path="sales-v2.xlsx", content="분기,매출\nQ1,120")
    assert out["status"] == "error"
    assert out["error"]["context"]["reason"] == "binary_format_requires_document_tool"
    assert out["error"]["context"]["use"] == "workspace_create_document"
    assert _call(tools, "workspace_create_file", workspace_id=ws, path="notes.csv", content="a,b")["status"] == "ok"


def test_state_dir_drives_every_runtime_state_path(tmp_path):
    """WO-R3.1 WO-09: a desktop assembly moves all runtime state with one variable."""
    import subprocess
    import sys

    code = ("import app.config as c, app.tools.policy as p, app.core.runtime_config as r;"
            "print(c.settings.ANALYSIS_DIR); print(c.settings.TRAJECTORY_DB_PATH); print(p.POLICY_PATH); print(r.CONFIG_PATH_ENV)")
    import os

    env = {key: value for key, value in os.environ.items() if not key.startswith("AGCORE_")}
    env.update({"AGCORE_STATE_DIR": str(tmp_path), "HOME": str(tmp_path)})  # SYSTEMROOT etc. kept for Windows
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=str(__import__("pathlib").Path(__file__).parents[1]))
    lines = out.stdout.split()
    assert out.returncode == 0, out.stderr
    assert all(line.startswith(str(tmp_path)) for line in lines), lines


def test_edit_operations_written_with_kind_or_sheet_bang_cell_are_accepted(office):
    """Live R31-05: the model sent {"kind": "set_cell", ...} three times and every edit failed."""
    manager, tools, ws, _, _ = office
    file_id = _upload(manager, ws, "sales.xlsx", _xlsx([["x", 1]]))
    out = _call(tools, "workspace_update_document", workspace_id=ws, file_id=file_id, output_path="v2.xlsx",
                operations=[{"kind": "set_cell", "cell": "Sheet1!B1", "value": 5}])
    assert out["status"] == "ok", out
    assert load_workbook(io.BytesIO(_bytes(manager, ws, out["result"]["file_id"])))["Sheet1"]["B1"].value == 5


@pytest.mark.asyncio
async def test_agent_office_edit_verifies_candidate_before_publishing(office, monkeypatch):
    from types import SimpleNamespace

    from app.core.auth import current_execution_scope
    from app.tools.registry import ToolRegistry
    from app.workspace.tools import install_workspace_tools

    manager, tools, workspace_id, engine, _ = office
    scope = Scope()
    original = _xlsx([["count", "formula"], [10, "=A2*2"]])
    source = _upload(manager, workspace_id, "original.xlsx", original)
    monkeypatch.setattr("app.workspace.runtime.get_runtime", lambda: SimpleNamespace(manager=manager, tools=tools))
    registry = ToolRegistry()
    install_workspace_tools(registry)
    handler = registry.get_handler("workspace_update_document")
    verdict = "NO_GO"

    async def check_candidate(actual_scope, path, data):
        assert actual_scope is scope
        assert path == "revised.xlsx"
        assert load_workbook(io.BytesIO(data)).active["A2"].value == 12
        assert load_workbook(io.BytesIO(data)).active["B2"].value == "=A2*2"
        assert not any(file.name == path for file in manager.list_files(workspace_id, scope))
        return {"verdict": verdict}

    monkeypatch.setattr(
        "app.verification.service.get_verification_service",
        lambda: SimpleNamespace(check_candidate=check_candidate),
    )
    token = current_execution_scope.set(scope)
    try:
        args = dict(workspace_id=workspace_id, path="original.xlsx", output_path="revised.xlsx",
                    operations=[{"op": "set_cell", "sheet": "Sheet1", "cell": "A2", "value": 12}])
        refused = await handler(**args)
        assert refused["code"] == "artifact_verification_required" and refused["saved"] is False
        assert _bytes(manager, workspace_id, source) == original
        verdict = "GO"
        result = (await handler(**args))["result"]
        assert result["saved"] is True and result["verification"]["verdict"] == "GO"
        assert _bytes(manager, workspace_id, source) == original
        assert engine.deleted == ["d2", "d2"]
    finally:
        current_execution_scope.reset(token)
