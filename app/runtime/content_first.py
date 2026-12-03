"""WO-R34 D3 / ADD-01: content-first document mode.

The production route returns tool-call arguments in one chunk, so a document written inside a tool
call is invisible until the model has finished it. In content-first mode the model writes the body
as ordinary streamed answer text inside one ``<artifact path="…">…</artifact>`` block:

1. **stream** — the runtime splits the real token stream: prose goes out as ``answer.delta``, the
   body as ``artifact.delta`` (``provisional: true``). Nothing is written while it streams; the live
   file and its revision are untouched.
2. **candidate** — when the block closes, the body becomes a candidate identified by
   ``candidate_id`` + ``sha256`` (``artifact.candidate``). An unclosed, empty, oversized or
   badly-pathed block is discarded (``artifact.discarded``) and never reaches a tool.
3. **validated tool** — the candidate is committed through the ordinary, policy-validated write tool
   (``workspace_create_file`` for text, ``workspace_create_document`` for DOCX/XLSX/PPTX), create-only:
   an existing file is never overwritten without the user's approval.
4. **verification** — the stored content hash must equal the candidate's (text) or the tool's own
   read-back must report ``saved``; otherwise the candidate is reported as not committed.

The body is generated exactly once (no second model call writes it again), and when the commit is
done the run ends with the model's own prose plus the verified save line: no closing model call.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid  # noqa: F401 - candidate ids are made by the caller (``new_candidate_id``)
from typing import Any, Dict, List, Optional, Tuple

OPEN = "<artifact"
CLOSE = "</artifact>"
MAX_BODY_BYTES = 512 * 1024
TEXT_EXT = {"md", "markdown", "txt", "html", "htm", "csv", "json"}
DOC_EXT = {"docx", "xlsx", "pptx"}
_PATH_ATTR = re.compile(r'path\s*=\s*"([^"]{1,240})"')
_REQUEST = re.compile(r"(작성|만들|생성|써\s?줘|써\s?주|정리해|초안|draft|write|create|generate)", re.I)
_DOCUMENT = re.compile(r"(문서|보고서|회의록|기획서|제안서|계획서|보도자료|안내문|공문|요약본|매뉴얼|가이드|명세|"
                       r"\.(?:md|txt|html|docx|xlsx|pptx)\b|document|report|minutes|proposal|memo)", re.I)
_EDIT = re.compile(r"(수정|고쳐|바꿔|업데이트|덮어|update|edit|modify|patch)", re.I)

INSTRUCTION = (
    "\n\n[문서 작성 방식 — 콘텐츠 우선]\n"
    "이 요청의 문서 본문은 도구 인자에 넣지 말고 답변에 바로 쓰세요. 형식:\n"
    "(한 문장 안내)\n<artifact path=\"폴더/파일명.확장자\">\n(마크다운 본문)\n</artifact>\n(짧은 요약 한두 문장)\n"
    "- 사용자가 경로를 정했으면 그 경로를, 아니면 알맞은 경로(.md 기본)를 쓰세요.\n"
    "- DOCX·XLSX·PPTX 경로도 마크다운(# 제목, - 목록, | 표 |)으로 쓰면 그 형식으로 저장됩니다.\n"
    "- 이 블록은 런타임이 검증한 뒤 저장합니다. workspace_create_document·workspace_create_file을 직접 호출하지 말고, "
    "저장되었다고 미리 말하지 마세요. 블록은 하나만 쓰세요."
)


def enabled() -> bool:
    import os

    return os.environ.get("AGCORE_CONTENT_FIRST_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def detect(message: str, *, workspace_id: Optional[str], tool_names: List[str]) -> bool:
    """A new-document request in a workspace run where the write tools are available."""

    if not workspace_id or not ({"workspace_create_file", "workspace_create_document"} & set(tool_names)):
        return False
    text = message or ""
    return bool(_REQUEST.search(text) and _DOCUMENT.search(text) and not _EDIT.search(text))


def _holdback(text: str, token: str) -> int:
    """Length of a suffix of ``text`` that could be the start of ``token`` (kept until decided)."""

    for size in range(min(len(token) - 1, len(text)), 0, -1):
        if token.startswith(text[-size:]):
            return size
    return 0


class StreamSplitter:
    """Splits the streamed answer into prose deltas and artifact-body deltas (one block)."""

    def __init__(self) -> None:
        self.full = ""
        self.answer_upto = 0
        self.body_upto = -1
        self.open_at = -1
        self.body_start = -1
        self.close_at = -1
        self.path: Optional[str] = None
        self.seq = 0

    @property
    def opened(self) -> bool:
        return self.body_start >= 0

    @property
    def closed(self) -> bool:
        return self.close_at >= 0

    def feed(self, chunk: str) -> Tuple[str, str]:
        """Returns ``(answer_text, body_text)`` that became final with this chunk."""

        self.full += chunk
        answer, body = "", ""
        if self.open_at < 0:
            at = self.full.find(OPEN, self.answer_upto)
            if at < 0:
                end = len(self.full) - _holdback(self.full, OPEN)
                answer += self.full[self.answer_upto:end]
                self.answer_upto = max(self.answer_upto, end)
                return answer, body
            answer += self.full[self.answer_upto:at]
            self.answer_upto = at
            self.open_at = at
        if self.body_start < 0:
            header_end = self.full.find(">", self.open_at)
            if header_end < 0:
                return answer, body
            match = _PATH_ATTR.search(self.full[self.open_at:header_end])
            self.path = match.group(1).strip() if match else None
            start = header_end + 1
            if self.full[start:start + 1] == "\n":
                start += 1
            elif len(self.full) == start:  # the newline may still be coming
                pass
            self.body_start = self.body_upto = start
        if self.close_at < 0:
            if self.body_upto == self.body_start and self.full[self.body_start:self.body_start + 1] == "\n":
                self.body_start = self.body_upto = self.body_start + 1
            close = self.full.find(CLOSE, self.body_start)
            end = close if close >= 0 else len(self.full) - _holdback(self.full, CLOSE)
            if end > self.body_upto:
                body = self.full[self.body_upto:end]
                self.body_upto = end
            if close < 0:
                return answer, body
            self.close_at = close
            self.answer_upto = close + len(CLOSE)
        tail = self.full[self.answer_upto:]
        self.answer_upto = len(self.full)
        return answer + tail, body

    def body(self) -> str:
        if not self.opened:
            return ""
        end = self.close_at if self.closed else len(self.full)
        return self.full[self.body_start:end].rstrip("\n")

    def prose(self) -> str:
        if not self.opened:
            return self.full
        before = self.full[: self.open_at]
        after = self.full[self.close_at + len(CLOSE):] if self.closed else ""
        return (before.rstrip() + ("\n\n" + after.strip() if after.strip() else "")).strip()


def validate_candidate(splitter: StreamSplitter, candidate_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(candidate, None)`` or ``(None, reason)``: what may go to the write tool."""

    if not splitter.opened:
        return None, "no_artifact_block"
    if not splitter.closed:
        return None, "artifact_incomplete"
    body = splitter.body()
    if not body.strip():
        return None, "artifact_empty"
    raw = body.encode("utf-8")
    if len(raw) > MAX_BODY_BYTES:
        return None, "artifact_too_large"
    path = (splitter.path or "").strip().lstrip("/")
    if not path or ".." in path.split("/") or "\\" in path or path.startswith(".agcore"):
        return None, "artifact_path_invalid"
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    if ext not in TEXT_EXT | DOC_EXT:
        return None, "artifact_format_unsupported"
    return {"candidate_id": candidate_id, "revision": 0, "path": path, "format": ext,
            "body": body, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}, None


def markdown_blocks(md: str) -> List[Dict[str, Any]]:
    """Markdown body → ``workspace_create_document`` blocks (headings, paragraphs, bullets, tables)."""

    blocks: List[Dict[str, Any]] = []
    para: List[str] = []
    bullets: List[str] = []
    table: List[List[str]] = []

    def flush() -> None:
        nonlocal para, bullets, table
        if para:
            blocks.append({"kind": "paragraph", "text": " ".join(para)})
        if bullets:
            blocks.append({"kind": "bullets", "bullets": bullets})
        if table:
            blocks.append({"kind": "table", "rows": table, "header_rows": 1 if len(table) > 1 else 0})
        para, bullets, table = [], [], []

    for line in md.splitlines():
        stripped = line.strip()
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if not stripped:
            flush()
        elif heading:
            flush()
            blocks.append({"kind": "heading", "text": heading.group(2).strip(), "level": len(heading.group(1))})
        elif re.match(r"^[-*+]\s+|^\d+[.)]\s+", stripped):
            if para or table:
                saved = bullets
                bullets = []
                flush()
                bullets = saved
            bullets.append(re.sub(r"^([-*+]|\d+[.)])\s+", "", stripped))
        elif stripped.startswith("|") and stripped.endswith("|"):
            if re.match(r"^\|[\s:|-]+\|$", stripped):
                continue
            if para or bullets:
                saved = table
                table = []
                flush()
                table = saved
            table.append([cell.strip() for cell in stripped.strip("|").split("|")])
        else:
            if bullets or table:
                flush()
            para.append(stripped)
    flush()
    return blocks[:500] or [{"kind": "paragraph", "text": md.strip()[:4000]}]


def tool_call(candidate: Dict[str, Any], workspace_id: str) -> Tuple[str, Dict[str, Any]]:
    """The ordinary write-tool call that commits ``candidate`` (create-only; validated like any call)."""

    if candidate["format"] in DOC_EXT:
        return "workspace_create_document", {"workspace_id": workspace_id, "path": candidate["path"],
                                             "blocks": markdown_blocks(candidate["body"])}
    return "workspace_create_file", {"workspace_id": workspace_id, "path": candidate["path"],
                                     "content": candidate["body"]}


def verify_commit(candidate: Dict[str, Any], tool_content: str, *, is_error: bool,
                  read_back: Optional[Dict[str, Any]] = None) -> Tuple[bool, Dict[str, Any]]:
    """Did the write tool store exactly the candidate? Returns ``(verified, facts)``.

    The tool executor wraps a provider result as ``{"result": {...}}``; both shapes are accepted.
    ``read_back`` is the store's own metadata for the written file (authoritative): when given, its
    ``content_hash`` is what is compared, never the tool's echo of it.
    """

    try:
        payload = json.loads(tool_content or "{}")
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    file_info = result.get("file") if isinstance(result.get("file"), dict) else {}
    facts = {k: result.get(k) for k in ("file_id", "revision", "content_hash", "saved", "created", "verification") if k in result}
    facts.setdefault("file_id", file_info.get("file_id"))
    if is_error or result.get("error") or payload.get("error"):
        facts["reason"] = result.get("code") or payload.get("code") or result.get("error") or "tool_failed"
        return False, facts
    if read_back:
        facts.update({k: read_back[k] for k in ("file_id", "revision", "content_hash") if read_back.get(k) is not None})
        facts["read_back"] = True
    if candidate["format"] in DOC_EXT:
        ok = bool(result.get("saved")) or bool(read_back)
        if not ok:
            facts["reason"] = "not_saved"
        return ok, facts
    stored = str((read_back or {}).get("content_hash") or result.get("content_hash") or file_info.get("content_hash") or "")
    expected = candidate["sha256"]
    ok = bool(stored) and stored.endswith(expected)
    if not ok:
        facts["reason"] = "content_hash_mismatch" if stored else "content_hash_missing"
        facts["stored_hash"] = stored[-64:][:12] or None
        facts["expected_hash"] = expected[:12]
    return ok, facts


def file_id_of(tool_content: str) -> Optional[str]:
    try:
        payload = json.loads(tool_content or "{}")
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    file_info = result.get("file") if isinstance(result.get("file"), dict) else {}
    value = result.get("file_id") or file_info.get("file_id")
    return str(value) if value else None


def rollback_created(manager: Any, workspace_id: str, scope: Any, facts: Dict[str, Any]) -> str:
    """Post-write verification failed: remove the file *this candidate created* (never anything else).

    Pre-commit safety is separate and comes first: the candidate is validated before any write and the
    commit tool is create-only, so an existing file's revision is never touched by a candidate. This
    covers the remaining case — a new file whose stored bytes do not match the candidate's hash — so no
    unverified artifact is left behind. Returns ``rolled_back`` / ``not_created`` / ``rollback_failed:…``.
    """

    file_id = facts.get("file_id")
    if not file_id or facts.get("created") is not True or str(facts.get("revision") or "1") not in ("1", "None"):
        return "not_created"
    try:
        manager.delete_file(workspace_id, str(file_id), scope)
    except Exception as exc:  # noqa: BLE001 - reported, the candidate stays "not committed" either way
        return f"rollback_failed:{getattr(exc, 'code', type(exc).__name__)}"
    return "rolled_back"


def new_candidate_id() -> str:
    return "cand_" + uuid.uuid4().hex[:16]
