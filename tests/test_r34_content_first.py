"""WO-R34 D3: content-first streaming → provisional candidate → validated tool → verification."""

from __future__ import annotations

import hashlib
import json

import pytest

from app.runtime import content_first as cf
from app.runtime import langgraph_r1
from app.runtime.langgraph_r1 import LangGraphR1Runtime
from app.runtime.policy.constraints import ConstraintSpec
from app.runtime.state import AgentState
from tests.test_wo_uat01_reader import env  # noqa: F401,E402  (fixture)
from app.schemas.gateway import GatewayMessage

BODY = "# 주간 회의록\n\n- 참석자: 4명\n\n| 담당 | 기한 |\n|---|---|\n| 김 | 12/10 |"
STREAM = ["회의록을 작성합니다.\n<art", 'ifact path="reports/min', 'utes.md">\n# 주간 ', "회의록\n\n- 참석자: 4명\n\n| 담당 | 기한 |\n",
          "|---|---|\n| 김 | 12/10 |\n</arti", "fact>\n요약: 안건 3개."]


def test_splitter_separates_prose_and_body_across_chunk_boundaries():
    splitter = cf.StreamSplitter()
    prose, body = "", ""
    for chunk in STREAM:
        p, b = splitter.feed(chunk)
        prose += p
        body += b
        assert "<art" not in p and "</arti" not in b
    assert splitter.closed and splitter.path == "reports/minutes.md"
    assert body.rstrip("\n") == BODY == splitter.body()
    assert prose == "회의록을 작성합니다.\n\n요약: 안건 3개."
    assert splitter.prose() == "회의록을 작성합니다.\n\n요약: 안건 3개."


def test_candidate_validation_refuses_unsafe_or_incomplete_blocks():
    def run(text):
        splitter = cf.StreamSplitter()
        splitter.feed(text)
        return cf.validate_candidate(splitter, "cand_x")

    assert run("no block")[1] == "no_artifact_block"
    assert run('<artifact path="a.md">\nhalf')[1] == "artifact_incomplete"
    assert run('<artifact path="a.md">\n  \n</artifact>')[1] == "artifact_empty"
    assert run('<artifact path="../etc/x.md">\nx\n</artifact>')[1] == "artifact_path_invalid"
    assert run('<artifact path=".agcore/memory/x.md">\nx\n</artifact>')[1] == "artifact_path_invalid"
    assert run('<artifact path="run.sh">\nx\n</artifact>')[1] == "artifact_format_unsupported"
    candidate, reason = run('<artifact path="a.md">\n본문\n</artifact>')
    assert reason is None and candidate["sha256"] == hashlib.sha256("본문".encode()).hexdigest()


def test_markdown_to_document_blocks():
    blocks = cf.markdown_blocks("# 제목\n\n문단 하나\n둘\n\n- a\n- b\n\n| h1 | h2 |\n|---|---|\n| 1 | 2 |")
    assert blocks == [
        {"kind": "heading", "text": "제목", "level": 1},
        {"kind": "paragraph", "text": "문단 하나 둘"},
        {"kind": "bullets", "bullets": ["a", "b"]},
        {"kind": "table", "rows": [["h1", "h2"], ["1", "2"]], "header_rows": 1},
    ]
    name, args = cf.tool_call({"format": "docx", "path": "r.docx", "body": "# T"}, "ws1")
    assert name == "workspace_create_document" and args["blocks"][0]["kind"] == "heading"


def test_detection_is_limited_to_new_documents_in_a_workspace():
    tools = ["workspace_create_file", "workspace_create_document"]
    assert cf.detect("주간 회의록 문서를 작성해 줘", workspace_id="ws", tool_names=tools)
    assert not cf.detect("주간 회의록 문서를 작성해 줘", workspace_id=None, tool_names=tools)
    assert not cf.detect("회의록 문서를 수정해 줘", workspace_id="ws", tool_names=tools)
    assert not cf.detect("안녕하세요", workspace_id="ws", tool_names=tools)


def _constraints():
    return ConstraintSpec.from_runtime(
        service_id="agcore-test", owner_id="alice", authenticated=True,
        allowed_tools=["workspace_create_file", "workspace_create_document"], max_steps=4, max_tool_calls=2,
        time_budget_seconds=30.0, context_budget_tokens=4000, check_live_tool_policy=False,
    )


def _fake_model(chunks, calls):
    async def model_node(state, on_delta=None, on_reasoning_delta=None, **kwargs):
        calls.append(kwargs)
        state.step_count += 1
        for chunk in chunks:
            await on_delta(chunk)
        content = "".join(chunks)
        return {"messages": list(state.messages) + [GatewayMessage(role="assistant", content=content)],
                "step_count": state.step_count, "pending_tool_calls": [], "final_answer": content, "usage": {}}
    return model_node


def _fake_tool(result_for, executed):
    async def tool_node(state, *, validated_calls=None, **kwargs):
        from app.schemas.agent import ToolExecutionTrace

        msgs, traces = list(state.messages), list(state.traces)
        for call in validated_calls:
            args = json.loads(call.function.arguments)
            executed.append((call.function.name, args))
            payload, failed = result_for(args)
            msgs.append(GatewayMessage(role="tool", name=call.function.name, tool_call_id=call.id,
                                       content=json.dumps(payload)))
            traces.append(ToolExecutionTrace(step=1, tool_call_id=call.id, tool_name=call.function.name, arguments=args,
                                             status="failed" if failed else "completed", duration_ms=1,
                                             result_size_bytes=10))
        return {"messages": msgs, "tool_call_count": state.tool_call_count + len(validated_calls), "traces": traces}
    return tool_node


async def _run(monkeypatch, chunks, result_for):
    model_calls, executed, events = [], [], []
    monkeypatch.setattr(langgraph_r1, "model_node", _fake_model(chunks, model_calls))
    monkeypatch.setattr(langgraph_r1, "tool_node", _fake_tool(result_for, executed))
    monkeypatch.setattr(langgraph_r1, "_written_files", lambda st, msgs: [])
    st = AgentState(run_id="run-cf", service_id="agcore-test", owner_id="alice", authenticated=True,
                    workspace_id="ws1", messages=[GatewayMessage(role="user", content="회의록 작성")],
                    max_steps=4, max_tool_calls=2, status="running", stream=True,
                    content_first={"mode": "content_first"})

    async def emit(name, data):
        events.append((name, data))

    await LangGraphR1Runtime().execute(st, _constraints(), emit=emit)
    return st, model_calls, executed, events


@pytest.mark.asyncio
async def test_stream_candidate_tool_verification_commit(monkeypatch):
    sha = hashlib.sha256(BODY.encode()).hexdigest()
    st, model_calls, executed, events = await _run(
        monkeypatch, STREAM, lambda args: ({"file": {"file_id": "wf_1"}, "revision": 1, "content_hash": "sha256:" + sha}, False))
    names = [name for name, _ in events]
    # real body text reaches the client as provisional deltas before anything is written
    first_delta = names.index("artifact.delta")
    assert names.index("artifact.draft.started") < first_delta < names.index("tool.started")
    deltas = "".join(data["text"] for name, data in events if name == "artifact.delta")
    assert deltas.rstrip("\n") == BODY and all(data["provisional"] for name, data in events if name == "artifact.delta")
    # the body never leaks into the chat answer stream
    answer = "".join(data["delta"] for name, data in events if name == "answer.delta")
    assert "참석자" not in answer and "<artifact" not in answer
    # exactly one model call (no second generation, no closing call) and one validated write
    assert len(model_calls) == 1
    assert executed == [("workspace_create_file", {"workspace_id": "ws1", "path": "reports/minutes.md", "content": BODY})]
    candidate = next(data for name, data in events if name == "artifact.candidate")
    committed = next(data for name, data in events if name == "artifact.committed")
    assert candidate["sha256"] == committed["sha256"] == sha and committed["verified"] is True
    assert names.index("artifact.candidate") < names.index("tool.started") < names.index("artifact.committed")
    assert st.status == "completed" and "저장했습니다: `reports/minutes.md`" in st.final_answer
    assert st.content_first["result"]["committed"] is True


@pytest.mark.asyncio
async def test_failed_verification_is_never_promoted(monkeypatch):
    st, _, executed, events = await _run(
        monkeypatch, STREAM, lambda args: ({"content_hash": "sha256:" + "0" * 64}, False))
    names = [name for name, _ in events]
    assert "artifact.committed" not in names and "artifact.discarded" in names
    assert "저장하지 못했습니다(content_hash_mismatch)" in st.final_answer


@pytest.mark.asyncio
async def test_existing_file_is_not_overwritten(monkeypatch):
    st, _, executed, events = await _run(
        monkeypatch, STREAM, lambda args: ({"error": "approval_required", "code": "overwrite_requires_approval"}, True))
    assert len(executed) == 1 and "overwrite" not in executed[0][1]
    assert any(name == "artifact.discarded" for name, _ in events)
    assert "artifact.committed" not in [name for name, _ in events]


@pytest.mark.asyncio
async def test_incomplete_block_executes_nothing(monkeypatch):
    st, model_calls, executed, events = await _run(monkeypatch, STREAM[:4], lambda args: ({}, False))
    assert executed == [] and len(model_calls) == 1
    discarded = [data for name, data in events if name == "artifact.discarded"]
    assert discarded and discarded[0]["reason"] == "artifact_incomplete"
    assert "저장하지 않았습니다" in st.final_answer and st.status == "completed"


@pytest.mark.asyncio
async def test_every_content_first_event_is_a_valid_sse_event(monkeypatch):
    """The real SSE envelope rejects unknown names: every emitted event must be in the contract."""
    from typing import get_args

    from app.schemas.events import EventType

    sha = hashlib.sha256(BODY.encode()).hexdigest()
    _, _, _, events = await _run(
        monkeypatch, STREAM, lambda args: ({"file": {"file_id": "wf_1"}, "content_hash": "sha256:" + sha}, False))
    _, _, _, discarded = await _run(monkeypatch, STREAM[:4], lambda args: ({}, False))
    unknown = {name for name, _ in events + discarded} - set(get_args(EventType))
    assert not unknown, unknown


def test_verify_commit_reads_the_executor_envelope_and_prefers_the_store_read_back():
    """Live R34: the executor wraps results as {"result": {...}}; the store's hash is authoritative."""
    candidate = {"format": "md", "sha256": hashlib.sha256(b"x").hexdigest()}
    wrapped = json.dumps({"result": {"file": {"file_id": "wf_1"}, "content_hash": "sha256:" + candidate["sha256"]}})
    assert cf.file_id_of(wrapped) == "wf_1"
    assert cf.verify_commit(candidate, wrapped, is_error=False)[0] is True
    # the tool echoes the right hash but the store holds something else: not promoted
    ok, facts = cf.verify_commit(candidate, wrapped, is_error=False, read_back={"content_hash": "sha256:" + "1" * 64})
    assert ok is False and facts["reason"] == "content_hash_mismatch" and facts["read_back"] is True
    # no hash anywhere: never assumed saved
    assert cf.verify_commit(candidate, json.dumps({"result": {"file": {"file_id": "wf_1"}}}), is_error=False)[1]["reason"] \
        == "content_hash_missing"


# -- pre-commit transaction safety vs post-write hash verification (real workspace tool + store) ----

def _real(env):
    from app.workspace.tools import ToolInvocationContext
    from tests.test_wo_uat01_reader import Scope

    manager, tools, ws, _, _ = env

    def commit(candidate):
        name, args = cf.tool_call(candidate, ws)
        out = tools.invoke(name, args, ToolInvocationContext(scope=Scope(), context_budget=32000))
        return out, json.dumps(out, ensure_ascii=False)
    return manager, ws, Scope(), commit


def _candidate(path, body):
    splitter = cf.StreamSplitter()
    splitter.feed(f'<artifact path="{path}">\n{body}\n</artifact>')
    candidate, reason = cf.validate_candidate(splitter, "cand_t")
    assert reason is None
    return candidate


def test_pre_commit_a_candidate_never_changes_an_existing_revision(env):
    from app.workspace.contracts import WorkspaceWriteRequest

    manager, ws, scope, commit = _real(env)
    live = manager.write_file(ws, scope, WorkspaceWriteRequest(path="reports/minutes.md", content="# 확정본\n승인된 내용"))
    out, content = commit(_candidate("reports/minutes.md", BODY))
    verified, facts = cf.verify_commit(_candidate("reports/minutes.md", BODY), content, is_error=out.get("status") != "ok")
    after = manager.get_file_metadata(ws, live.file.file_id, scope)
    assert verified is False and out["status"] == "approval_required"
    assert after.revision == live.revision and after.content_hash == live.content_hash
    assert cf.rollback_created(manager, ws, scope, facts) == "not_created"  # nothing of the user's is removed
    assert manager.get_file_metadata(ws, live.file.file_id, scope).content_hash == live.content_hash


def test_post_write_a_hash_mismatch_rolls_back_only_the_file_the_candidate_created(env):
    manager, ws, scope, commit = _real(env)
    written = _candidate("reports/new.md", BODY)
    out, content = commit(written)
    assert out["status"] == "ok"
    # the store holds the written bytes; a candidate whose hash differs must not be promoted
    tampered = {**written, "sha256": "f" * 64}
    file_id = cf.file_id_of(content)
    read_back = {"file_id": file_id, "content_hash": manager.get_file_metadata(ws, file_id, scope).content_hash}
    verified, facts = cf.verify_commit(tampered, content, is_error=False, read_back=read_back)
    assert verified is False and facts["reason"] == "content_hash_mismatch" and facts["created"] is True
    assert cf.rollback_created(manager, ws, scope, facts) == "rolled_back"
    assert all(f.file_id != file_id for f in manager.list_files(ws, scope, recursive=True))
    # the genuine candidate verifies against the store
    again, content = commit(_candidate("reports/new2.md", BODY))
    fid = cf.file_id_of(content)
    ok, _ = cf.verify_commit(_candidate("reports/new2.md", BODY), content, is_error=False,
                             read_back={"content_hash": manager.get_file_metadata(ws, fid, scope).content_hash})
    assert ok is True
