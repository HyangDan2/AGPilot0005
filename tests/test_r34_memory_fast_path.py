"""WO-R34 WP-03 / FIX-01: memory fast path — cached parse, scale, read-after-write, scope."""

from __future__ import annotations

import pytest

from app.library.project import ProductMemory, ProjectCustomizations
from app.workspace.contracts import WorkspaceWriteRequest
from tests.test_r2_workspace_am01_folder import Scope, env  # noqa: F401 (fixture)


@pytest.fixture()
def project(env, tmp_path):  # noqa: F811
    env["settings"].max_file_bytes = 20 * 1024 * 1024
    env["settings"].max_workspace_bytes = 10 ** 10
    env["manager"].storage.max_file_bytes = 20 * 1024 * 1024
    return ProjectCustomizations(lambda: env["manager"], product_memory=ProductMemory(str(tmp_path / "p.json")))


def _bulk(env, ws, per_category):  # noqa: F811
    for category in ("architecture", "decisions", "known-issues", "lessons-learned"):
        parts = [f"# {category}\n"]
        for i in range(per_category):
            parts.append(f"## {category} item {i} topic{i % 97}\n<!-- agcore:memory id=m-{category[:3]}{i:05d} source=\"user\" "
                         f"created=2026-12-01 updated=2026-12-01 verified=true -->\nBody text {i} about cache warm path number{i}.\n")
        env["manager"].write_file(ws, env["scope"], WorkspaceWriteRequest(path=f".agcore/memory/{category}.md",
                                                                          content="\n".join(parts), create_parents=True))


def test_ten_thousand_entries_no_silent_loss_and_cached(env, project):  # noqa: F811
    ws = env["manager"].create_workspace(env["scope"], "mem10k").workspace_id
    _bulk(env, ws, 2500)
    first = project.memory_context(ws, env["scope"], "decisions item 1234 topic70")
    assert first["status"]["entries_total"] == 10_000 and not first["status"]["errors"]
    assert "m-dec01234" in first["entries"]
    parses = project.snapshot_stats["parse_files"]
    second = project.memory_context(ws, env["scope"], "known-issues item 77")
    assert second["status"]["cache"] == "hit"
    assert project.snapshot_stats["parse_files"] == parses  # 0 memory parses on an unchanged turn


def test_read_after_write_and_scope_isolation(env, project):  # noqa: F811
    ws = env["manager"].create_workspace(env["scope"], "raw").workspace_id
    project.add_memory(ws, env["scope"], category="decisions", title="Staging region is Seoul", body="Deploy staging to Seoul only.")
    assert project.memory_context(ws, env["scope"], "staging region")["entries"]
    added = project.add_memory(ws, env["scope"], category="decisions", title="Backup window 02:30 KST",
                               body="Nightly backup window starts 02:30 KST.")
    after = project.memory_context(ws, env["scope"], "backup window")
    assert added["entry"]["id"] in after["entries"]  # visible on the very next turn
    other = Scope(owner_id="someone_else")
    with pytest.raises(Exception):
        project.memory_context(ws, other, "backup window")  # cached snapshot is never served across scopes


def test_ranking_matches_r33_score(env, project):  # noqa: F811
    ws = env["manager"].create_workspace(env["scope"], "rank").workspace_id
    for title, body in [("PDF export uses PyMuPDF Story", "Use Story for layout."), ("Cache TTL is 300s", "API cache."),
                        ("Login uses OIDC", "Admin login via OIDC.")]:
        project.add_memory(ws, env["scope"], category="decisions", title=title, body=body)
    expected = [e["id"] for e in project.memory_entries(ws, env["scope"], query="pdf export layout")][:4]
    got = project.memory_context(ws, env["scope"], "pdf export layout")["entries"]
    assert got and got == expected[: len(got)]


def test_workspace_default_uses_configured_core_state(tmp_path, monkeypatch):
    from app.workspace.config import WorkspaceSettings

    monkeypatch.setenv("AGCORE_STATE_DIR", str(tmp_path / "isolated"))
    settings = WorkspaceSettings(db_path="", storage_root="")
    assert settings.resolved_db_path() == tmp_path / "isolated" / "workspace.db"
    assert settings.resolved_storage_root() == tmp_path / "isolated" / "workspace-storage"
