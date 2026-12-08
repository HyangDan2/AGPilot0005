"""WO-B01-S01-HF02 R-02 — Workspace display name trim vs. filesystem name validation.

A workspace display name is a label: surrounding spaces are trimmed. Names that become real
filesystem entries (folder-backed workspace directory, files, folders, renames) keep the S01
Cross-OS rules, including the trailing space / dot refusal.
"""
from __future__ import annotations

import unicodedata
from pathlib import Path

import pytest

from app.core.auth import ExecutionScope
from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import WorkspaceErrorCode
from app.workspace.manager import WorkspaceFailure, WorkspaceManager
from app.workspace.rootfs import AllowedRoot
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore


def _scope() -> ExecutionScope:
    return ExecutionScope(
        authenticated=True,
        auth_source="verified_test",
        tenant_id="t-hf02",
        owner_id="u-hf02",
        service_id="hd2ai-beta",
        role="user",
    )


def _mgr(tmp_path: Path, allowed_roots=()) -> WorkspaceManager:
    settings = WorkspaceSettings(
        db_path=tmp_path / "ws.db",
        storage_root=tmp_path / "blobs",
        allowed_roots=tuple(allowed_roots),
    )
    return WorkspaceManager(
        WorkspaceStore(settings.db_path),
        WorkspaceStorage(settings.storage_root, max_file_bytes=settings.max_file_bytes),
        settings=settings,
    )


def _invalid(exc_info) -> None:
    assert exc_info.value.error.code is WorkspaceErrorCode.INVALID_PATH


# ------------------------------------------------------------------ display name (trim)
def test_display_name_trims_surrounding_spaces_on_create_and_update(tmp_path: Path):
    mgr, scope = _mgr(tmp_path), _scope()
    ws = mgr.create_workspace(scope, "  Project A  ")
    assert ws.name == "Project A"
    assert mgr.get_workspace(ws.workspace_id, scope).name == "Project A"

    renamed = mgr.update_workspace(ws.workspace_id, scope, name="  Project B ", expected_revision=ws.revision)
    assert renamed.name == "Project B"


def test_display_name_trims_on_external_and_browser_workspaces(tmp_path: Path):
    host_root = tmp_path / "host"
    proj = host_root / "t-hf02" / "u-hf02" / "proj"  # owner-scoped allowed root layout
    proj.mkdir(parents=True)
    mgr, scope = _mgr(tmp_path / "m", allowed_roots=(AllowedRoot(root_id="ext", path=str(host_root)),)), _scope()

    mounted = mgr.open_folder(scope, str(proj), name=" Mounted Proj  ")
    assert mounted.name == "Mounted Proj"
    browser = mgr.create_local_browser_workspace(scope, name="  Browser Folder ", client_handle_id="hdl-hf02")
    assert browser.name == "Browser Folder"


def test_display_name_keeps_unicode_normalisation_and_length_limit(tmp_path: Path):
    mgr, scope = _mgr(tmp_path), _scope()
    ws = mgr.create_workspace(scope, "  " + unicodedata.normalize("NFD", "첫 워크스페이스") + "  ")
    assert ws.name == unicodedata.normalize("NFC", "첫 워크스페이스")

    assert mgr.create_workspace(scope, " " + "a" * 120 + " ").name == "a" * 120  # trim before length
    with pytest.raises(WorkspaceFailure) as too_long:
        mgr.create_workspace(scope, "a" * 121)
    _invalid(too_long)


@pytest.mark.parametrize(
    "name",
    [
        "",
        "   ",
        "　 ",  # ideographic space only
        "Proj\x00ect",
        "Project\t",  # trailing control char must not be silently trimmed
        "\nProject",
        "Pro\x7fject",
        "../escape",
        "a/b",
        "a\\b",
        "..",
        ".",
        "CON",
        "nul.txt",
        "Project A.",  # trailing dot stays refused (filesystem rule kept)
        "bad:name",
    ],
)
def test_display_name_rejections_are_preserved(tmp_path: Path, name: str):
    mgr, scope = _mgr(tmp_path), _scope()
    with pytest.raises(WorkspaceFailure) as refused:
        mgr.create_workspace(scope, name)
    _invalid(refused)


def test_rejected_update_leaves_name_and_revision(tmp_path: Path):
    mgr, scope = _mgr(tmp_path), _scope()
    ws = mgr.create_workspace(scope, "Stable")
    with pytest.raises(WorkspaceFailure) as refused:
        mgr.update_workspace(ws.workspace_id, scope, name="   ", expected_revision=ws.revision)
    _invalid(refused)
    current = mgr.get_workspace(ws.workspace_id, scope)
    assert (current.name, current.revision) == ("Stable", ws.revision)


# ------------------------------------------------------------- filesystem names (strict)
def test_folder_backed_workspace_directory_keeps_trailing_space_and_dot_refusal(tmp_path: Path):
    root = tmp_path / "roots"
    root.mkdir()
    mgr = _mgr(tmp_path / "m", allowed_roots=(AllowedRoot(root_id="new", path=str(root), is_default=True),))
    scope = _scope()
    for bad in ("Project A ", "Project A."):
        with pytest.raises(WorkspaceFailure) as refused:
            mgr.new_workspace(scope, bad)
        _invalid(refused)
    assert [p for p in root.rglob("Project*")] == []  # nothing created on disk
    ok = mgr.new_workspace(scope, "Project A")
    assert ok.name == "Project A"
    assert [p.name for p in root.rglob("Project*") if p.is_dir()] == ["Project A"]


def test_file_and_folder_names_keep_trailing_space_and_dot_refusal(tmp_path: Path):
    mgr, scope = _mgr(tmp_path), _scope()
    ws = mgr.create_workspace(scope, "Files")
    for bad in ("notes.md ", "notes.md.", "folder "):
        with pytest.raises(WorkspaceFailure) as file_refused:
            mgr.create_file(ws.workspace_id, scope, name=bad, content=b"x")
        _invalid(file_refused)
        with pytest.raises(WorkspaceFailure) as folder_refused:
            mgr.create_folder(ws.workspace_id, scope, bad)
        _invalid(folder_refused)
    created = mgr.create_file(ws.workspace_id, scope, name="notes.md", content=b"x")
    with pytest.raises(WorkspaceFailure) as rename_refused:
        mgr.rename_file(ws.workspace_id, created.file_id, scope, "notes.md ", expected_revision=created.revision)
    _invalid(rename_refused)
