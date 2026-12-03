"""WO-R33 WP-06: vision-grounded autonomous verification loop (AGTools faked at the HTTP edge)."""
from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace

import pytest

from app.verification.criteria import freeze_criteria
from app.verification.service import VerificationService, aggregate
from app.workspace.contracts import WorkspaceWriteRequest

from tests.test_r2_workspace_am01_folder import Scope, env  # noqa: F401 (fixture)

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()


def capture_ok(fidelity="layout", checks=None, pages=2):
    async def capture(data, name, limits, scope):
        import hashlib

        scope._verified_bytes = data  # WP-06: the judge sees the copy under verification (staged or live)

        return {"render_mode": "layout" if fidelity == "layout" else fidelity, "fidelity": fidelity,
                "renderer": {"name": "libreoffice", "version": "LibreOffice 7.4"}, "page_count": pages,
                "captured_pages": pages, "truncated": False, "limitation": "" if fidelity != "none" else "no soffice",
                "source_sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
                "pages": [] if fidelity == "none" else [{"page": n, "width": 800, "height": 600, "sha256": f"sha256:p{n}",
                                                         "png_base64": PNG} for n in range(1, pages + 1)],
                "checks": checks if checks is not None else [
                    {"id": "non_empty", "status": "pass", "detail": "ok"}, {"id": "opens", "status": "pass", "detail": "ok"},
                    {"id": "slides_present", "status": "pass", "detail": "2 slides"},
                    {"id": "shapes_within_slide", "status": "pass", "detail": "0 outside"}]}
    return capture


def judge_with(verdict_by_content):
    calls = []

    async def judge(pages, criteria, total, scope):
        calls.append([c["id"] for c in criteria])
        content = getattr(scope, "_verified_bytes", None)
        if content is None:
            content = scope._current_content() if hasattr(scope, "_current_content") else b""
        verdict = verdict_by_content(content)
        return {"available": True, "model": "gw/vision-model", "capability_source": "gateway:model-capabilities",
                "pages": [{"page": p["page"], "ok": True, "verdicts": [{"id": c["id"], "verdict": verdict,
                                                                        "evidence": f"{verdict} on page {p['page']}"}
                                                                       for c in criteria]} for p in pages]}
    judge.calls = calls
    return judge


@pytest.fixture()
def setup(env, tmp_path, monkeypatch):  # noqa: F811
    # the deck here is placeholder bytes, not a real PPTX: structural integrity is covered with real
    # files in test_r34_wp06_transaction.py, so these R3.3 loop tests stub it as passing.
    from app.verification import integrity

    real_check = integrity.check
    monkeypatch.setattr(integrity, "check", lambda kind, original, fixed: real_check(kind, original, fixed)
                        if kind in ("markdown", "text", "html") else {"ok": True, "checks": [], "failed": []})
    manager = env["manager"]
    scope = env["scope"]
    ws = manager.create_workspace(scope, "proj").workspace_id
    written = manager.write_file(ws, scope, WorkspaceWriteRequest(path="slides/deck.pptx", content="v1-broken"))
    file_id = written.file.file_id
    scope._current_content = lambda: manager.read_file(ws, file_id, scope).bytes
    return SimpleNamespace(manager=manager, scope=scope, ws=ws, file_id=file_id, root=str(tmp_path / "vrf"))


def service(setup, **kwargs):
    return VerificationService(root=setup.root, manager_factory=lambda: setup.manager,
                               rules=lambda key, default: default, **kwargs)


def test_criteria_are_frozen_per_type_and_requirements():
    frozen = freeze_criteria("pptx", requirements="표가 슬라이드 밖으로 넘치지 않을 것\n요약 슬라이드에 매출 수치 포함")
    ids = [c["id"] for c in frozen["criteria"]]
    assert ids[:2] == ["file-opens", "slides-present"] and "no-visual-overflow" in ids
    assert {c["id"]: c["type"] for c in frozen["criteria"]}["user-1"] == "visual"
    assert {c["id"]: c["type"] for c in frozen["criteria"]}["user-2"] == "content"
    assert frozen["checksum"] == freeze_criteria("pptx", requirements="표가 슬라이드 밖으로 넘치지 않을 것\n요약 슬라이드에 매출 수치 포함")["checksum"]


def test_go_needs_deterministic_and_visual_evidence(setup):
    svc = service(setup, capture=capture_ok(), judge=judge_with(lambda content: "pass"))
    record = svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id, requirements="")
    result = asyncio.run(svc.run(record, setup.scope))
    assert result["verdict"] == "GO" and result["iterations_used"] == 1
    iteration = result["iterations"][0]
    assert iteration["artifact"]["revision"] == 1 and iteration["artifact"]["content_hash"].startswith("sha256:")
    assert iteration["render"]["fidelity"] == "layout" and iteration["render"]["renderer"]["name"] == "libreoffice"
    assert iteration["vision"]["model"] == "gw/vision-model"
    assert all(page["image"] for page in iteration["pages"])
    steps = [event["step"] for event in result["timeline"]]
    assert steps[:4] == ["criteria_frozen", "artifact_resolved", "deterministic_checks", "rendered"] and steps[-1] == "verdict"
    assert svc.evidence_file(result["run_id"], iteration["pages"][0]["image"], setup.scope).is_file()
    with pytest.raises(Exception):
        svc.load(result["run_id"], Scope(owner_id="intruder"))


def test_vision_alone_is_not_go_and_missing_renderer_is_unverified(setup):
    no_checks = capture_ok(checks=[])
    svc = service(setup, capture=no_checks, judge=judge_with(lambda content: "pass"))
    result = asyncio.run(svc.run(svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id), setup.scope))
    assert result["verdict"] == "UNVERIFIED"
    svc = service(setup, capture=capture_ok(fidelity="none"), judge=judge_with(lambda content: "pass"))
    result = asyncio.run(svc.run(svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id), setup.scope))
    assert result["verdict"] == "UNVERIFIED"
    visual = [c for c in result["iterations"][0]["criteria"] if c["id"] == "no-visual-overflow"][0]
    assert visual["status"] == "unverified" and "no soffice" in visual["evidence"]

    async def no_vision(pages, criteria, total, scope):
        return {"available": False, "reason": "capability_absent", "pages": []}

    svc = service(setup, capture=capture_ok(), judge=no_vision)
    assert asyncio.run(svc.run(svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id), setup.scope))["verdict"] == "UNVERIFIED"


def test_correction_loop_writes_new_revision_and_reverifies(setup):
    async def corrector(task, scope):
        setup.manager.write_file(task["workspace_id"], scope, WorkspaceWriteRequest(path=task["path"], content="v2-fixed"))
        return {"run_id": "run_fix", "status": "completed"}

    judge = judge_with(lambda content: "pass" if content == b"v2-fixed" else "fail")
    svc = service(setup, capture=capture_ok(), judge=judge, corrector=corrector)
    record = svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id, auto_correct=True)
    result = asyncio.run(svc.run(record, setup.scope))
    assert [it["verdict"] for it in result["iterations"]] == ["NO_GO", "GO"]
    assert result["verdict"] == "GO"
    assert result["artifact"]["original_revision"] == 1 and result["artifact"]["final_revision"] == 2
    original = setup.manager.read_file(setup.ws, setup.file_id, setup.scope, revision=1)
    assert original.bytes == b"v1-broken"  # original revision preserved
    assert result["iterations"][0]["correction"]["ok"] is True


def test_no_progress_side_effects_and_max_iterations(setup):
    async def no_change(task, scope):
        return {"run_id": "r", "status": "completed"}

    svc = service(setup, capture=capture_ok(), judge=judge_with(lambda c: "fail"), corrector=no_change)
    result = asyncio.run(svc.run(svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id, auto_correct=True), setup.scope))
    assert result["verdict"] == "NO_GO" and result["stop_reason"] == "correction_no_change"

    async def touches_other(task, scope):
        setup.manager.write_file(task["workspace_id"], scope, WorkspaceWriteRequest(path="other.md", content="x"))
        setup.manager.write_file(task["workspace_id"], scope, WorkspaceWriteRequest(path=task["path"], content="v3"))
        return {"run_id": "r", "status": "completed"}

    svc = service(setup, capture=capture_ok(), judge=judge_with(lambda c: "fail"), corrector=touches_other)
    result = asyncio.run(svc.run(svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id, auto_correct=True), setup.scope))
    assert result["stop_reason"] == "correction_unexpected_side_effects"

    counter = {"n": 0}

    async def keeps_failing(task, scope):
        counter["n"] += 1
        setup.manager.write_file(task["workspace_id"], scope, WorkspaceWriteRequest(path=task["path"], content=f"try-{counter['n']}"))
        return {"run_id": "r", "status": "completed"}

    async def judge(pages, criteria, total, scope):
        # alternate the failing criterion with the artifact's content (stable across confirmation calls)
        content = setup.scope._verified_bytes
        tag = "fail-b" if content in (b"try-1", b"try-3") else "fail-a"
        ids = [c["id"] for c in criteria]
        failing = (["no-visual-overflow"] if tag == "fail-a" else ["user-1"])[0]
        if failing not in ids:
            failing = ids[0]
        return {"available": True, "model": "m", "pages": [{"page": 1, "verdicts": [
            {"id": c["id"], "verdict": "fail" if c["id"] == failing else "pass", "evidence": tag} for c in criteria]}]}

    svc = service(setup, capture=capture_ok(pages=1), judge=judge, corrector=keeps_failing)
    record = svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id, auto_correct=True,
                        requirements="요약 슬라이드에 매출 수치 포함")  # two vision criteria that alternate
    result = asyncio.run(svc.run(record, setup.scope))
    assert result["iterations_used"] == 3 and result["stop_reason"] == "max_iterations"


def test_aggregate_rules():
    det = {"method": "deterministic", "required": True, "status": "pass"}
    assert aggregate([det, {"method": "vision", "required": True, "status": "pass"}]) == "GO"
    assert aggregate([det, {"method": "vision", "required": True, "status": "fail"}]) == "NO_GO"
    assert aggregate([det, {"method": "vision", "required": False, "status": "unverified"}]) == "GO"
    assert aggregate([{"method": "vision", "required": True, "status": "pass"}]) == "UNVERIFIED"
    assert aggregate([{"method": "vision", "required": True, "status": "not_applicable"}]) == "NOT_APPLICABLE"


def test_required_content_missing_on_every_page_is_a_fail(setup):
    async def judge(pages, criteria, total, scope):
        return {"available": True, "model": "m", "pages": [{"page": p["page"], "verdicts": [
            {"id": c["id"], "verdict": "not_applicable" if c["id"].startswith("user-") else "pass", "evidence": "없음"}
            for c in criteria]} for p in pages]}

    svc = service(setup, capture=capture_ok(pages=2), judge=judge)
    record = svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id, requirements="'다음 주 계획' 절이 있을 것")
    result = asyncio.run(svc.run(record, setup.scope))
    user = [c for c in result["iterations"][0]["criteria"] if c["id"] == "user-1"][0]
    assert user["status"] == "fail" and result["verdict"] == "NO_GO"


def test_content_requirement_shown_on_one_page_passes_the_document(setup):
    async def judge(pages, criteria, total, scope):
        return {"available": True, "model": "m", "pages": [{"page": p["page"], "verdicts": [
            {"id": c["id"], "verdict": ("pass" if p["page"] == 1 else "fail") if c["id"].startswith("user-") else "pass",
             "evidence": "표" } for c in criteria]} for p in pages]}

    svc = service(setup, capture=capture_ok(pages=2), judge=judge)
    record = svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id, requirements="표에 Q1~Q4 매출이 보일 것")
    result = asyncio.run(svc.run(record, setup.scope))
    assert result["verdict"] == "GO"


def test_a_visual_fail_must_be_reproduced(setup):
    answers = iter(["fail", "pass", "fail", "fail"])

    async def judge(pages, criteria, total, scope):
        verdict = next(answers)
        return {"available": True, "model": "m", "pages": [{"page": p["page"], "verdicts": [
            {"id": c["id"], "verdict": verdict, "evidence": verdict} for c in criteria if c["id"] == "no-visual-overflow"]}
            for p in pages]}

    svc = service(setup, capture=capture_ok(pages=1), judge=judge)
    flaky = asyncio.run(svc.run(svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id), setup.scope))
    assert flaky["verdict"] == "UNVERIFIED"  # fail, then pass: not a NO-GO
    steady = asyncio.run(svc.run(svc.create(setup.scope, workspace_id=setup.ws, file_id=setup.file_id), setup.scope))
    assert steady["verdict"] == "NO_GO"  # fail twice: confirmed


def test_a_correction_that_drops_content_is_rejected(setup):
    setup.manager.write_file(setup.ws, setup.scope, WorkspaceWriteRequest(path="reports/w.md", content="# 보고\n\n## 지표\n| a | b |\n|---|---|\n| 1 | 2 |\n"))
    file_id = [f for f in setup.manager.list_files(setup.ws, setup.scope, recursive=True) if f.name == "w.md"][0].file_id
    seen = {}

    async def corrector(task, scope):
        seen["text"] = task["current_text"]
        setup.manager.write_file(task["workspace_id"], scope, WorkspaceWriteRequest(path=task["path"], content="# 보고\n\n## 계획\n- 새 항목\n"))
        return {"run_id": "r"}

    svc = service(setup, capture=capture_ok(pages=1, checks=[{"id": "non_empty", "status": "pass", "detail": "ok"},
                                                              {"id": "opens", "status": "pass", "detail": "ok"},
                                                              {"id": "utf8_text", "status": "pass", "detail": "ok"}]),
                  judge=judge_with(lambda c: "fail"), corrector=corrector)
    record = svc.create(setup.scope, workspace_id=setup.ws, file_id=file_id, requirements="계획 절이 있을 것", auto_correct=True)
    result = asyncio.run(svc.run(record, setup.scope))
    assert "| 1 | 2 |" in seen["text"]
    assert result["stop_reason"] == "correction_removed_content" and result["verdict"] == "NO_GO"
