"""WO-UAT-01 WP-04 (UAT-02, UAT-06, UAT-07, UAT-09 at unit level): server-side task continuity."""

from __future__ import annotations

import json

import pytest

from app.runtime import conversation_state as cs
from app.schemas.gateway import GatewayMessage


def tool_result(file_id, name, cursor, revision=1, content_hash="sha256:" + "a" * 64, start=1, end=3):
    payload = {"status": "ok", "result": {"file_id": file_id, "name": name, "revision": revision,
               "content_hash": content_hash, "reader_mode": "direct_parse", "next_cursor": cursor,
               "has_more": cursor is not None, "range": {"unit": "pages", "start": start, "end": end}}}
    return GatewayMessage(role="tool", name="workspace_read_file", tool_call_id="t", content=json.dumps(payload))


@pytest.mark.parametrize("text", ["계속", "ㅇㅇ", "ㅇㅇ 계속해줘", "다음 페이지", "나머지 항목도", "이어서", "응", "ok"])
def test_short_follow_ups_are_continuations(text):
    assert cs.is_continuation(text)


@pytest.mark.parametrize("text", ["두 번째 파일도 동일하게 분석해줘", "새 문서를 요약해 줘", "계속 같은 질문인데 표 3을 비교해서 정리해줘 자세히"])
def test_real_requests_are_not_mistaken_for_continuations(text):
    assert not cs.is_continuation(text)


def test_uat02_offer_then_yes_resumes_at_the_next_range(tmp_path):
    store = cs.ConversationStateStore(tmp_path / "state.db")
    key = ("t", "alice", "hd2ai-beta", "conv-1")
    state = cs.update_after_run({}, workspace_id="ws1", messages=[tool_result("f1", "spec.pdf", "CUR-NEXT")],
                                final_answer="3페이지까지 분석했습니다. 나머지 세부 항목도 계속할까요?")
    store.save(key, state)

    reloaded = cs.ConversationStateStore(tmp_path / "state.db").load(key)  # UAT-09: survives a restart
    reloaded, notes = cs.revalidate(reloaded, workspace_id="ws1",
                                    resolve_file=lambda ws, f: (1, "sha256:" + "a" * 64))
    line = cs.context_message(reloaded, notes, "ㅇㅇ")

    assert reloaded["pending"]["cursor"] == "CUR-NEXT" and reloaded["pending"]["answer_offered"]
    assert "file_id=f1" in line and "cursor=CUR-NEXT" in line and "다시 찾지 말고" in line


def test_state_never_crosses_owner_service_or_conversation(tmp_path):
    store = cs.ConversationStateStore(tmp_path / "state.db")
    store.save(("t", "alice", "hd2ai-beta", "conv-1"), {"workspace_id": "w", "documents": [{"file_id": "f"}], "pending": None})
    assert store.load(("t", "mallory", "hd2ai-beta", "conv-1")) == {}
    assert store.load(("t", "alice", "hd2ai-public", "conv-1")) == {}
    assert store.load(("t", "alice", "hd2ai-beta", "conv-2")) == {}


def test_uat06_two_documents_keep_their_own_positions_and_ambiguity_asks_the_user():
    state = cs.update_after_run({}, workspace_id="ws", messages=[
        tool_result("ws-pdf", "workspace.pdf", "C1"), tool_result("att-pdf", "attachment.pdf", "C2", start=4, end=6),
    ], final_answer="")
    assert [d["file_id"] for d in state["documents"]] == ["ws-pdf", "att-pdf"]
    assert state["documents"][1]["last_range"]["start"] == 4
    state["pending"] = None
    line = cs.context_message(state, [], "계속")
    assert "확인하세요" in line and "여러 개" in line


def test_uat07_deleted_changed_and_workspace_switch_are_detected():
    state = cs.update_after_run({}, workspace_id="ws", messages=[
        tool_result("gone", "gone.pdf", "C1"), tool_result("edited", "edited.pdf", "C2"),
    ], final_answer="")

    def resolve(ws, file_id):
        if file_id == "gone":
            raise PermissionError("revoked")
        return 2, "sha256:" + "b" * 64  # edited: new revision

    checked, notes = cs.revalidate(state, workspace_id="ws", resolve_file=resolve)
    assert [d["file_id"] for d in checked["documents"]] == ["edited"]
    assert checked["documents"][0]["stale"] and checked["documents"][0]["next_cursor"] is None
    assert checked["pending"] is None  # never continue a changed file from an old cursor
    assert any("reference_invalidated" in n for n in notes) and any("stale_reference" in n for n in notes)

    switched, notes = cs.revalidate(state, workspace_id="other-ws", resolve_file=resolve)
    assert switched["documents"] == [] and any("workspace_changed" in n for n in notes)


def test_continuation_is_never_an_approval():
    state = cs.update_after_run({}, workspace_id="ws", messages=[tool_result("f", "a.pdf", "C")], final_answer="")
    assert "별도 승인이 필요" in cs.context_message(state, [], "ㅇㅇ")


def test_runner_helpers_record_and_restore_against_the_real_workspace(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import importlib

    runner = importlib.import_module("app.runtime.runner")
    from app.workspace.config import WorkspaceSettings
    from app.workspace.manager import WorkspaceManager
    from app.workspace.runtime import set_runtime
    from app.workspace.storage import WorkspaceStorage
    from app.workspace.store import WorkspaceStore

    monkeypatch.setenv("AGCORE_CONVERSATION_STATE_DB", str(tmp_path / "conv.db"))
    settings = WorkspaceSettings.for_testing(tmp_path)
    manager = WorkspaceManager(WorkspaceStore(settings.resolved_db_path()),
                               WorkspaceStorage(settings.resolved_storage_root(), max_file_bytes=settings.max_file_bytes), settings)
    scope = SimpleNamespace(tenant_id="default_tenant", owner_id="alice", service_id="hd2ai-beta", authenticated=True)
    ws = manager.create_workspace(scope, "cont").workspace_id
    doc = manager.upload_file(ws, scope, "spec.pdf", [b"%PDF-1.7 v1"])
    set_runtime(SimpleNamespace(manager=manager))
    try:
        state = SimpleNamespace(tenant_id="default_tenant", owner_id="alice", service_id="hd2ai-beta",
                                conversation_id="c1", workspace_id=ws, final_answer="나머지도 계속할까요?",
                                messages=[tool_result(doc.file_id, "spec.pdf", "CUR", revision=doc.revision,
                                                      content_hash=doc.content_hash)])
        runner._record_conversation_continuity(state)
        line = runner._conversation_continuity("default_tenant", "alice", "hd2ai-beta", "c1", ws, scope, "ㅇㅇ")
        assert "cursor=CUR" in line

        manager.upload_file(ws, scope, "spec.pdf", [b"%PDF-1.7 v2"], overwrite=True)  # file edited
        line = runner._conversation_continuity("default_tenant", "alice", "hd2ai-beta", "c1", ws, scope, "ㅇㅇ")
        assert "stale_reference" in line and "cursor=CUR" not in line
        assert runner._conversation_continuity("default_tenant", "bob", "hd2ai-beta", "c1", ws, scope, "ㅇㅇ") is None
    finally:
        set_runtime(None)


def page_read(file_id, end, total):
    payload = {"status": "ok", "result": {"file_id": file_id, "name": "spec.pdf", "revision": 1,
               "content_hash": "sha256:" + "a" * 64, "reader_mode": "direct_parse", "next_cursor": None,
               "has_more": False, "range": {"unit": "pages", "start": end, "end": end}, "total": {"pages": total}}}
    return GatewayMessage(role="tool", name="workspace_read_file", tool_call_id="t", content=json.dumps(payload))


def test_live_uat02_page_by_page_read_continues_at_the_next_page():
    """Found with the real model: page_range=1 finished its range, so there was no cursor and "ㅇㅇ"
    produced invented page-2 content. The next unread page must become the pending position."""
    state = cs.update_after_run({}, workspace_id="ws", messages=[page_read("f1", 1, 5)],
                                final_answer="1페이지 요약입니다. 2페이지부터 계속 읽을까요?")
    assert state["pending"]["page_range"] == "2" and state["pending"]["cursor"] is None
    line = cs.context_message(state, [], "ㅇㅇ")
    assert "file_id=f1, page_range=2" in line
    assert "짐작해 쓰지 마세요" in line


def test_last_page_read_leaves_nothing_pending():
    state = cs.update_after_run({}, workspace_id="ws", messages=[page_read("f1", 5, 5)], final_answer="")
    assert state["pending"] is None and state["documents"][0]["next_pages"] is None


def test_a_changed_file_drops_the_page_position():
    state = cs.update_after_run({}, workspace_id="ws", messages=[page_read("f1", 1, 5)], final_answer="")
    state, notes = cs.revalidate(state, workspace_id="ws", resolve_file=lambda ws, f: (2, "sha256:" + "b" * 64))
    assert state["pending"] is None and state["documents"][0]["next_pages"] is None and notes


@pytest.mark.asyncio
async def test_live_uat02_accepted_continuation_must_call_a_tool_first():
    """Prompt guidance alone did not stop a live model from inventing the next page; the first model
    call of an accepted continuation therefore requires a tool, and only that first call."""
    from unittest.mock import AsyncMock

    from app.runtime.graph import model_node
    from app.runtime.state import AgentState

    client = AsyncMock()
    client.execute.return_value = ("done", [], "stop")
    state = AgentState(run_id="r1", service_id="hd2ai-beta", continuation_required=True,
                       messages=[GatewayMessage(role="user", content="ㅇㅇ")], custom_client=client)
    await model_node(state)
    assert client.execute.await_args.kwargs["tool_choice"] == "required"

    state.tool_call_count = 1
    await model_node(state)
    assert client.execute.await_args.kwargs["tool_choice"] == "auto"

    plain = AgentState(run_id="r2", service_id="hd2ai-beta",
                       messages=[GatewayMessage(role="user", content="안녕")], custom_client=client)
    await model_node(plain)
    assert client.execute.await_args.kwargs["tool_choice"] == "auto"


def test_live_uat07_continuing_a_changed_file_forces_a_fresh_read():
    """Live UAT-07: after the file changed, "계속" lost its pending position and the model invented page 3.
    A continuation over a changed file must say so and re-read it from the start."""
    state = cs.update_after_run({}, workspace_id="ws", messages=[page_read("f1", 2, 5)], final_answer="")
    state, notes = cs.revalidate(state, workspace_id="ws", resolve_file=lambda ws, f: (2, "sha256:" + "b" * 64))
    line = cs.context_message(state, notes, "계속")
    assert cs.REREAD_MARKER in line and "file_id=f1" in line and cs.CONTINUE_MARKER not in line
    assert cs.REREAD_MARKER not in (cs.context_message(state, notes, "표 3을 새로 비교해 줘") or "")


def test_live_r31_uat09_continuation_after_a_complete_read_still_looks_at_the_file():
    """Live UAT-09 (R3.1): the first turn read all 5 pages; after a restart "계속" was answered with
    invented "remaining pages". A continuation over fully-read documents now forces a fresh read and
    says the document was already read to the end."""
    state = cs.update_after_run({}, workspace_id="ws", messages=[page_read("f1", 5, 5)], final_answer="")
    assert state["pending"] is None
    line = cs.context_message(state, [], "계속")
    assert cs.DONE_MARKER in line and "spec.pdf" in line and "workspace_read_file" in line
    assert cs.DONE_MARKER not in (cs.context_message(state, [], "표 2를 설명해 줘") or "")
