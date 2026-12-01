"""WO-PRERELEASE-01 WP-06: a source-code folder connected as a workspace.

Observed on production: a browser-connected repository listed 200 files, all FAILED
(storage_unavailable) -- README.md and requirements.txt included. The browser walk spent its file
budget inside .git and sent no file content; the server queued every file for an index job that
could only fail. These tests pin the corrected behaviour on both folder providers.
"""
from __future__ import annotations

from app.workspace.contracts import FileKind, IndexState, LocalBrowserEntry
from app.workspace.ingest import _is_textual
from app.workspace.scan_policy import ScanPolicy, parse_gitignore, policy_for_entries

from tests.test_r2_workspace_am01_folder import _by_rel, _make_folder, _open, env  # noqa: F401 (fixture)


def test_default_exclusions_and_gitignore_rules():
    policy = ScanPolicy()
    policy.add_gitignore("*.log\n/secret.txt\nbuild-out/\n!keep.log\n# comment\n")
    assert policy.excluded(".git/objects/ab/cd")
    assert policy.excluded(".git", is_dir=True)
    assert policy.excluded("pkg/__pycache__/x.cpython-311.pyc")
    assert policy.excluded(".pytest_cache/README.md")
    assert policy.excluded("node_modules/a/index.js")
    assert policy.excluded(".DS_Store") and policy.excluded("sub/.DS_Store")
    assert policy.excluded("logs/app.log") and not policy.excluded("keep.log")
    assert policy.excluded("secret.txt") and not policy.excluded("src/secret.txt")
    assert policy.excluded("build-out/a/b.txt") and policy.excluded("build-out", is_dir=True)
    assert not policy.excluded(".gitignore")
    assert not policy.excluded("README.md") and not policy.excluded("src/app.py")


def test_nested_gitignore_applies_below_its_folder_only():
    policy = policy_for_entries([("web/.gitignore", "*.map\n"), ("web/app.js.map", None)])
    assert policy.excluded("web/app.js.map")
    assert not policy.excluded("app.js.map")
    assert parse_gitignore("**/tmp/\n")[0].dir_only


def test_source_files_are_text():
    for name in ("README.md", "requirements.txt", "main.go", "App.java", "Dockerfile", "Makefile", ".gitignore",
                 "config.supervisor.example", "config.supervisor.yaml.example", "LICENSE", "lib.rs", "x.kt"):
        assert _is_textual(name, None), name
    for name in ("logo.png", "data.sqlite3", "report.pdf", "dump.bin", "db.sqlite3.bak"):
        assert not _is_textual(name, None), name


def _repo_entries():
    return [
        LocalBrowserEntry(path=".git/HEAD", text="ref: refs/heads/main\n"),
        LocalBrowserEntry(path=".git/objects/e1/ca6e", size_bytes=120),
        LocalBrowserEntry(path=".pytest_cache/README.md", text="pytest cache\n"),
        LocalBrowserEntry(path="src/__pycache__/app.cpython-311.pyc", size_bytes=900),
        LocalBrowserEntry(path=".DS_Store", size_bytes=6148),
        LocalBrowserEntry(path=".gitignore", text="*.log\nlocal/\n"),
        LocalBrowserEntry(path="debug.log", text="noise\n"),
        LocalBrowserEntry(path="local/notes.md", text="private\n"),
        LocalBrowserEntry(path="README.md", text="# TruthSocialApp\n\nCollects posts.\n"),
        LocalBrowserEntry(path="requirements.txt", text="httpx==0.27\n"),
        LocalBrowserEntry(path="src/app.py", text="def main():\n    return 1\n"),
        LocalBrowserEntry(path="assets/logo.png", size_bytes=2048),
    ]


def test_browser_repository_registers_sources_not_vcs_internals(env):  # noqa: F811
    workspace = env["manager"].create_local_browser_workspace(
        env["scope"], "TruthSocialApp", client_handle_id="h-1", entries=_repo_entries(),
    )
    listed = _by_rel(env, workspace.workspace_id)
    assert set(listed) == {".gitignore", "README.md", "requirements.txt", "src/app.py", "assets/logo.png"}

    env["indexer"].run_pending(limit=20)
    listed = _by_rel(env, workspace.workspace_id)
    for rel in (".gitignore", "README.md", "requirements.txt", "src/app.py"):
        assert listed[rel].index_status is IndexState.READY, rel
        assert listed[rel].capabilities["direct_read"] == "supported"
    # content never sent (binary): listed, not FAILED, with its reason
    logo = listed["assets/logo.png"]
    assert logo.index_status is IndexState.SKIPPED
    assert logo.capabilities["text_index"] == "not_applicable"
    assert logo.capabilities["text_index_reason"] == "content_not_captured"
    assert logo.capabilities["direct_read"] == "not_captured"
    assert not any(item.index_status is IndexState.FAILED for item in listed.values())
    assert env["manager"].read_file(workspace.workspace_id, listed["README.md"].file_id, env["scope"]).text.startswith("# TruthSocialApp")


def test_earlier_failed_browser_rows_are_repaired(env):  # noqa: F811
    workspace = env["manager"].create_local_browser_workspace(
        env["scope"], "old", client_handle_id="h-2",
        entries=[LocalBrowserEntry(path="README.md", text="kept"), LocalBrowserEntry(path="bin.dat", size_bytes=3)],
    )
    store = env["store"]
    rows = _by_rel(env, workspace.workspace_id)
    with store.write() as conn:  # the state the old build left behind
        conn.execute("UPDATE workspace_file SET index_status='FAILED', index_error='storage_unavailable' WHERE file_id=?",
                     (rows["bin.dat"].file_id,))
    assert store.mark_uncaptured_browser_files() == 1
    assert store.mark_uncaptured_browser_files() == 0
    fixed = _by_rel(env, workspace.workspace_id)["bin.dat"]
    assert fixed.index_status is IndexState.SKIPPED and fixed.capabilities["direct_read"] == "not_captured"


def test_server_folder_scan_uses_the_same_exclusions(env):  # noqa: F811
    folder = _make_folder(env["allowed"], "repo", {
        ".gitignore": "*.log\ncoverage/\n",
        "README.md": "# repo\n",
        "app.log": "noise",
        "coverage/index.html": "<html/>",
        ".pytest_cache/v/cache": "{}",
        "src/main.py": "print(1)\n",
        ".DS_Store": "x",
        "Dockerfile": "FROM python:3.11\n",
    })
    workspace = _open(env, folder)
    listed = _by_rel(env, workspace.workspace_id)
    assert set(listed) == {".gitignore", "README.md", "src/main.py", "Dockerfile"}
    assert listed["Dockerfile"].capabilities["direct_read"] == "supported"


def test_delete_preview_states_what_is_removed_and_kept(env):  # noqa: F811
    folder = _make_folder(env["allowed"], "keep", {"a.md": "x", "b/c.md": "yy"})
    workspace = _open(env, folder)
    preview = env["manager"].delete_preview(workspace.workspace_id, env["scope"])
    assert preview["files"] == 2 and preview["bytes"] == 3 and preview["stored_files_deleted"] is False
    assert "원본 폴더와 파일" in preview["kept"]
    env["manager"].delete_workspace(workspace.workspace_id, env["scope"])
    assert (folder / "a.md").read_text() == "x" and (folder / "b" / "c.md").exists()

    managed = env["manager"].create_workspace(env["scope"], "managed")
    assert env["manager"].delete_preview(managed.workspace_id, env["scope"])["stored_files_deleted"] is True
    browser = env["manager"].create_local_browser_workspace(env["scope"], "br", client_handle_id="h")
    assert env["manager"].delete_preview(browser.workspace_id, env["scope"])["stored_files_deleted"] is False
