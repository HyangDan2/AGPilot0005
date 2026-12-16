"""WO-B01-S05-UAT-HF03-CLOSE-01 targeted tests (each fails on HF03 QA1 f3783ad and passes on CLOSE-01).

F01: the run snapshot carries the server's record of each applied decision (approval_id + decision), so a
client that lost the reply settles it from that record instead of guessing from the run status.
"""
from __future__ import annotations

import json

from tests.test_b01_s02_u21_attachment_registry import agtools  # noqa: F401
from tests.test_b01_s05_uat_hf02_close03 import _approval_env


async def _paused(client, monkeypatch, label, path, headers):
    from tests.test_b01_s04_control import call, reply
    from tests.test_r35_fix002_a2_http_gate import _wait_for_status

    manager, alice, ws_id = _approval_env(monkeypatch, label, [
        reply(call("call_wf_1", "workspace.create_file", path=path, content="x")),
        reply(content=f"{path} 파일을 만들었습니다."),
    ])
    started = await client.post("/api/v1/agent/runs", headers=headers, json={
        "message": path, "workspace_id": ws_id, "conversation_id": f"conv-{label}"})
    run_id = started.json()["run_id"]
    paused = await _wait_for_status(client, run_id, headers, {"awaiting_approval"})
    return run_id, paused


async def test_f01_run_snapshot_records_the_applied_decision_by_approval_id(monkeypatch):
    import httpx
    from app.main import app
    from tests.test_r35_fix002_a2_http_gate import _auth_headers, _wait_for_status

    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        run_id, paused = await _paused(client, monkeypatch, "f01a", "f01a.md", headers)
        pa = paused["pending_approval"]
        assert paused["approval_decisions"] == []
        ok = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
            "decision": "approve", "tool_name": pa["tool_name"], "expected_approval_id": pa["approval_id"],
            "expected_args_hash": pa["args_hash"]})
        assert ok.status_code == 200, ok.text
        snap = await _wait_for_status(client, run_id, headers, {"completed", "partial", "failed"})
        decisions = snap["approval_decisions"]
        assert [(d["approval_id"], d["decision"]) for d in decisions] == [(pa["approval_id"], "approve")]
        assert isinstance(decisions[0]["decided_at"], float)
        # A refused second decision adds nothing to the record.
        again = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
            "decision": "deny", "expected_approval_id": pa["approval_id"]})
        assert again.status_code == 409
        snap = (await client.get(f"/api/v1/agent/runs/{run_id}", headers=headers)).json()
        assert len(snap["approval_decisions"]) == 1


async def test_f01_denial_and_refused_decisions_are_recorded_exactly(monkeypatch):
    import httpx
    from app.main import app
    from tests.test_r35_fix002_a2_http_gate import _auth_headers

    headers = _auth_headers(tenant="tenant-a", user="alice", service="hd2ai-beta")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        run_id, paused = await _paused(client, monkeypatch, "f01b", "f01b.md", headers)
        pa = paused["pending_approval"]
        # A decision for another approval id is refused and not recorded.
        wrong = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
            "decision": "deny", "expected_approval_id": "apv-other"})
        assert wrong.status_code == 409
        snap = (await client.get(f"/api/v1/agent/runs/{run_id}", headers=headers)).json()
        assert snap["approval_decisions"] == [] and snap["status"] == "awaiting_approval"
        denied = await client.post(f"/api/v1/agent/runs/{run_id}/approve", headers=headers, json={
            "decision": "deny", "expected_approval_id": pa["approval_id"]})
        assert denied.status_code == 200, denied.text
        snap = (await client.get(f"/api/v1/agent/runs/{run_id}", headers=headers)).json()
        assert snap["status"] == "cancelled"
        assert [(d["approval_id"], d["decision"]) for d in snap["approval_decisions"]] == [(pa["approval_id"], "deny")]


# --------------------------------------------------------------------------- F06 catalogue state / F04 skill identity

from tests.test_b01_s05_uat_hf03 import _catalogue_env, _get  # noqa: E402


async def test_f06_a_complete_catalogue_says_ok_even_when_nothing_is_available(monkeypatch, tmp_path):
    _catalogue_env(monkeypatch, tmp_path, "f06ok", [])
    payload = (await _get("/api/v1/commands")).json()
    assert payload["catalogue_status"] == {"state": "ok", "errors": []}
    assert not any(item["available"] for item in payload["catalogue"])  # a real empty answer, not a failure


async def test_f06_a_catalogue_that_cannot_be_built_is_reported_not_returned_as_empty(monkeypatch, tmp_path):
    from app.workflow.omni import OmniRuntimeBridge

    _catalogue_env(monkeypatch, tmp_path, "f06boom", ["web.search", "math.calculate"])

    def boom(self, *a, **k):
        raise RuntimeError("secret-internal-detail /srv/x")

    monkeypatch.setattr(OmniRuntimeBridge, "build_tool_runtime", boom)
    response = await _get("/api/v1/commands")
    assert response.status_code == 200
    payload = response.json()
    assert payload["catalogue"] == [] and payload["allowed_tools"] == []
    assert payload["catalogue_status"] == {"state": "unavailable", "errors": ["catalogue_unavailable"]}  # QA1: plain []
    web = next(c for c in payload["commands"] if c["command"] == "/web")
    assert not web["available"] and "도구 목록을 확인하지 못해" in web["reason"]
    assert "secret-internal-detail" not in response.text


async def test_f06_a_failed_provider_sync_makes_the_catalogue_partial(monkeypatch, tmp_path):
    from app.tools import policy

    _catalogue_env(monkeypatch, tmp_path, "f06part", ["math.calculate"])
    store = policy.tool_policy
    data = store.load()
    data["providers"]["agtools"].update({"last_sync_ok": False, "last_error": "agtools_manifest_fetch_failed:refused"})
    store.save(data)
    payload = (await _get("/api/v1/commands")).json()
    assert payload["catalogue_status"] == {"state": "partial", "errors": ["provider_sync_failed:agtools"]}
    assert any(item["available"] for item in payload["catalogue"])
    assert "refused" not in json.dumps(payload["catalogue_status"])


async def test_f04_skills_carry_the_runtime_checksum_and_name_conflicts_are_reported(monkeypatch, tmp_path):
    from app.library import scoped
    from app.workflow import omni
    from app.workflow.skills import SkillSummary

    ws_id = _catalogue_env(monkeypatch, tmp_path, "f04", ["math.calculate"])

    class Engine:
        project_conflicts = [{"skill": "report", "code": "shadows_library_skill"}]

        def discover_skills(self):
            return [SkillSummary(name="report", version="1.0.0", description="d", scope="global", checksum="sha256:abc")]

    omni.get_omni_bridge().runtime.skills = Engine()  # the bridge _catalogue_env installed
    monkeypatch.setattr(scoped.get_scoped_catalog(), "engine_for", lambda base, wid, scope: base)
    payload = (await _get("/api/v1/commands", {"workspace_id": ws_id})).json()
    assert payload["dynamic"]["errors"] == {}, payload["dynamic"]
    assert payload["dynamic"]["skills"] == [
        {"name": "report", "description": "d", "scope": "global", "version": "1.0.0", "checksum": "sha256:abc"}]
    assert payload["dynamic"]["skill_conflicts"] == [{"skill": "report", "code": "shadows_library_skill"}]


# --------------------------------------------------------------------------- F05 save claim vs written path


def _write(path=None, name=None, call_path=None, ok=True, call_id="c1"):
    from app.schemas.gateway import FunctionCall, GatewayMessage, ToolCall

    file = {"file_id": "wf_1"}
    if path:
        file["path"] = path
    if name:
        file["name"] = name
    payload = {"status": "ok", "result": {"file": file}} if ok else {"status": "error", "error": {"code": "x"}}
    msgs = []
    if call_path is not None:
        msgs.append(GatewayMessage(role="assistant", content=None, tool_calls=[ToolCall(id=call_id, function=FunctionCall(
            name="workspace.create_file", arguments=json.dumps({"path": call_path, "content": "x"})))]))
    msgs.append(GatewayMessage(role="tool", name="workspace.create_file", tool_call_id=call_id, content=json.dumps(payload)))
    return msgs


def test_f05_same_name_in_another_folder_is_not_evidence():
    from app.runtime.truthfulness import check_save_claim

    wrote_b = _write(path="folderB/report.md", name="report.md")
    finding = check_save_claim("워크스페이스의 folderA/report.md에 저장했습니다.", wrote_b)  # QA1: accepted by name
    assert finding and finding["unverified_targets"] == ["foldera/report.md"]
    assert check_save_claim("워크스페이스의 folderB/report.md에 저장했습니다.", wrote_b) is None
    assert check_save_claim("워크스페이스의 `./folderB\\report.md`에 저장했습니다.", wrote_b) is None  # normalized spelling
    assert check_save_claim("워크스페이스에 report.md를 저장했습니다.", wrote_b) is None  # bare name: that file was written


def test_f05_two_separate_files_multiple_claims_and_failures():
    from app.runtime.truthfulness import check_save_claim

    both = _write(path="a/x.md", call_id="c1") + _write(path="b/y.md", call_id="c2")
    assert check_save_claim("워크스페이스에 a/x.md와 b/y.md를 저장했습니다.", both) is None
    finding = check_save_claim("워크스페이스에 a/x.md, b/y.md, c/z.md를 저장했습니다.", both)
    assert finding["unverified_targets"] == ["c/z.md"]
    failed = _write(path="a/x.md", ok=False)
    assert check_save_claim("워크스페이스에 a/x.md를 저장했습니다.", failed)["code"] == "unverified_save_claim"
    assert check_save_claim("워크스페이스에 a/x.md를 저장하지 못했습니다.", failed) is None  # negated


def test_f05_call_arguments_identify_a_write_whose_result_names_nothing():
    from app.runtime.truthfulness import check_save_claim

    by_call = _write(call_path="reports/q4.md")
    assert check_save_claim("워크스페이스의 reports/q4.md에 저장했습니다.", by_call) is None
    assert check_save_claim("워크스페이스의 drafts/q4.md에 저장했습니다.", by_call)["unverified_targets"] == ["drafts/q4.md"]


def test_f05_ambiguous_evidence_is_unconfirmable_not_accepted():
    from app.runtime.truthfulness import check_save_claim

    name_only = _write(name="report.md")  # the folder of this write is unknown
    finding = check_save_claim("워크스페이스의 folderA/report.md에 저장했습니다.", name_only)
    assert finding["unconfirmable_targets"] == ["foldera/report.md"] and "unverified_targets" not in finding
    assert "확인할 수 없습니다" in finding["notice"]
    anonymous = _write()  # neither the result nor the call names a target
    assert check_save_claim("워크스페이스에 a.md를 저장했습니다.", anonymous) is None  # one anonymous write, one claim (R31 rule)
    finding = check_save_claim("워크스페이스에 a.md와 b.md를 저장했습니다.", anonymous)
    assert finding["unconfirmable_targets"] == ["a.md", "b.md"]


# --------------------------------------------------------------------------- F02 catalogue vs run: rules


async def test_f02_workspace_rules_read_the_same_in_the_catalogue_as_in_a_run(monkeypatch, tmp_path):
    import types

    from app.library import scoped
    from app.workflow import omni
    from app.workflow.authorization import RuleViolation

    ws_id = _catalogue_env(monkeypatch, tmp_path, "f02", ["math.calculate", "system.get_datetime", "workspace_read_file"])
    rules = [{"key": "tools.deny", "value": ["math.calculate"], "category": "tools", "priority": 10, "rule_id": "r1"},
             {"key": "tools.approval_required", "value": ["system.get_datetime"], "category": "tools", "priority": 10, "rule_id": "r2"}]
    monkeypatch.setattr(scoped, "project_rules", lambda project, wid, scope: list(rules) if wid == ws_id else [])

    bound = (await _get("/api/v1/commands", {"workspace_id": ws_id})).json()
    tools = {item["name"]: item for item in bound["catalogue"]}
    # QA1 built the catalogue with no rules: math.calculate looked runnable and the approval was missing
    assert tools["math.calculate"]["available"] is False and tools["math.calculate"]["reason_code"] == "rule_denied"
    assert tools["system.get_datetime"]["available"] is True and tools["system.get_datetime"]["approval_required"] is True
    assert bound["catalogue_scope"]["rules"] == "library+workspace"

    # the run's own runtime, built by the same bridge for the same caller and Workspace, agrees
    from tests.test_b01_s05_uat_hf03 import ExecutionScope
    alice = ExecutionScope("tenant-a", "alice", "hd2ai-beta", "user", True, "trusted_proxy", principal_kind="user")
    request = types.SimpleNamespace(workspace_id=ws_id, agent_id="general-agent", conversation_id=None, session_id=None,
                                    message="", workflow=None)
    run_runtime = omni.get_omni_bridge().shared_services(request, alice).tool_runtime
    try:
        run_runtime.rules.check_tool("math.calculate")
        denied_at_run = False
    except RuleViolation:
        denied_at_run = True
    assert denied_at_run is True
    assert bool(run_runtime.policy_for("system.get_datetime").approval_required) is True

    # the same rules do not leak into the general conversation
    general = {i["name"]: i for i in (await _get("/api/v1/commands")).json()["catalogue"]}
    assert general["math.calculate"]["available"] is True


# --------------------------------------------------------------------------- Q11 activation preview


def test_q11_preview_tracks_added_deleted_and_edited_reference_files_and_fails_closed(monkeypatch):
    from app.library import managed_authoring as ma
    from app.library.definitions import checksum_files

    approved = {"SKILL.md": "---\nname: s\n---\n" + "가" * 900, "references/a.md": "A"}
    bound = checksum_files(approved)
    current = dict(approved)
    monkeypatch.setattr(ma, "activation_binding", lambda *a: {"checksum": checksum_files(current), "files": dict(current)})
    snap = ma.activation_preview_snapshot("ws", None, "skills", "s", bound)
    assert snap["status"] == "ok" and len(snap["text"]) > 800 and "자 생략" not in snap["text"]  # >800 chars shown whole
    for change in ({"references/b.md": "B"}, {"references/a.md": "A2"}):  # added, edited
        current.update(change)
        assert ma.activation_preview_snapshot("ws", None, "skills", "s", bound)["status"] == "changed"
        current.clear(); current.update(approved)
    del current["references/a.md"]  # deleted
    changed = ma.activation_preview_snapshot("ws", None, "skills", "s", bound)
    assert changed["status"] == "changed" and [f["name"] for f in changed["manifest"]] == ["SKILL.md"]
    # no bound checksum: activation is refused (activation_binding_missing), so the preview is not "ok" (QA1: ok)
    assert ma.activation_preview_snapshot("ws", None, "skills", "s", None)["status"] == "unbound"
    monkeypatch.setattr(ma, "activation_binding", lambda *a: None)
    assert ma.activation_preview_snapshot("ws", None, "skills", "s", bound)["status"] == "unavailable"


def test_q11_unbound_preview_card_says_it_will_not_activate(monkeypatch):
    import importlib
    import inspect

    src = inspect.getsource(importlib.import_module("app.runtime.runner")._build_approval_preview_payload)
    assert 'preview_status == "unbound"' in src and "이 승인으로는 활성화되지 않습니다" in src
