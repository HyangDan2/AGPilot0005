"""Server-side multi-turn task continuity (WO-UAT-01 WP-04).

The browser sends the chat history, but *where the agent was in which document* lived nowhere,
so "계속" / "ㅇㅇ" / "다음 페이지" made the model search the workspace again (or guess). This module
keeps, per (tenant, owner, service, conversation):

* the workspace binding the state belongs to;
* active document references (file id, revision, content hash, name), each with its last read
  range and the server-issued ``next_cursor``;
* the continuation the last answer offered (``pending``), and the task state.

It is persisted in SQLite, so a page reload or a server restart resumes from the same place, and
it is keyed by the full caller scope, so it never leaks into another conversation or owner.

Every run re-validates the state against the workspace before using it: a deleted or no longer
accessible file is dropped, a changed revision invalidates its cursor (stale), and a different
workspace binding resets everything. State is a navigation aid only: it carries no approval, and
a continuation never authorises a destructive or external action.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_task_state (
    tenant_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    service_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    state_json TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (tenant_id, owner_id, service_id, conversation_id)
)
"""
MAX_DOCUMENTS = 8
_CONTINUATION_WORDS = re.compile(
    r"^(계속|ㅇㅇ+|ㅇㅋ|응+|네+|예|좋아|그래|진행|ok|okay|yes|go|continue|다음|페이지|장|부분|섹션|"
    r"나머지|항목|항목도|부분도|이어서|더|보여|읽어)$",
    re.IGNORECASE,
)
_SUFFIX = re.compile(r"(해\s*줘|해주세요|해요|할게|해|줘|요|주세요)$")


CONTINUE_MARKER = "사용자 메시지는 직전에 제안한 작업의 계속입니다."
REREAD_MARKER = "이어 읽던 파일이 바뀌었습니다."
DONE_MARKER = "대화에서 읽던 문서는 이미 끝까지 읽었습니다."


# HF03 WP-C (H03): bare agreement words. Alone they answer the latest question, whatever it was; they mean
# "continue reading" only when that latest answer offered to continue.
_AGREEMENT_WORDS = re.compile(r"^(ㅇㅇ+|ㅇㅋ|응+|네+|예|좋아|그래|진행|ok|okay|yes|go)$", re.IGNORECASE)
_OFFER = re.compile(r"(계속|나머지|이어서|더 볼까|진행할까)")


def is_bare_agreement(message: str) -> bool:
    """True when every word of a short follow-up is a plain agreement (ㅇㅇ, 응, 네, 좋아, ok ...)."""
    if not is_continuation(message):
        return False
    words = re.sub(r"[.!?~,]", " ", (message or "").strip()).split()
    return all(_AGREEMENT_WORDS.match(_SUFFIX.sub("", word) or word) for word in words)


def continuation_accepted(state: Dict[str, Any], message: str) -> bool:
    """An explicit continuation (계속, 다음 페이지, ㅇㅇ 계속해줘) always continues; a bare agreement continues
    only when the latest answer offered to continue (QA5: a stale offer from an earlier turn forced a read)."""
    if not is_continuation(message):
        return False
    if not is_bare_agreement(message):
        return True
    state = state or {}
    if "last_answer_offered_continuation" in state:
        return bool(state["last_answer_offered_continuation"])
    # a state saved before HF03 has only the pending offer: keep its behaviour (no reset of stored state)
    return bool((state.get("pending") or {}).get("answer_offered"))


def is_continuation(message: str) -> bool:
    """Short follow-ups such as 계속, ㅇㅇ, 다음 페이지, 나머지 항목도, ㅇㅇ 계속해줘."""
    text = (message or "").strip()
    if not text or len(text) > 40:
        return False
    words = re.sub(r"[.!?~,]", " ", text).split()
    for word in words:
        word = _SUFFIX.sub("", word) or word
        if not _CONTINUATION_WORDS.match(word):
            return False
    return True


def default_path() -> Path:
    explicit = (os.environ.get("AGCORE_CONVERSATION_STATE_DB") or "").strip()
    if explicit:
        return Path(explicit)
    from app.config import settings

    return Path(settings.TRAJECTORY_DB_PATH).with_name("conversation_state.db")


class ConversationStateStore:
    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path or default_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.execute(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def load(self, key: Tuple[str, str, str, str]) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT state_json FROM conversation_task_state WHERE tenant_id=? AND owner_id=? AND service_id=? "
                "AND conversation_id=?", key,
            ).fetchone()
        return json.loads(row[0]) if row else {}

    def save(self, key: Tuple[str, str, str, str], state: Dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO conversation_task_state VALUES(?,?,?,?,?,?) ON CONFLICT(tenant_id, owner_id, service_id, "
                "conversation_id) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at",
                (*key, json.dumps(state, ensure_ascii=False), time.time()),
            )


_STORE: Optional[ConversationStateStore] = None


def store() -> ConversationStateStore:
    global _STORE
    if _STORE is None or _STORE.path != default_path():
        _STORE = ConversationStateStore()
    return _STORE


def scope_key(tenant_id, owner_id, service_id, conversation_id) -> Optional[Tuple[str, str, str, str]]:
    if not (conversation_id and owner_id and service_id):
        return None
    return (tenant_id or "default_tenant", owner_id, service_id, conversation_id)


# ----------------------------------------------------------------------------- validation
def revalidate(state: Dict[str, Any], *, workspace_id: Optional[str], resolve_file) -> Tuple[Dict[str, Any], List[str]]:
    """Drop or mark references that no longer hold. ``resolve_file(ws, file_id)`` returns
    ``(revision, content_hash)`` or raises for missing/forbidden files."""
    notes: List[str] = []
    if not state:
        return {}, notes
    if state.get("workspace_id") != workspace_id:
        if state.get("documents"):
            notes.append("workspace_changed: earlier document references were cleared")
        return {"workspace_id": workspace_id, "documents": [], "pending": None}, notes
    kept = []
    for doc in state.get("documents", []):
        try:
            revision, content_hash = resolve_file(workspace_id, doc["file_id"])
        except Exception as exc:  # missing, deleted or access revoked: never reuse it
            notes.append(f"reference_invalidated: {doc.get('name') or doc['file_id']} ({type(exc).__name__})")
            continue
        if revision != doc.get("revision") or content_hash != doc.get("content_hash"):
            notes.append(f"stale_reference: {doc.get('name') or doc['file_id']} changed; read it again from the start")
            doc = {**doc, "revision": revision, "content_hash": content_hash, "next_cursor": None,
                   "last_range": None, "next_pages": None, "stale": True}
        kept.append(doc)
    pending = state.get("pending")
    if pending and pending.get("file_id") not in {d["file_id"] for d in kept if not d.get("stale")}:
        pending = None
    return {**state, "documents": kept, "pending": pending}, notes


# ----------------------------------------------------------------------------- context
def context_message(state: Dict[str, Any], notes: List[str], user_message: str) -> Optional[str]:
    documents = state.get("documents") or []
    if not documents and not notes:
        return None
    lines = ["[대화 작업 상태] (서버가 관리하는 읽기 위치입니다. 승인이나 권한이 아닙니다.)"]
    for doc in documents:
        position = "처음부터 다시 읽어야 함" if doc.get("stale") else (
            f"마지막 범위 {json.dumps(doc.get('last_range'), ensure_ascii=False)}, "
            + ("이어 읽기 가능 next_cursor=" + doc["next_cursor"] if doc.get("next_cursor")
               else f"다음 미독 페이지 {doc['next_pages']}" if doc.get("next_pages") else "끝까지 읽음")
        )
        lines.append(f"- {doc.get('name')} (file_id={doc['file_id']}, rev {doc.get('revision')}): {position}")
    lines.extend(f"- 주의: {note}" for note in notes)
    pending = state.get("pending")
    accepted = continuation_accepted(state, user_message)
    if is_continuation(user_message) and not accepted:
        lines.append("사용자의 짧은 동의는 직전 답변의 질문에 대한 답입니다. 직전 답변이 문서 이어 읽기를 제안하지 "
                     "않았으므로 읽기 위치를 근거로 작업을 이어가지 말고, 직전 답변에서 제안한 내용을 따르세요.")
    if accepted:
        if pending:
            where = (f"cursor={pending['cursor']}" if pending.get("cursor")
                     else f"page_range={pending.get('page_range')}")
            lines.append(
                CONTINUE_MARKER + " 파일을 다시 찾지 말고 "
                f"workspace_read_file(workspace_id={state.get('workspace_id')}, file_id={pending['file_id']}, "
                f"{where})로 다음 범위를 읽고, 이미 다룬 부분은 반복하지 마세요."
            )
        elif [d for d in documents if d.get("stale")]:
            changed = [d for d in documents if d.get("stale")][-1]
            lines.append(
                f"{REREAD_MARKER} 이전 읽기 위치는 쓸 수 없습니다. workspace_read_file(workspace_id={state.get('workspace_id')}, "
                f"file_id={changed['file_id']})로 바뀐 파일을 처음부터 다시 읽고, 파일이 바뀌었다는 사실을 먼저 알리세요."
            )
        elif documents and not [d for d in documents if d.get("next_cursor") or d.get("next_pages")]:
            # WO-R3.1 live UAT-09: everything was already read; a model once answered "the rest"
            # from memory. The run must look at the file again and say it was fully read.
            names = ", ".join(str(d.get("name") or d["file_id"]) for d in documents[-3:])
            lines.append(
                f"{DONE_MARKER} ({names}) 남은 부분이 없다는 사실을 먼저 알리고, 필요한 내용은 "
                "workspace_read_file로 다시 확인해 답하세요."
            )
        elif len([d for d in documents if d.get("next_cursor")]) > 1:
            lines.append("이어 읽을 수 있는 문서가 여러 개입니다. 어느 문서를 계속할지 사용자에게 먼저 확인하세요.")
        else:
            lines.append("이어갈 작업이 명확하지 않으면 무엇을 계속할지 사용자에게 확인하세요.")
    if accepted:
        lines.append("문서 내용은 이번 실행에서 도구로 읽은 결과만 답하세요. 읽지 않은 페이지의 내용을 짐작해 쓰지 마세요.")
    lines.append("파일 삭제·덮어쓰기·외부 실행은 이 상태와 무관하게 별도 승인이 필요합니다.")
    return "\n".join(lines)


# ----------------------------------------------------------------------------- update
def _capability(name: Optional[str]) -> str:
    from app.gateway.wire import to_wire_name

    try:
        return to_wire_name(str(name or ""))
    except Exception:  # noqa: BLE001 - an unknown name is simply not a read
        return ""


def _tool_results(messages) -> List[Dict[str, Any]]:
    out = []
    for message in messages or ():
        # HF02-B4 (WO-B01-S02 U2.3): compare by canonical capability, so a read recorded under the
        # canonical name ``workspace.read_file`` (wire ``workspace_read_file``) is a read.
        if getattr(message, "role", None) != "tool" or _capability(getattr(message, "name", None)) != "workspace_read_file":
            continue
        try:
            payload = json.loads(message.content or "")
        except (TypeError, ValueError):
            continue
        result = payload.get("result", payload) if isinstance(payload, dict) else None
        if isinstance(result, dict) and result.get("file_id") and not result.get("error"):
            out.append(result)
    return out


def _next_pages(result: Dict[str, Any]) -> Optional[str]:
    """A page-range read that ended before the last page leaves the next page unread."""
    rng, total = result.get("range") or {}, result.get("total") or {}
    try:
        end, pages = int(rng.get("end")), int(total.get("pages"))
    except (TypeError, ValueError):
        return None
    return str(end + 1) if rng.get("unit") == "pages" and end < pages else None


def update_after_run(state: Dict[str, Any], *, workspace_id: Optional[str], messages, final_answer: str) -> Dict[str, Any]:
    state = dict(state or {"workspace_id": workspace_id, "documents": [], "pending": None})
    state["workspace_id"] = workspace_id
    # HF03 WP-C (H03): recorded on every run, so an offer from an earlier turn does not outlive a newer answer.
    state["last_answer_offered_continuation"] = bool(_OFFER.search(final_answer or ""))
    documents = {d["file_id"]: d for d in state.get("documents", [])}
    order = [d["file_id"] for d in state.get("documents", [])]
    last_with_more = None
    for result in _tool_results(messages):
        doc = {
            "file_id": result["file_id"], "name": result.get("name"), "revision": result.get("revision"),
            "content_hash": result.get("content_hash"), "last_range": result.get("range"),
            "reader_mode": result.get("reader_mode"), "next_cursor": result.get("next_cursor"), "stale": False,
            "next_pages": None if result.get("next_cursor") else _next_pages(result),
        }
        documents[doc["file_id"]] = doc
        if doc["file_id"] in order:
            order.remove(doc["file_id"])
        order.append(doc["file_id"])
        more = doc["next_cursor"] or doc["next_pages"]
        last_with_more = doc if more else (None if last_with_more and last_with_more["file_id"] == doc["file_id"] else last_with_more)
    state["documents"] = [documents[f] for f in order][-MAX_DOCUMENTS:]
    if last_with_more:
        state["pending"] = {"kind": "continue_reading", "file_id": last_with_more["file_id"],
                            "cursor": last_with_more["next_cursor"], "page_range": last_with_more.get("next_pages"),
                            "offered_at": time.time(),
                            "answer_offered": bool(_OFFER.search(final_answer or ""))}
        state["task_state"] = "in_progress"
    elif _tool_results(messages):
        state["pending"] = None
        state["task_state"] = "completed"
    return state
