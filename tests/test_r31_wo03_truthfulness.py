"""WO-R3.1 WO-03: a save claim the tools did not back is corrected by the runtime."""

from __future__ import annotations

import json

from app.runtime import truthfulness
from app.runtime.state import AgentState
from app.schemas.gateway import GatewayMessage


def _tool(name, payload):
    return GatewayMessage(role="tool", name=name, tool_call_id="t", content=json.dumps(payload))


def _state(answer, *tools):
    return AgentState(run_id="r", service_id="hd2ai-beta", status="completed", final_answer=answer,
                      messages=[GatewayMessage(role="user", content="x"), *tools])


def test_production_uat_case_download_link_only_is_corrected():
    state = _state("report.docx가 워크스페이스에 저장되었습니다.\n\n📥 report.docx 다운로드",
                   _tool("docx.from_markdown", {"status": "ok", "result": {"file_id": "docx_1", "download_path": "/x"}}))
    finding = truthfulness.apply(state)
    assert finding["code"] == "unverified_save_claim" and finding["download_only"] is True
    assert state.status == "partial"
    assert "워크스페이스 저장이 확인되지 않았습니다" in state.final_answer
    assert "다운로드 링크로만" in state.final_answer
    assert state.claim_checks == [{"code": "unverified_save_claim", "download_only": True}]


def test_a_verified_save_is_left_alone():
    state = _state("sales.xlsx를 워크스페이스에 저장했습니다.",
                   _tool("workspace_create_document", {"status": "ok", "result": {"saved": True, "file_id": "wf_1"}}))
    assert truthfulness.apply(state) is None
    assert state.status == "completed" and "확인되지" not in state.final_answer


def test_saved_false_does_not_count_as_a_save():
    state = _state("문서를 워크스페이스에 저장했어요.",
                   _tool("workspace_create_document", {"status": "error", "error": {"context": {"saved": False}}}))
    assert truthfulness.apply(state)["code"] == "unverified_save_claim"


def test_answers_without_a_save_claim_are_not_touched():
    for answer in ("다운로드 링크를 만들었습니다.", "워크스페이스의 spec.pdf를 읽었습니다.", "저장하려면 승인이 필요해요."):
        state = _state(answer)
        assert truthfulness.apply(state) is None and state.final_answer == answer
