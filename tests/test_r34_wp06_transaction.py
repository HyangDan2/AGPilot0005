"""WO-R34 WP-06: transactional verification — staged corrections, integrity, commit, coverage."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
from types import SimpleNamespace

import pytest

from app.verification import integrity
from app.runtime.recovery import screen, workspace_target
from app.schemas.agent import ToolExecutionTrace
from app.schemas.gateway import ToolCall
from app.workspace.contracts import WorkspaceWriteRequest
from app.workspace.manager import WorkspaceFailure

from tests.test_r2_workspace_am01_folder import Scope, env  # noqa: F401 (fixture)
from tests.test_r33_wp06_verification import capture_ok, judge_with, service

ORIGINAL = "# 보고\n\n## 지표\n| a | b |\n|---|---|\n| 1 | 2 |\n\n본문 한 줄\n"
FIXED = ORIGINAL + "\n## 계획\n- 새 항목\n"
MD_CHECKS = [{"id": "non_empty", "status": "pass", "detail": "ok"}, {"id": "opens", "status": "pass", "detail": "ok"},
             {"id": "utf8_text", "status": "pass", "detail": "ok"}]


@pytest.fixture()
def md(env, tmp_path):  # noqa: F811
    from types import SimpleNamespace

    manager, scope = env["manager"], env["scope"]
    ws = manager.create_workspace(scope, "proj").workspace_id
    written = manager.write_file(ws, scope, WorkspaceWriteRequest(path="reports/w.md", content=ORIGINAL))
    return SimpleNamespace(manager=manager, scope=scope, ws=ws, file_id=written.file.file_id,
                           live_hash=written.content_hash, root=str(tmp_path / "vrf"))


def _files(md):
    return {f.relative_path or f.path for f in md.manager.list_files(md.ws, md.scope, recursive=True)
            if getattr(f.kind, "value", f.kind) == "file"}


def test_a_failed_correction_is_discarded_and_the_live_file_is_untouched(md):
    async def corrector(task, scope):
        assert task["path"].startswith(".agcore/staging/") and task["file_id"] != md.file_id
        md.manager.write_file(task["workspace_id"], scope, WorkspaceWriteRequest(path=task["path"], content=FIXED, overwrite=True))
        return {"run_id": "r"}

    svc = service(md, capture=capture_ok(pages=1, checks=MD_CHECKS), judge=judge_with(lambda c: "fail"), corrector=corrector)
    record = svc.create(md.scope, workspace_id=md.ws, file_id=md.file_id, requirements="계획 절이 있을 것", auto_correct=True)
    result = asyncio.run(svc.run(record, md.scope))
    live = md.manager.get_file_metadata(md.ws, md.file_id, md.scope)
    assert result["verdict"] == "NO_GO"
    assert live.content_hash == md.live_hash and live.revision == 1
    tx = result["transaction"]
    assert tx["state"] == "discarded" and tx["live_unchanged"] is True
    assert not any(path.startswith(".agcore/staging") or "/.agcore/staging" in path for path in _files(md))
    states = [e["state"] for e in result["timeline"] if e.get("step") == "verification.state"]
    assert states[:2] == ["streaming", "staged"] and states[-1] == "discarded"


def test_go_on_the_staged_copy_commits_atomically_as_a_new_revision(md):
    async def corrector(task, scope):
        md.manager.write_file(task["workspace_id"], scope, WorkspaceWriteRequest(path=task["path"], content=FIXED, overwrite=True))
        return {"run_id": "r"}

    svc = service(md, capture=capture_ok(pages=1, checks=MD_CHECKS),
                  judge=judge_with(lambda c: "pass" if b"## \xea\xb3\x84\xed\x9a\x8d" in c else "fail"), corrector=corrector)
    record = svc.create(md.scope, workspace_id=md.ws, file_id=md.file_id, requirements="계획 절이 있을 것", auto_correct=True)
    result = asyncio.run(svc.run(record, md.scope))
    assert result["verdict"] == "GO" and result["transaction"]["state"] == "committed"
    live = md.manager.read_file(md.ws, md.file_id, md.scope)
    assert live.bytes.decode() == FIXED and live.revision == 2
    assert md.manager.read_file(md.ws, md.file_id, md.scope, revision=1).bytes.decode() == ORIGINAL
    assert live.content_hash == result['transaction']['verified_candidate']['content_hash']


@pytest.mark.parametrize('target', ['staged_bytes', 'staged_revision', 'canonical_revision'])
def test_verified_identity_cannot_change_before_commit(md, target):
    staged = {}

    async def corrector(task, scope):
        staged.update(task)
        md.manager.write_file(md.ws, scope, WorkspaceWriteRequest(path=task['path'], content=FIXED))
        return {'run_id': 'correction'}

    def verdict(content):
        if content.decode() == ORIGINAL:
            return 'fail'
        path = 'reports/w.md' if target == 'canonical_revision' else staged['path']
        replacement = {'canonical_revision': ORIGINAL, 'staged_revision': FIXED, 'staged_bytes': FIXED + '\nchanged'}[target]
        md.manager.write_file(md.ws, md.scope, WorkspaceWriteRequest(path=path, content=replacement))
        return 'pass'

    svc = service(md, capture=capture_ok(pages=1, checks=MD_CHECKS), judge=judge_with(verdict), corrector=corrector)
    record = svc.create(md.scope, workspace_id=md.ws, file_id=md.file_id, requirements='계획 절이 있을 것', auto_correct=True)
    result = asyncio.run(svc.run(record, md.scope))
    assert result['verdict'] == 'UNVERIFIED' and result['transaction']['state'] == 'human_review'
    live = md.manager.read_file(md.ws, md.file_id, md.scope)
    assert live.bytes.decode() == ORIGINAL and live.revision == (2 if target == 'canonical_revision' else 1)


def test_a_concurrent_user_edit_is_never_overwritten(md):
    async def corrector(task, scope):
        md.manager.write_file(task["workspace_id"], scope, WorkspaceWriteRequest(path=task["path"], content=FIXED, overwrite=True))
        return {"run_id": "r"}

    edited = {}

    def verdict(content):
        if b"## \xea\xb3\x84\xed\x9a\x8d" in content and not edited:
            # the user saves their own edit while the staged copy is being re-verified
            edited["w"] = md.manager.write_file(md.ws, md.scope, WorkspaceWriteRequest(
                path="reports/w.md", content=ORIGINAL + "사용자 편집\n", expected_content_hash=md.live_hash, overwrite=True))
            return "pass"
        return "pass" if edited else "fail"

    svc = service(md, capture=capture_ok(pages=1, checks=MD_CHECKS), judge=judge_with(verdict), corrector=corrector)
    record = svc.create(md.scope, workspace_id=md.ws, file_id=md.file_id, requirements="계획 절이 있을 것", auto_correct=True)
    result = asyncio.run(svc.run(record, md.scope))
    assert result["transaction"]["state"] == "human_review" and result["stop_reason"] == "commit_conflict"
    assert result["verdict"] == "UNVERIFIED"
    assert md.manager.read_file(md.ws, md.file_id, md.scope).bytes.decode() == ORIGINAL + "사용자 편집\n"


def test_two_commits_for_the_same_canonical_revision_publish_only_one(md):
    def commit(text):
        try:
            return md.manager.commit_verified_bytes(md.ws, md.file_id, md.scope, text.encode(),
                expected_revision=1, expected_hash=md.live_hash, expected_path='reports/w.md')
        except WorkspaceFailure as exc:
            assert exc.error.code in ('revision_conflict', 'content_conflict')
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(commit, (FIXED, FIXED + 'Concurrent alternative\n')))
    winner, = [result for result in results if result is not None]
    live = md.manager.read_file(md.ws, md.file_id, md.scope)
    assert live.revision == 2 and live.content_hash == winner.content_hash
    assert md.manager.read_file(md.ws, md.file_id, md.scope, revision=1).bytes.decode() == ORIGINAL


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['timeout', 'cancelled'])
async def test_verification_interruption_preserves_canonical_file(md, failure):
    rendering = asyncio.Event()

    async def capture(*_args):
        rendering.set()
        if failure == 'timeout':
            raise asyncio.TimeoutError
        await asyncio.Event().wait()

    svc = service(md, capture=capture)
    record = svc.create(md.scope, workspace_id=md.ws, file_id=md.file_id, auto_correct=True)
    task = asyncio.create_task(svc.run(record, md.scope))
    await rendering.wait()
    if failure == 'cancelled':
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    stored = service(md).load(record['run_id'], md.scope)
    assert stored['verdict'] == 'UNVERIFIED' and stored['stop_reason'] == failure
    assert md.manager.get_file_metadata(md.ws, md.file_id, md.scope).content_hash == md.live_hash


def test_restart_exposes_interrupted_commit_without_replaying_it(md):
    svc = service(md)
    record = svc.create(md.scope, workspace_id=md.ws, file_id=md.file_id)
    record['transaction']['state'] = 'committing'
    record['verdict'] = 'GO'
    svc._save(record)
    stored = service(md).load(record['run_id'], md.scope)
    assert stored['verdict'] == 'UNVERIFIED' and stored['transaction']['reason'] == 'commit_outcome_unknown'
    assert md.manager.get_file_metadata(md.ws, md.file_id, md.scope).content_hash == md.live_hash


def test_ambiguous_write_keeps_identity_across_rename_and_batch_aliases(md, monkeypatch):
    monkeypatch.setattr('app.workspace.runtime.get_runtime', lambda: SimpleNamespace(manager=md.manager))
    args = {'workspace_id': md.ws, 'path': 'reports/w.md'}
    trace = ToolExecutionTrace(step=1, tool_name='workspace_patch_file', tool_call_id='old', arguments=args,
                               status='failed', error_code='tool_timeout')
    trace._workspace_target = workspace_target(args, md.scope)
    assert trace._workspace_target == (md.ws, md.file_id)
    md.manager.rename_file(md.ws, md.file_id, md.scope, 'renamed.md')

    def call(mid, locator):
        return ToolCall(id=mid, function={'name': 'workspace_patch_file', 'arguments': json.dumps({
            'workspace_id': md.ws, **locator,
        })})

    calls = [call('by-file', {'file_id': md.file_id}), call('by-path', {'path': 'reports/renamed.md'})]
    execute, refused = screen([trace], calls, scope=md.scope)
    assert not execute and [reason['code'] for reason in refused] == ['write_outcome_unconfirmed'] * 2
    execute, refused = screen([], calls, scope=md.scope)
    assert execute == calls[:1] and refused[0]['code'] == 'duplicate_batch_write'


def test_truncated_page_coverage_turns_a_visual_pass_into_unverified(md):
    capture = capture_ok(pages=1, checks=MD_CHECKS)

    async def truncated(data, name, limits, scope):
        out = await capture(data, name, limits, scope)
        out.update(page_count=5, truncated=True)
        return out

    svc = service(md, capture=truncated, judge=judge_with(lambda c: "pass"))
    result = asyncio.run(svc.run(svc.create(md.scope, workspace_id=md.ws, file_id=md.file_id), md.scope))
    iteration = result["iterations"][0]
    assert iteration["coverage"] == {"mode": "selected_pages", "pages_total": 5, "pages_checked": 1,
                                     "page_budget": record_budget(result)}
    visual = [c for c in iteration["criteria"] if c.get("method") == "vision" and c.get("type") != "content"]
    assert visual and all(c["status"] == "unverified" for c in visual)


def record_budget(result):
    return result["limits"]["max_pages"]


# -- integrity on real files ----------------------------------------------------------------

def test_markdown_integrity():
    assert integrity.check("markdown", ORIGINAL.encode(), FIXED.encode())["ok"]
    dropped = integrity.check("markdown", ORIGINAL.encode(), "# 보고\n\n## 계획\n- 새 항목\n".encode())
    assert not dropped["ok"] and {"lines_kept", "headings_kept", "tables_kept"} <= set(dropped["failed"])
    assert integrity.check("markdown", b"x", b"x\n```\ncode")["failed"] == ["code_fences_balanced"]


def test_html_integrity_refuses_new_active_content():
    base = b"<p>a</p><table><tr><td>1</td></tr></table>"
    assert integrity.check("html", base, base + b"<p>b</p>")["ok"]
    assert "no_new_active_content" in integrity.check("html", base, base + b"<script>x()</script>")["failed"]
    assert "elements_kept" in integrity.check("html", base, b"<p>a</p>")["failed"]


def _docx(paragraphs, table_rows):
    import docx

    doc = docx.Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    if table_rows:
        doc.add_table(rows=table_rows, cols=2)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_docx_integrity():
    original = _docx(["가", "나", "다"], 3)
    assert integrity.check("docx", original, _docx(["가", "나", "다", "라"], 3))["ok"]
    assert "tables_kept" in integrity.check("docx", original, _docx(["가", "나", "다"], 2))["failed"]
    assert "paragraphs_kept" in integrity.check("docx", original, _docx(["가"], 3))["failed"]


def test_xlsx_integrity_refuses_formula_to_value():
    import openpyxl

    def book(c3):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws["A1"], ws["A2"], ws["A3"] = 1, 2, c3
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    assert integrity.check("xlsx", book("=A1+A2"), book("=A1+A2"))["ok"]
    assert "no_formula_to_value" in integrity.check("xlsx", book("=A1+A2"), book(3))["failed"]


def test_unparseable_staged_file_is_never_committed():
    result = integrity.check("docx", _docx(["가"], 0), b"not a zip")
    assert not result["ok"] and result["failed"] == ["parse"]


def test_candidate_gate_requires_vision_grant_and_never_stores_preview(md):
    from types import SimpleNamespace
    from pathlib import Path

    scope = SimpleNamespace(authenticated=True, service_id=md.scope.service_id)
    calls = []

    async def capture(*args):
        calls.append("render")
        return await capture_ok(pages=1, checks=MD_CHECKS)(*args)

    svc = service(md, capture=capture, judge=judge_with(lambda candidate: "pass"))
    first = asyncio.run(svc.check_candidate(scope, "proposal.html", b"<p>Preview</p>"))
    assert first == {"verdict": "UNVERIFIED", "reason": "vision_grant_unavailable"}
    assert not calls

    svc._rules = lambda key, default: [scope.service_id] if key == "verification.autonomous_vision_services" else default
    allowed = asyncio.run(svc.check_candidate(scope, "proposal.html", b"<p>Preview</p>"))
    assert allowed["verdict"] == "GO" and allowed["vision"]["used"]
    assert calls == ["render"]
    assert not list(Path(md.root).glob("vrf_*"))
    assert asyncio.run(svc.check_candidate(scope, "values.json", b"{oops"))["verdict"] == "NO_GO"
