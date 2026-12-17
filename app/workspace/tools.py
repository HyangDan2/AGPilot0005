"""AGCore extension adapter: workspace files exposed as agent tools (contract r2-w/v1+a02).

The R1.3 tool dispatcher/registry is not modified. This module provides
  * `TOOL_MANIFEST` — the 11 agent tool http contracts of Amendment 02, and
  * `WorkspaceToolAdapter` — a handler per tool that accepts a `ScopeView` (AGCore
    `ExecutionScope`), an optional capability profile and a context budget.

Amendment 02 keeps the Amendment 01 engine untouched: every handler only uses
`WorkspaceManager` / `WorkspaceRetriever` / `ContextAssembler` as they are.

The two v1 tools (`workspace_search`, `workspace_get_context`) stay callable as
deprecated aliases so existing callers keep working; they are not advertised in the
manifest any more (agents use `workspace_retrieve`).
"""
from __future__ import annotations

import asyncio
import difflib
import fnmatch
import hashlib
import json
import re
from pathlib import PurePosixPath
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.workspace.context import ContextAssembler, detect_injection, sanitize_document_text
from app.workspace.contracts import (
    ContentOrigin,
    FileIdentity,
    FileKind,
    IndexState,
    InvalidRelativePath,
    SearchMode,
    ScopeView,
    WorkspaceErrorCode,
    WorkspaceWriteRequest,
    validate_relative_path,
)
from app.workspace.ingest import STRUCTURED_EXTENSIONS
from app.workspace.manager import WorkspaceFailure, WorkspaceManager
from app.workspace.reader import DocumentReader, ReaderError
from app.workspace.retrieval import WorkspaceRetriever
from app.workspace.textutil import estimate_tokens

TOOL_MANIFEST_VERSION = "r2-w/v1+a02+uat01+r31"  # WO-R3.1: office artifact lifecycle

_BINARY_DOCUMENT_SUFFIXES = frozenset({
    ".docx", ".xlsx", ".pptx", ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".zip",
})

READ_TOOLS = (
    "workspace_list_files",
    "workspace_find_files",
    "workspace_get_file_info",
    "workspace_read_file",
    "workspace_view_page",
    "workspace_search_text",
    "workspace_retrieve",
)
WRITE_TOOLS = (
    "workspace_create_file",
    "workspace_create_document",
    "workspace_update_document",
    "workspace_patch_file",
    "workspace_move_file",
    "workspace_delete_file",
    "workspace_create_directory",
)
#: Tools that are not listed in the manifest but remain callable for v1 callers.
LEGACY_TOOL_ALIASES: Dict[str, str] = {
    "workspace_search": "workspace_retrieve",
    "workspace_get_context": "workspace_retrieve",
}

_SIDE_EFFECTS = {
    "workspace_create_file": "workspace_write",
    "workspace_patch_file": "workspace_write",
    "workspace_move_file": "workspace_write",
    "workspace_delete_file": "irreversible_workspace_delete",
    "workspace_create_directory": "workspace_write",
}


def _schema(properties: Dict[str, Any], required: Sequence[str]) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_WS = {"type": "string", "description": "워크스페이스 ID"}
_FILE = {"type": "string", "description": "파일 ID (path와 둘 중 하나)"}
_PATH = {"type": "string", "description": "워크스페이스 루트 기준 상대 경로 (예: reports/summary.md)"}

TOOL_MANIFEST: Dict[str, Any] = {
    "namespace": "workspace",
    "version": TOOL_MANIFEST_VERSION,
    "description": "워크스페이스 파일 탐색·읽기·검색·RAG 검색과 파일 생성/수정/이동/삭제.",
    "tools": [
        {
            "name": "workspace_list_files",
            "purpose": "inspect",  # which pipeline stage may use it
            "description": "워크스페이스의 파일/폴더 목록을 반환합니다. 파일 본문은 포함하지 않습니다. (읽기 전용)",
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "parent_id": {"type": ["string", "null"], "default": None},
                    "path": {"type": ["string", "null"], "description": "기준 폴더 경로 (선택)"},
                    "recursive": {"type": "boolean", "default": False},
                    "kind": {"type": "string", "enum": ["file", "folder"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 500},
                },
                ["workspace_id"],
            ),
            "output_schema": {"type": "object", "properties": {
                "workspace_id": {"type": "string"},
                "entries": {"type": "array", "items": {"type": "object"}},
                "total": {"type": "integer"},
                "truncated": {"type": "boolean"},
            }},
            "side_effects": "none",
        },
        {
            "name": "workspace_find_files",
            "purpose": "inspect",
            "description": "파일 이름/경로로 파일을 찾습니다(부분 일치·glob). 내용은 읽지 않습니다. (읽기 전용)",
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "query": {"type": "string", "description": "이름/경로 부분 문자열 (한국어 허용)"},
                    "glob": {"type": "string", "description": "예: reports/*.md, **/*.txt"},
                    "kind": {"type": "string", "enum": ["file", "folder"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
                },
                ["workspace_id"],
            ),
            "output_schema": {"type": "object", "properties": {
                "matches": {"type": "array", "items": {"type": "object"}},
                "total": {"type": "integer"},
            }},
            "side_effects": "none",
        },
        {
            "name": "workspace_get_file_info",
            "purpose": "inspect",
            "description": "파일 메타데이터(경로, 리비전, 해시, 인덱스 상태, 청크 수)를 반환합니다. 본문은 읽지 않습니다.",
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "file_id": _FILE,
                    "path": _PATH,
                    "include_revisions": {"type": "boolean", "default": True},
                },
                ["workspace_id"],
            ),
            "output_schema": {"type": "object", "properties": {
                "file": {"type": "object"},
                "revisions": {"type": "array", "items": {"type": "object"}},
                "chunks": {"type": "integer"},
            }},
            "side_effects": "none",
        },
        {
            "name": "workspace_read_file",
            "purpose": "inspect",
            "description": (
                "파일 원본을 토큰 예산 안에서 읽습니다. PDF·DOCX·PPTX·XLSX는 색인이 없어도 원본을 직접 파싱합니다. "
                "긴 텍스트를 전체 요약하거나 모든 항목을 추출한다면 mode=summarize와 summary_objective를 사용하세요. "
                "mode=outline은 원문 없이 제목과 문자 범위를 반환합니다. 특정 정보는 검색 후 해당 범위를 읽으세요. "
                "coverage_scope에 작업 범위를 선언하세요. page_range로 PDF 페이지를, start_chunk로 색인 청크를 지정합니다. has_more가 true이면 "
                "next_cursor를 그대로 넘겨 이어 읽습니다(검색 결과는 문서 전체를 읽었다는 뜻이 아닙니다). "
                "페이지 본문·수치·요약은 이 도구로 먼저 읽습니다. (읽기 전용)"
            ),
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "file_id": _FILE,
                    "path": _PATH,
                    "revision": {"type": "integer", "minimum": 1},
                    "mode": {"type": "string", "enum": ["auto", "raw_text", "indexed_chunks", "direct_parse", "outline", "summarize"], "default": "auto"},
                    "page_range": {"type": "string", "description": "PDF 물리 페이지(1부터). 예: 3, 3-5, 1,4-6"},
                    "start_chunk": {"type": "integer", "minimum": 0},
                    "max_chunks": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8},
                    "cursor": {"type": "string", "description": "이전 응답의 next_cursor"},
                    "include_indexed_text": {"type": "boolean", "description": "(호환) mode=indexed_chunks와 같습니다."},
                    "max_tokens": {"type": "integer", "minimum": 64, "maximum": 32000,
                                   "description": "페이지 크기(토큰). 기본 6000, 남은 컨텍스트에 맞춰 줄어듭니다."},
                    "offset_chars": {"type": "integer", "minimum": 0, "default": 0, "description": "원문 문자 시작 오프셋"},
                    "end_offset_chars": {"type": "integer", "minimum": 1, "description": "summarize 범위의 끝 오프셋. 생략하면 문서 끝."},
                    "summary_objective": {"type": "string", "minLength": 1, "maxLength": 4000,
                                          "description": "summarize에 필요한 목표와 보존해야 할 정보. 원문은 상위 모델에 전달하지 않습니다."},
                    "coverage_scope": {"type": "string", "enum": ["all", "range"],
                                       "description": "작업에 필요한 범위. 문서 전체면 all, 특정 정보만 필요하면 range."},
                },
                ["workspace_id"],
            ),
            "output_schema": {"type": "object", "properties": {
                "file_id": {"type": "string"},
                "path": {"type": "string"},
                "revision": {"type": "integer"},
                "content_hash": {"type": "string"},
                "text": {"type": "string"},
                "truncated": {"type": "boolean"},
                "reader_mode": {"type": "string"},
                "has_more": {"type": "boolean"},
                "next_cursor": {"type": ["string", "null"]},
                "range": {"type": "object"},
                "total": {"type": "object"},
                "pages": {"type": "array", "items": {"type": "object"}},
            }},
            "side_effects": "none",
        },
        {
            "name": "workspace_view_page",
            "purpose": "inspect",
            "description": (
                "PDF의 한 페이지(또는 이미지 파일)를 렌더링해 Vision으로 확인합니다. 그림·도형·스캔 페이지처럼 "
                "workspace_read_file로 텍스트를 얻을 수 없는 내용에만 씁니다. 본문 읽기·요약에는 쓰지 마세요. "
                "region=[x0,y0,x1,y1](0~1 비율)로 일부만 볼 수 있습니다. Vision을 쓸 수 없으면 vision_unavailable을 "
                "반환하며, 그때는 그림 내용을 추측해 설명하지 마세요. (읽기 전용)"
            ),
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "file_id": _FILE,
                    "path": _PATH,
                    "page": {"type": "integer", "minimum": 1, "description": "PDF 물리 페이지 번호(1부터)"},
                    "region": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
                    "question": {"type": "string", "maxLength": 2000},
                },
                ["workspace_id"],
            ),
            "output_schema": {"type": "object", "properties": {
                "analysed": {"type": "boolean"}, "text": {"type": "string"}, "source": {"type": "object"},
            }},
            "side_effects": "none",
        },
        {
            "name": "workspace_search_text",
            "purpose": "search",
            "description": "정확한 문자열을 파일 본문에서 찾습니다(줄 번호 포함). PDF·Office·시트는 색인된 텍스트에서 찾고 쪽·시트 위치를 붙입니다. 검색하지 못한 파일은 skipped_files로 알려 줍니다(결과 없음과 구분). (읽기 전용)",
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "query": {"type": "string", "minLength": 1, "maxLength": 400},
                    "file_ids": {"type": "array", "items": {"type": "string"}},
                    "case_sensitive": {"type": "boolean", "default": False},
                    "max_files": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
                    "max_matches_per_file": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
                },
                ["workspace_id", "query"],
            ),
            "output_schema": {"type": "object", "properties": {
                "matches": {"type": "array", "items": {"type": "object"}},
                "files_scanned": {"type": "integer"},
                "truncated_scan": {"type": "boolean"},
            }},
            "side_effects": "none",
        },
        {
            "name": "workspace_retrieve",
            "purpose": "search",
            "description": "의미 기반 검색(vector/hybrid/keyword). 인용(citation)이 포함된 컨텍스트 블록을 함께 반환합니다.",
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "query": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "mode": {"type": "string", "enum": ["keyword", "vector", "hybrid"], "default": "hybrid"},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8},
                    "file_ids": {"type": "array", "items": {"type": "string"}},
                    "file_id": {"type": "string", "description": "(호환) file_ids의 단일 값"},
                    "token_budget": {"type": "integer", "minimum": 64, "maximum": 131072},
                    "include_context": {"type": "boolean", "default": True},
                    "neighbor_chunks": {"type": "integer", "minimum": 0, "maximum": 3, "default": 0,
                                        "description": "상위 결과마다 앞뒤 청크를 함께 돌려줍니다."},
                },
                ["workspace_id", "query"],
            ),
            "output_schema": {"type": "object", "properties": {
                "mode_effective": {"type": "string"},
                "degraded": {"type": "boolean"},
                "results": {"type": "array", "items": {"type": "object"}},
                "citations": {"type": "array", "items": {"type": "object"}},
                "context_text": {"type": "string"},
            }},
            "side_effects": "none",
        },
        {
            "name": "workspace_create_file",
            "purpose": "write",
            "description": "새 파일을 만듭니다. 기존 파일 덮어쓰기는 사용자 승인(overwrite+confirm_overwrite)이 필요합니다.",
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "path": _PATH,
                    "content": {"type": "string"},
                    "mime_type": {"type": ["string", "null"]},
                    "create_parents": {"type": "boolean", "default": True},
                    "overwrite": {"type": "boolean", "default": False},
                    "confirm_overwrite": {"type": "boolean", "default": False},
                },
                ["workspace_id", "path", "content"],
            ),
            "output_schema": {"type": "object", "properties": {
                "file": {"type": "object"},
                "revision": {"type": "integer"},
                "content_hash": {"type": "string"},
                "created": {"type": "boolean"},
            }},
            "side_effects": "workspace_write",
        },
        {
            "name": "workspace_create_document",
            "purpose": "write",
            "description": (
                "새 DOCX·XLSX·PPTX 문서를 만들어 워크스페이스에 저장합니다(path 확장자로 형식 결정). 기존 파일을 바꾸거나 "
                "수정본을 만들 때는 쓰지 말고 workspace_update_document를 쓰세요(시트·수식·서식 보존). 저장 후 다시 읽어 "
                "해시가 같을 때만 saved=true를 반환합니다. saved가 true가 아니면 저장되지 않은 것입니다. "
                "같은 경로의 기존 파일은 사용자 승인(overwrite+confirm_overwrite)이 필요합니다."
            ),
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "path": _PATH,
                    "blocks": {
                        "type": "array", "minItems": 1, "maxItems": 500,
                        "items": {"type": "object", "properties": {
                            "kind": {"type": "string", "enum": ["heading", "paragraph", "bullets", "table", "page_break"]},
                            "text": {"type": "string"},
                            "level": {"type": "integer", "minimum": 1, "maximum": 9},
                            "bullets": {"type": "array", "items": {"type": "string"}},
                            "rows": {"type": "array", "items": {"type": "array"}},
                            "header_rows": {"type": "integer", "minimum": 0, "maximum": 5},
                        }, "required": ["kind"]},
                        "description": (
                            "XLSX: 모든 블록이 한 시트에 위에서부터 들어갑니다(heading은 굵은 제목 행, table은 셀). "
                            "PPTX: level 1 heading마다 새 슬라이드. DOCX: 문서 순서 그대로."
                        ),
                    },
                    "sheet_name": {"type": "string", "maxLength": 31, "description": "XLSX 시트 이름(기본 Sheet1)"},
                    "overwrite": {"type": "boolean", "default": False},
                    "confirm_overwrite": {"type": "boolean", "default": False},
                },
                ["workspace_id", "path", "blocks"],
            ),
            "output_schema": {"type": "object", "properties": {
                "saved": {"type": "boolean"}, "file_id": {"type": "string"}, "revision": {"type": "integer"},
                "content_hash": {"type": "string"}, "download_url": {"type": "string"}, "index_status": {"type": "string"},
            }},
            "side_effects": "workspace_write",
        },
        {
            "name": "workspace_update_document",
            "purpose": "write",
            "description": (
                "기존 DOCX·XLSX·PPTX를 연산 단위로 수정합니다(replace_text, insert_paragraph, set_cell, set_range, "
                "add_sheet, add_chart, add_slide, delete_slide, move_slide, add_table). 변경하지 않은 요소는 보존되고, "
                "적용하지 못한 연산은 skipped로 알려 줍니다. '수정해서 다른 이름으로 저장'은 이 도구에 output_path를 주세요"
                "(원본은 그대로 남습니다). "
                "같은 경로에 덮어쓰려면 사용자 승인(overwrite+confirm_overwrite)이 필요합니다."
            ),
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "file_id": _FILE,
                    "path": _PATH,
                    "expected_revision": {"type": "integer", "minimum": 1},
                    "operations": {
                        "type": "array", "minItems": 1, "maxItems": 200,
                        "items": {"type": "object", "properties": {
                            "op": {"type": "string", "enum": [
                                "replace_text", "insert_paragraph", "delete_paragraph", "set_cell", "set_range",
                                "add_table", "add_chart", "add_sheet", "add_slide", "delete_slide", "move_slide",
                            ]},
                            "find": {"type": "string"}, "replace": {"type": "string"},
                            "sheet": {"type": "string"}, "cell": {"type": "string", "description": "예: C5"},
                            "range": {"type": "string", "description": "예: A1:C3"},
                            "value": {}, "formula": {"type": "string", "description": "예: =B5/C5"},
                            "rows": {"type": "array", "items": {"type": "array"}},
                            "text": {"type": "string"}, "slide": {"type": "integer", "minimum": 1},
                            "paragraph": {"type": "integer", "minimum": 0},
                            "from_index": {"type": "integer"}, "to_index": {"type": "integer"},
                            "chart_type": {"type": "string"}, "title": {"type": "string"},
                        }, "required": ["op"]},
                        "description": "예: [{\"op\": \"set_cell\", \"sheet\": \"Sheet1\", \"cell\": \"C5\", \"value\": 200}]",
                    },
                    "output_path": _PATH,
                    "overwrite": {"type": "boolean", "default": False},
                    "confirm_overwrite": {"type": "boolean", "default": False},
                },
                ["workspace_id", "operations"],
            ),
            "output_schema": {"type": "object", "properties": {
                "saved": {"type": "boolean"}, "applied": {"type": "array"}, "skipped": {"type": "array"},
                "revision": {"type": "integer"}, "previous_revision": {"type": ["integer", "null"]},
            }},
            "side_effects": "workspace_write",
        },
        {
            "name": "workspace_patch_file",
            "purpose": "write",
            "description": "기존 파일의 일부만 수정합니다(문자열 치환 또는 섹션 교체). 이전/새 리비전과 diff를 반환합니다.",
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "file_id": _FILE,
                    "path": _PATH,
                    "expected_revision": {"type": "integer", "minimum": 1},
                    "edits": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "find": {"type": "string"},
                                "replace": {"type": "string"},
                                "all": {"type": "boolean", "default": False},
                            },
                            "required": ["find", "replace"],
                            "additionalProperties": False,
                        },
                    },
                    "section": {"type": "string", "description": "교체할 마크다운 섹션 제목(부분 일치)"},
                    "content": {"type": "string", "description": "섹션의 새 본문"},
                    "append_if_missing": {"type": "boolean", "default": False},
                },
                ["workspace_id"],
            ),
            "output_schema": {"type": "object", "properties": {
                "file": {"type": "object"},
                "previous_revision": {"type": "integer"},
                "revision": {"type": "integer"},
                "diff": {"type": "string"},
                "replacements": {"type": "integer"},
            }},
            "side_effects": "workspace_write",
        },
        {
            "name": "workspace_move_file",
            "purpose": "write",
            "description": "파일/폴더의 이름을 바꾸거나 다른 폴더로 옮깁니다. 대상에 파일이 있으면 승인이 필요합니다.",
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "file_id": _FILE,
                    "path": _PATH,
                    "new_path": {"type": "string"},
                    "expected_revision": {"type": "integer", "minimum": 1},
                    "confirm_overwrite": {"type": "boolean", "default": False},
                },
                ["workspace_id", "new_path"],
            ),
            "output_schema": {"type": "object", "properties": {
                "file": {"type": "object"},
                "from_path": {"type": "string"},
                "to_path": {"type": "string"},
            }},
            "side_effects": "workspace_write",
        },
        {
            "name": "workspace_delete_file",
            "purpose": "write",
            "description": "파일을 삭제합니다. 비가역 작업이므로 confirm=true(사용자 승인) 없이는 실행하지 않습니다.",
            "input_schema": _schema(
                {
                    "workspace_id": _WS,
                    "file_id": _FILE,
                    "path": _PATH,
                    "confirm": {"type": "boolean", "default": False},
                },
                ["workspace_id"],
            ),
            "output_schema": {"type": "object", "properties": {
                "file_id": {"type": "string"},
                "deleted": {"type": "boolean"},
                "removed_files": {"type": "integer"},
            }},
            "side_effects": "irreversible_workspace_delete",
        },
        {
            "name": "workspace_create_directory",
            "purpose": "write",
            "description": "폴더를 만듭니다(중간 경로 포함).",
            "input_schema": _schema(
                {"workspace_id": _WS, "path": _PATH},
                ["workspace_id", "path"],
            ),
            "output_schema": {"type": "object", "properties": {"folder": {"type": "object"}}},
            "side_effects": "workspace_write",
        },
    ],
}


@dataclass
class ToolInvocationContext:
    """Values the runtime passes to the adapter without exposing runtime internals."""

    scope: ScopeView
    capability: Optional[Dict[str, Any]] = None
    context_budget: Optional[int] = None
    conversation_id: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)


def _excerpt_source_range(row, excerpt):
    """Locate an excerpt in the indexed source only when the text and offsets agree."""
    body = row.get("content") or ""
    offset = row.get("offset_start")
    end = row.get("offset_end")
    if type(offset) is not int or type(end) is not int or end - offset != len(body):
        return None
    literal = excerpt.strip("…")
    first = body.find(literal) if literal else -1
    if first < 0 or body.find(literal, first + 1) >= 0:
        return None
    return [offset + first, offset + first + len(literal)]


def _length_of(text: str) -> Dict[str, Any]:
    """CLOSE-02 A2-c: NFC character counts (with/without whitespace) and bytes, each with its unit."""
    from app.tools.builtin.text_measure import measure_text

    m = measure_text(text or "")
    return {"chars_nfc": m["chars_with_spaces"], "chars_nfc_without_spaces": m["chars_without_spaces"],
            "utf8_bytes": m["utf8_bytes"], "unit": m["unit"]}


def _named_file_scope() -> List[str]:
    """CLOSE-02 U05: the run's named-file scope (``AgentState.named_file_scope``), if any."""
    try:
        from app.runtime.task_state import active_task_run

        state = active_task_run.get()
    except Exception:  # noqa: BLE001 - outside a run there is no scope
        return []
    return [str(item) for item in (getattr(state, "named_file_scope", None) or [])]


#: CLOSE-02 R1c: a fixed default page inside a run, capped by the run's remaining input budget.
#: Large default pages were measured to cost more (every later step resends them) without better coverage.
READ_PAGE_RUN_DEFAULT_TOKENS = 6_000   # default page inside an agent run (tokens, measured in UTF-8 bytes / 3)
READ_PAGE_MAX_TOKENS = 32_000          # the tool schema's own maximum for max_tokens
READ_PAGE_LEGACY_DEFAULT_TOKENS = 2_000  # outside a run / without a provider contract (unchanged API behaviour)
READ_PAGE_MIN_TOKENS = 64


def _run_read_budget() -> Optional[int]:
    """Remaining input tokens the current model step left for tool results (``AgentState.tool_read_budget_tokens``)."""
    try:
        from app.runtime.task_state import active_task_run

        state = active_task_run.get()
    except Exception:  # noqa: BLE001 - outside a run there is no budget
        return None
    value = getattr(state, "tool_read_budget_tokens", None)
    return int(value) if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _spend_run_read_budget(tokens: int) -> None:
    """Reads in one model step share the step's remaining budget: each page is deducted before the next is sized."""
    try:
        from app.runtime.task_state import active_task_run

        state = active_task_run.get()
    except Exception:  # noqa: BLE001
        return
    if state is not None and _run_read_budget() is not None:
        try:
            state.tool_read_budget_tokens = max(0, int(state.tool_read_budget_tokens) - max(0, int(tokens)))
        except Exception:  # noqa: BLE001 - a read never fails on bookkeeping
            pass


def _read_page_tokens(requested: Any, context_budget: Optional[int]) -> int:
    """Page size for workspace.read_file: a fixed default (6k tokens in a run), never more than half of the run's
    remaining input budget (and the schema maximum). An explicit max_tokens is honoured up to the same cap."""
    cap: Optional[int] = None
    run_budget = _run_read_budget()
    if run_budget is not None:
        cap = max(READ_PAGE_MIN_TOKENS, min(READ_PAGE_MAX_TOKENS, run_budget // 2))
    if context_budget:
        cap = min(cap, int(context_budget)) if cap is not None else int(context_budget)
    if requested:
        size = int(requested)
    elif run_budget is not None:
        size = READ_PAGE_RUN_DEFAULT_TOKENS
    else:
        size = READ_PAGE_LEGACY_DEFAULT_TOKENS
    if cap is not None:
        size = min(size, cap)
    return max(1, size)  # an explicit smaller request is honoured as before; the floor applies to the cap only


def relative_path_of(identity: FileIdentity) -> str:
    """Workspace-relative path of a file (root-relative, no leading slash)."""

    if identity.relative_path:
        return identity.relative_path
    return (identity.path or "/").lstrip("/")


def _active_session_attachment(file_id: str) -> bool:
    """U2.6-HF01 FIX-01: whether ``file_id`` is a session attachment readable in the *active* run scope.

    Decided at call time from the attachment registry, keyed by the caller's tenant, owner, service and
    the run's conversation (never from a cached inventory): only an ``active`` + ``stored`` row counts.
    A deleted, detached, unknown or foreign id is not one, so it keeps the fail-closed ``file_not_found``
    and its existence is not disclosed.
    """

    from app.core.session_attachments import is_session_attachment

    if not is_session_attachment(file_id):
        return False
    try:
        from app.core.attachment_registry import registry
        from app.core.auth import current_execution_scope, current_run_conversation_id

        caller, conversation = current_execution_scope.get(), current_run_conversation_id.get()
        if caller is None or not conversation:
            return False
        row = registry().get(caller, conversation, file_id)
    except Exception:  # noqa: BLE001 - no scope or registry: not known to be readable, stay fail-closed
        return False
    return bool(row) and row.get("lifecycle") == "active" and row.get("upload_state") == "stored"


def _reference_type_mismatch(file_id: str) -> WorkspaceFailure:
    """A valid attachment id given to a Workspace tool: a correctable argument, not a missing file."""

    return WorkspaceFailure(
        WorkspaceErrorCode.INVALID_REQUEST,
        "this id is a session attachment, not a workspace file; workspace tools read workspace files only",
        reason="reference_type_mismatch", file_id=file_id,
        reference_type="session_attachment", expected_reference_type="workspace_file",
    )


def resolve_file(
    manager: WorkspaceManager,
    workspace_id: str,
    scope: ScopeView,
    *,
    file_id: Optional[str] = None,
    path: Optional[str] = None,
) -> FileIdentity:
    """Resolve one file by id or by workspace-relative path (single path gate)."""

    if file_id:
        try:
            return manager.get_file_metadata(workspace_id, file_id, scope)
        except WorkspaceFailure as failure:
            if failure.error.code == WorkspaceErrorCode.FILE_NOT_FOUND and _active_session_attachment(file_id):
                raise _reference_type_mismatch(file_id) from None
            raise
    if not path:
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "file_id or path is required")
    try:
        rel = validate_relative_path(path)
    except InvalidRelativePath as exc:
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, str(exc)) from exc
    # FIX-11: an exact folder path is one indexed lookup (no full listing of a large workspace);
    # the same access checks apply through get_file_metadata.
    manager.get_workspace(workspace_id, scope)
    exact = manager.store.get_file_by_rel_path(workspace_id, rel)
    if exact is not None and exact.get("kind") == "file":
        return manager.get_file_metadata(workspace_id, exact["file_id"], scope)
    rows = manager.list_files(workspace_id, scope, recursive=True)
    lowered = rel.lower()
    for identity in rows:
        if relative_path_of(identity) == rel:
            return identity
    for identity in rows:
        if relative_path_of(identity).lower() == lowered:
            return identity
    # FIX-11 §7.4: a file the background scan has not reached yet is registered on demand through
    # the same root / path / exclusion gate, so a direct read never waits for the whole scan.
    registered = manager.register_external_path(workspace_id, scope, rel)
    if registered:
        return manager.get_file_metadata(workspace_id, registered, scope)
    raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, path=rel)


def _read_text(
    manager: WorkspaceManager, workspace_id: str, identity: FileIdentity, scope: ScopeView, revision: Optional[int] = None
) -> Tuple[Optional[str], int, str]:
    content = manager.read_file(workspace_id, identity.file_id, scope, revision=revision)
    return content.text, content.revision, content.content_hash


def _heading_level(line: str) -> Tuple[int, str]:
    stripped = line.strip()
    if not stripped.startswith("#"):
        return 0, ""
    level = len(stripped) - len(stripped.lstrip("#"))
    if level > 6 or (len(stripped) > level and stripped[level] != " "):
        return 0, ""
    return level, stripped[level:].strip()


def replace_section(text: str, section: str, content: str, *, append_if_missing: bool = False) -> Tuple[str, bool]:
    """Replace the body of the markdown section whose heading contains `section`."""

    lines = text.splitlines()
    target = section.strip().lower()
    start = -1
    level = 0
    for index, line in enumerate(lines):
        heading_level, title = _heading_level(line)
        if heading_level and title and target in title.lower():
            start = index
            level = heading_level
            break
    if start < 0:
        if not append_if_missing:
            raise WorkspaceFailure(WorkspaceErrorCode.SECTION_NOT_FOUND, section=section)
        suffix = "" if not text or text.endswith("\n") else "\n"
        block = f"{suffix}\n## {section.strip()}\n\n{content.strip()}\n"
        return text + block, False
    end = len(lines)
    for index in range(start + 1, len(lines)):
        heading_level, _title = _heading_level(lines[index])
        if heading_level and heading_level <= level:
            end = index
            break
    new_body = content.strip("\n")
    tail = lines[end:]
    prefix = lines[: start + 1]
    block = [""] + new_body.splitlines() + ([""] if tail else [])
    merged = prefix + block + tail
    return "\n".join(merged).rstrip() + "\n", True


def _unified_diff(path: str, before: str, after: str, *, context: int = 3) -> str:
    diff = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            lineterm="",
            n=context,
        )
    )
    return "\n".join(diff[:400])


_RETRYABLE_READ_CODES = {WorkspaceErrorCode.INDEX_NOT_READY, WorkspaceErrorCode.VISION_UNAVAILABLE}
_RETRYABLE_READ_REASONS = {"parser_unavailable", "parser_timeout", "upstream_busy", "vision_service_unavailable"}


def _read_failure(failure: "WorkspaceFailure", file_id: str, revision) -> "WorkspaceFailure":
    """WO-B01-S02 U2.4 (§8.1): a failed read carries the common evidence fields and no locator."""
    error = failure.error
    context = {key: value for key, value in error.context.items() if key != "locator"}
    context.update({"document_id": file_id, "revision": int(revision) if revision else None,
                    "reader_status": "failed", "error_code": error.code.value})
    out = WorkspaceFailure(error.code, error.message, **context)
    out.error.retryable = bool(error.retryable or error.code in _RETRYABLE_READ_CODES
                               or context.get("reason") in _RETRYABLE_READ_REASONS)
    return out


def ensure_agent_writable_path(path: str) -> str:
    """Keep versioned project policy and authoring state behind its management boundary."""
    try:
        normalized = validate_relative_path(path)
    except InvalidRelativePath as exc:
        raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, str(exc)) from exc
    component = normalized.split("/", 1)[0].split(":", 1)[0].rstrip(" .").casefold()
    if component == ".agcore":
        raise WorkspaceFailure(
            WorkspaceErrorCode.FORBIDDEN,
            reason="project_authoring_requires_manual_review",
            managed_authoring_tools=[
                "project.memory_save",
                "project.skill_draft_save",
                "project.workflow_draft_save",
                "project.item_activate",
            ],
            guidance="Raw file tools cannot modify .agcore/**; use the managed authoring tools instead "
                     "(they save and activate through their own approval).",
        )
    return normalized


class WorkspaceToolAdapter:
    def __init__(
        self,
        manager: WorkspaceManager,
        retriever: WorkspaceRetriever,
        assembler: ContextAssembler,
        settings: Optional[Any] = None,
        agtools: Optional[Any] = None,
    ) -> None:
        self.manager = manager
        self.retriever = retriever
        self.assembler = assembler
        self.settings = settings
        self._agtools = agtools
        self.reader = DocumentReader(manager.store, self._parse_inline)

    def _parse_inline(self, *, name, mime_type, data, pages, cursor, max_chars):
        """AGTools dk/v1 read-inline: parse the original bytes without storing or indexing them."""
        from app.knowledge.contracts import ReadMode, ReadRequest
        from app.knowledge.providers import AgtoolsProvider

        if self._agtools is None:
            self._agtools = AgtoolsProvider()
        request = ReadRequest(
            document_id="ws-inline-read", mode=ReadMode.PAGES if pages else ReadMode.FULL,
            pages=pages, cursor=cursor, max_chars=max_chars,
        )
        return self._agtools.read_inline(name=name, mime_type=mime_type, data=data, request=request)

    # -- manifest ----------------------------------------------------------------
    @staticmethod
    def manifest() -> Dict[str, Any]:
        return TOOL_MANIFEST

    @staticmethod
    def tool_names() -> List[str]:
        return [tool["name"] for tool in TOOL_MANIFEST["tools"]]

    @staticmethod
    def tool_spec(name: str) -> Optional[Dict[str, Any]]:
        for tool in TOOL_MANIFEST["tools"]:
            if tool["name"] == name:
                return tool
        return None

    def _check_capability(self, name: str, context: ToolInvocationContext) -> None:
        capability = context.capability or {}
        allowed = capability.get("allowed_tools")
        if allowed is not None and name not in allowed:
            raise WorkspaceFailure(WorkspaceErrorCode.CAPABILITY_DENIED, tool=name)
        if capability.get("read_only") and name in WRITE_TOOLS:
            raise WorkspaceFailure(WorkspaceErrorCode.CAPABILITY_DENIED, tool=name, reason="read_only_capability")
        if capability.get("write") is False and name in WRITE_TOOLS:
            raise WorkspaceFailure(WorkspaceErrorCode.CAPABILITY_DENIED, tool=name, reason="write_not_granted")
        if capability.get("delete") is False and name == "workspace_delete_file":
            raise WorkspaceFailure(WorkspaceErrorCode.CAPABILITY_DENIED, tool=name, reason="delete_not_granted")

    def invoke(self, name: str, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        canonical = LEGACY_TOOL_ALIASES.get(name, name)
        if canonical not in self.tool_names() and name not in LEGACY_TOOL_ALIASES:
            return {"status": "error", "error": {"code": "unknown_tool", "message": name}}
        try:
            self._check_capability(canonical, context)
            started = time.monotonic()
            # v1 aliases keep their own handler so old callers see the old payload shape.
            handler = getattr(self, f"_{name if name in LEGACY_TOOL_ALIASES else canonical}")
            arguments, path_notes = self._normalize_paths(arguments or {}, context)
            result = handler(arguments, context)
            if path_notes and isinstance(result, dict):
                result.setdefault("path_normalized", path_notes)
            spec = self.tool_spec(canonical) or {}
            return {
                "status": "ok",
                "tool": name,
                "side_effects": spec.get("side_effects", "none"),
                "duration_ms": int((time.monotonic() - started) * 1000),
                "result": result,
            }
        except WorkspaceFailure as failure:
            error = failure.error.model_dump(mode="json")
            if error.get("code") == WorkspaceErrorCode.APPROVAL_REQUIRED.value:
                return {"status": "approval_required", "tool": name, "error": error, "approval": error.get("context", {})}
            return {"status": "error", "tool": name, "error": error}
        except (ValueError, TypeError) as exc:
            return {
                "status": "error",
                "tool": name,
                "error": {"code": "invalid_request", "message": str(exc)[:300]},
            }

    # -- read tools ---------------------------------------------------------------
    def _workspace_list_files(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        limit = max(1, min(int(arguments.get("limit") or 500), 5000))
        parent_id = arguments.get("parent_id")
        if arguments.get("path"):
            parent_id = resolve_file(
                self.manager, workspace_id, context.scope, path=arguments["path"]
            ).file_id
        files = self.manager.list_files(
            workspace_id,
            context.scope,
            parent_id=parent_id,
            recursive=bool(arguments.get("recursive", False)),
        )
        kind = arguments.get("kind")
        if kind:
            files = [item for item in files if item.kind.value == kind]
        total = len(files)
        entries = [self._entry(item) for item in files[:limit]]
        return self._with_listing_coverage(workspace_id, {
            "workspace_id": workspace_id,
            "entries": entries,
            "files": entries,  # v1 compatibility
            "total": total,
            "truncated": total > limit,
            "folders": sum(1 for item in files if item.kind is FileKind.FOLDER),
        })

    def _workspace_find_files(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        query = (arguments.get("query") or "").strip()
        glob = (arguments.get("glob") or "").strip()
        if not query and not glob:
            raise ValueError("query or glob is required")
        limit = max(1, min(int(arguments.get("limit") or 20), 200))
        kind = arguments.get("kind")
        needle = query.lower()
        scored: List[Tuple[int, str, FileIdentity]] = []
        for identity in self.manager.list_files(workspace_id, context.scope, recursive=True):
            if kind and identity.kind.value != kind:
                continue
            rel = relative_path_of(identity)
            haystack = f"{identity.name} {rel}".lower()
            if glob and not (fnmatch.fnmatch(rel.lower(), glob.lower()) or fnmatch.fnmatch(identity.name.lower(), glob.lower())):
                continue
            if needle:
                if needle not in haystack:
                    continue
                score = 3 if identity.name.lower() == needle else 2 if identity.name.lower().startswith(needle) else 1
            else:
                score = 1
            scored.append((-score, rel, identity))
        scored.sort(key=lambda item: (item[0], item[1]))
        matches = [self._entry(identity) for _score, _rel, identity in scored[:limit]]
        payload = {"workspace_id": workspace_id, "matches": matches, "total": len(scored), "limited": len(scored) > limit}
        excluded = self._excluded_name_matches(workspace_id, context.scope, needle, glob, limit)
        if excluded:
            # HF03 Live Delta D03: a name the last scan found but did not register is answered as such
            payload["excluded_matches"] = excluded
            payload["excluded_note"] = ("These files exist in the folder but are outside the registered range "
                                        "(reason given); they cannot be read or searched here. Do not say they "
                                        "do not exist.")
        return self._with_listing_coverage(workspace_id, payload)

    def _excluded_name_matches(self, workspace_id: str, scope: Any, needle: str, glob: str, limit: int) -> List[Dict[str, Any]]:
        """Excluded paths the last scan recorded whose name matches a find_files query (same match rule)."""

        try:
            recorded = self._recorded_exclusions(workspace_id, scope)
        except Exception:  # noqa: BLE001 - the registered matches above stand on their own
            return []
        if recorded is None:
            return []
        out: List[Dict[str, Any]] = []
        for rel, reason in sorted((recorded[1].get("excluded_paths") or {}).items()):
            name = rel.rsplit("/", 1)[-1]
            if glob and not (fnmatch.fnmatch(rel.lower(), glob.lower()) or fnmatch.fnmatch(name.lower(), glob.lower())):
                continue
            if needle and needle not in f"{name} {rel}".lower():
                continue
            out.append({"path": "/" + rel, "name": name, "reason": str(reason), "registered": False})
            if len(out) >= limit:
                break
        return out

    def _workspace_get_file_info(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        identity = resolve_file(
            self.manager,
            workspace_id,
            context.scope,
            file_id=arguments.get("file_id"),
            path=arguments.get("path"),
        )
        result: Dict[str, Any] = {
            "file": self._entry(identity),
            "chunks": self.manager.store.count_chunks_for_file(identity.file_id),
            "revisions": [],
        }
        if arguments.get("include_revisions", True) and identity.kind is FileKind.FILE:
            rows = self.manager.store.list_revisions(identity.file_id)
            result["revisions"] = [
                {
                    "revision": int(row["revision"]),
                    "content_hash": row.get("content_hash"),
                    "size_bytes": int(row.get("size_bytes") or 0),
                    "created_at": row.get("created_at"),
                }
                for row in rows[-10:]
            ]
        return result

    def _recorded_exclusions(self, workspace_id: str, scope: Any = None) -> Optional[Tuple[Any, Dict[str, Any]]]:
        """The caller's folder Workspace record and its last scan summary, or None where exclusions are not
        revealed (a delegated run sees only its selected files; no folder; a local browser folder).
        REV.01 R06: the caller's own access and the open lifecycle are re-checked before anything is revealed."""

        from app.workspace.pins import current_delegated_files

        if current_delegated_files.get() is not None:
            return None
        record = self.manager._workspace_record(workspace_id, scope)
        self.manager._require_open(record)
        if not self.manager._is_folder_backed(record) or self.manager._is_local_browser(record):
            return None
        import json as _json

        raw = (self.manager.store.get_watch_state(workspace_id) or {}).get("last_scan_summary")
        return record, (_json.loads(raw) if raw else {})

    def _unregistered_path_failure(self, workspace_id: str, path: Any, scope: Any = None,
                                   observed_reason: Optional[str] = None) -> Optional[WorkspaceFailure]:
        """CLOSE-03 ADDENDUM 02 R06: a path that is not registered but exists in the folder because the last
        scan excluded it (file-count quota / unreadable) is reported as such — one confined stat of that path,
        no scan, no registration — so the model can answer that the file is outside the registered range
        instead of that it does not exist. Anything else keeps the original failure.

        HF03 Live Delta D03: ``observed_reason`` is an exclusion this call already confirmed (on-demand
        registration found the file and refused it as over the size limit); it stands even before a scan
        has recorded it."""

        if not isinstance(path, str) or not path.strip():
            return None
        try:
            recorded = self._recorded_exclusions(workspace_id, scope)
            if recorded is None:
                return None  # a delegated run keeps the indistinguishable not-found
            record, summary = recorded
            from app.workspace import folder as folderfs
            from app.workspace.manager import validate_relative_path

            rel = validate_relative_path(path.strip().lstrip("/"))
            reason = (summary.get("excluded_paths") or {}).get(rel) or observed_reason
            if reason is None:
                return None  # not an exclusion this scan recorded: no claim either way
            entry = folderfs.stat_relative(self.manager._root_path(record), rel)  # confined to the root
            if entry is None or not entry.is_file:
                return None
            scan = {"excluded": summary.get("excluded")}
        except Exception:  # noqa: BLE001 - only a confirmed exclusion changes the answer
            return None
        code = {"quota_exceeded": WorkspaceErrorCode.QUOTA_EXCEEDED,
                "file_too_large": WorkspaceErrorCode.FILE_TOO_LARGE}.get(reason, WorkspaceErrorCode.FILE_NOT_FOUND)
        return WorkspaceFailure(
            code,
            "This file exists in the folder but is outside the registered range of this Workspace "
            f"({reason}); it cannot be read, listed or searched here. Do not say it does not exist.",
            path=rel, registered=False, reason=reason, excluded_count=int(scan.get("excluded") or 0),
            retryable=False, effect="not_applied", scope_limited=True,
        )

    def _workspace_read_file(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        try:
            identity = resolve_file(
                self.manager,
                workspace_id,
                context.scope,
                file_id=arguments.get("file_id"),
                path=arguments.get("path"),
            )
        except WorkspaceFailure as failure:
            # F-LIVE-07: on-demand registration of a file over the size limit fails as file_too_large first
            if failure.error.code in (WorkspaceErrorCode.FILE_NOT_FOUND, WorkspaceErrorCode.FILE_TOO_LARGE) \
                    and not arguments.get("file_id"):
                observed = "file_too_large" if failure.error.code == WorkspaceErrorCode.FILE_TOO_LARGE else None
                excluded = self._unregistered_path_failure(workspace_id, arguments.get("path"), context.scope,
                                                           observed_reason=observed)
                if excluded is not None:
                    raise excluded from None
            raise
        max_tokens = _read_page_tokens(arguments.get("max_tokens"), context.context_budget)
        try:
            content = self.manager.read_file(
                workspace_id,
                identity.file_id,
                context.scope,
                revision=int(arguments["revision"]) if arguments.get("revision") else None,
            )
        except WorkspaceFailure as failure:
            if failure.error.code == WorkspaceErrorCode.FILE_TOO_LARGE:
                # HF03 Live Delta D04: a registered file now over the per-file limit exists but cannot be read
                # here; the refusal is final and changed nothing (never a conflict to retry, never "absent").
                context_fields = {k: v for k, v in failure.error.context.items() if k != "locator"}
                failure = WorkspaceFailure(
                    WorkspaceErrorCode.FILE_TOO_LARGE,
                    "This file exists in the Workspace but now exceeds the per-file size limit; it cannot be read "
                    "here. Do not say it does not exist.",
                    **{**context_fields, "registered": True, "reason": "file_too_large",
                       "retryable": False, "effect": "not_applied", "scope_limited": True},
                )
            raise _read_failure(failure, identity.file_id, getattr(identity, "revision", None)) from None
        metadata = {
            "file_id": identity.file_id, "path": relative_path_of(identity), "name": identity.name,
            "mime_type": identity.mime_type, "revision": content.revision,
            "revision_status": content.revision_status.value, "content_hash": content.content_hash,
            "index_status": getattr(identity.index_status, "value", identity.index_status),
        }
        mode = arguments.get("mode")
        if mode in {"outline", "summarize"}:
            if content.text is None:
                raise WorkspaceFailure(WorkspaceErrorCode.UNSUPPORTED_MEDIA_TYPE,
                                       "Use the document outline and section tools for parsed files.")
            if mode == "outline":
                from app.runtime.adaptive_reading import outline

                headings = outline(content.text)
                offset = int(arguments.get("offset_chars", 0))
                available = [item for item in headings if item["end"] > offset]
                # Return a bounded metadata page and an original-source continuation.
                page, used = [], 0
                for item in available:
                    size = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
                    if page and used + size > max_tokens * 3:
                        break
                    page.append(item)
                    used += size
                next_offset = page[-1]["end"] if len(page) < len(available) else None
                return {**metadata, "outline": page, "total_chars": len(content.text),
                        "next_offset_chars": next_offset, "coverage_scope": arguments.get("coverage_scope")}
            if not context.extra.get("runtime_summary"):
                raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "Summarize mode requires an active agent run.")
            start = int(arguments.get("offset_chars", 0))
            end = int(arguments.get("end_offset_chars", len(content.text)))
            objective = (arguments.get("summary_objective") or "").strip()
            if not objective or not 0 <= start < end <= len(content.text):
                raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "Supply a summary objective and a valid source range.")
            context.extra["summary_input"] = (content.text, objective, start, end)
            return {**metadata, "coverage_scope": arguments.get("coverage_scope") or ("all" if start == 0 and end == len(content.text) else "range")}
        if arguments.get("include_indexed_text") and not arguments.get("mode"):
            arguments = {**arguments, "mode": "indexed_chunks"}  # backward compatible flag
        try:
            result = self.reader.read(
                identity=identity,
                content=content,
                workspace_id=workspace_id,
                arguments=arguments,
                max_tokens=max_tokens,
                sanitize=sanitize_document_text,
            )
        except ReaderError as exc:
            raise _read_failure(WorkspaceFailure(exc.code, exc.message, file_id=identity.file_id, **exc.context),
                                identity.file_id, content.revision) from None
        tokens = len((result.get("text") or "").encode("utf-8")) // 3
        if context.extra.get("defer_read_budget"):
            context.extra["read_tokens"] = tokens
        else:
            _spend_run_read_budget(tokens)
        return {
            **metadata,
            **result,
            **({"coverage_scope": arguments["coverage_scope"]} if arguments.get("coverage_scope") else {}),
            "injection_suspected": detect_injection(result.get("text") or ""),
        }

    def _workspace_view_page(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        from pathlib import PurePosixPath as _Path

        from app.workspace.reader import IMAGES, PARSEABLE

        workspace_id = self._require(arguments, "workspace_id")
        identity = resolve_file(self.manager, workspace_id, context.scope,
                                file_id=arguments.get("file_id"), path=arguments.get("path"))
        content = self.manager.read_file(workspace_id, identity.file_id, context.scope)  # access check first
        suffix = _Path(identity.name).suffix.lower()
        if suffix == ".pdf":
            mime = PARSEABLE[".pdf"]
        elif suffix in IMAGES:
            mime = IMAGES[suffix]
        else:
            raise WorkspaceFailure(WorkspaceErrorCode.UNSUPPORTED_MEDIA_TYPE, "vision reads PDF pages and image files")
        if self._agtools is None:
            from app.knowledge.providers import AgtoolsProvider

            self._agtools = AgtoolsProvider()
        try:
            out = self._agtools.vision_analyze_page(
                name=identity.name, mime_type=mime, data=content.bytes,
                page=int(arguments["page"]) if arguments.get("page") else (1 if mime == PARSEABLE[".pdf"] else None),
                region=arguments.get("region"), prompt=str(arguments.get("question") or ""),
            )
        except Exception as exc:  # AGTools unreachable or refused the input
            code = getattr(getattr(getattr(exc, "body", None), "code", None), "value", "") or type(exc).__name__
            if code in ("invalid_request", "unsupported_format"):
                raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, str(exc)[:200]) from None
            raise WorkspaceFailure(WorkspaceErrorCode.VISION_UNAVAILABLE,
                                   "vision service unreachable; do not describe the image", retryable=True) from None
        if not out.get("analysed"):
            raise WorkspaceFailure(
                WorkspaceErrorCode.VISION_UNAVAILABLE,
                "the image was not analysed; say so and do not describe it",
                reason=out.get("error") or "vision_unavailable", source=out.get("source") or {},
            )
        return {
            "file_id": identity.file_id, "name": identity.name, "revision": content.revision,
            "content_hash": content.content_hash, "analysed": True, "text": out.get("text") or "",
            "engine": out.get("engine"), "model": out.get("model"),
            # evidence: which document, revision and page (and region) the description is about
            "source": {"document_ref": f"workspace:{identity.file_id}@{content.revision}", **(out.get("source") or {})},
        }

    def _workspace_search_text(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        query = self._require(arguments, "query")
        case_sensitive = bool(arguments.get("case_sensitive", False))
        pattern = re.compile(re.escape(query), 0 if case_sensitive else re.IGNORECASE)
        max_files = max(1, min(int(arguments.get("max_files") or 200), 2000))
        per_file = max(1, min(int(arguments.get("max_matches_per_file") or 5), 50))
        file_ids = set(arguments.get("file_ids") or [])
        matches: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        scanned = 0
        truncated_scan = False
        for identity in self.manager.list_files(workspace_id, context.scope, recursive=True):
            if identity.kind is not FileKind.FILE:
                continue
            if file_ids and identity.file_id not in file_ids:
                continue
            if scanned >= max_files:
                truncated_scan = True
                break
            scanned += 1
            try:
                text, revision, content_hash = _read_text(self.manager, workspace_id, identity, context.scope)
            except WorkspaceFailure as exc:
                skipped.append({"file_id": identity.file_id, "name": identity.name, "reason": exc.error.code.value})
                continue
            if text is None:
                # WO-R3.1 WO-01/WO-03: a PDF/Office/sheet has no raw text. Search its indexed text of
                # this revision instead, and say so; never report "no match" for a file not searched.
                indexed = self._search_indexed_text(identity, revision, content_hash, pattern, per_file)
                if indexed is None:
                    status = getattr(identity.index_status, "value", identity.index_status) or "NONE"
                    skipped.append({"file_id": identity.file_id, "name": identity.name,
                                    "reason": "not_searchable_text" if status == "SKIPPED" else f"text_index_{status.lower()}"})
                elif indexed:
                    matches.append(indexed)
                continue
            if not text:
                continue
            hits: List[Dict[str, Any]] = []
            total = 0
            for match in pattern.finditer(text):
                total += 1
                if len(hits) >= per_file:
                    continue
                index = match.start()
                line_start = text.rfind("\n", 0, index) + 1
                line_end = text.find("\n", match.end())
                if line_end < 0:
                    line_end = len(text)
                # Centre long-line excerpts around the actual match. Coordinates refer to
                # the original text even when safety sanitization rewrites delimiters.
                preview_start = max(line_start, index - 150)
                preview_end = min(line_end, max(match.end(), preview_start + 300))
                hits.append({
                    "line": text.count("\n", 0, index) + 1,
                    "text": sanitize_document_text(text[preview_start:preview_end]),
                    "returned_char_range": [preview_start, preview_end],
                })
            if not total:
                continue
            matches.append(
                {
                    "file_id": identity.file_id,
                    "path": relative_path_of(identity),
                    "relative_path": relative_path_of(identity),
                    "name": identity.name,
                    "revision": revision,
                    "content_hash": content_hash,
                    "occurrences": total,
                    "total_chars": len(text),
                    "hits": hits,
                    "injection_suspected": detect_injection(text),
                }
            )
        return self._with_coverage(workspace_id, {
            "workspace_id": workspace_id,
            "query": query,
            "matches": matches,
            "total_matches": sum(item["occurrences"] for item in matches),
            "files_scanned": scanned,
            "truncated_scan": truncated_scan,
            # Files that could not be searched (no raw text and no ready index): "no match" does
            # not cover them. The reader or workspace_retrieve can still be used.
            "skipped_files": skipped[:50],
            "result": "matches" if matches else ("not_searched" if skipped and not matches and scanned == len(skipped) else "no_matches"),
        })

    def _search_indexed_text(self, identity, revision, content_hash, pattern, per_file):
        """Exact-string search over the indexed chunks of one revision (None when not indexed)."""

        status = getattr(identity.index_status, "value", identity.index_status)
        if status != IndexState.READY.value:
            return None
        rows, total = self.manager.store.chunk_window(identity.file_id, revision, 0, 10_000)
        if not total:
            return None
        hits: List[Dict[str, Any]] = []
        occurrences = 0
        for row in rows:
            body = row.get("content") or ""
            for match in pattern.finditer(body):
                occurrences += 1
                if len(hits) < per_file:
                    line_start = body.rfind("\n", 0, match.start()) + 1
                    line_end = body.find("\n", match.end())
                    hits.append({
                        "chunk_index": row.get("chunk_index"),
                        "page": row.get("page_number"),
                        "section": row.get("section"),
                        "text": sanitize_document_text(body[line_start:line_end if line_end >= 0 else len(body)])[:300],
                    })
        if not occurrences:
            return {}
        return {
            "file_id": identity.file_id, "path": relative_path_of(identity), "relative_path": relative_path_of(identity),
            "name": identity.name, "revision": revision, "content_hash": content_hash,
            "occurrences": occurrences, "hits": hits, "searched": "indexed_text",
            "injection_suspected": False,
        }

    def _workspace_retrieve(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        query = self._require(arguments, "query")
        self.manager.ensure_open(workspace_id, context.scope)
        mode = SearchMode(arguments.get("mode") or SearchMode.HYBRID.value)
        requested = arguments.get("token_budget")
        budget = int(requested) if requested else None
        if context.context_budget:
            budget = min(budget or int(context.context_budget), int(context.context_budget))
        file_ids = list(arguments.get("file_ids") or [])
        if arguments.get("file_id") and arguments["file_id"] not in file_ids:
            file_ids.append(arguments["file_id"])  # WP-03: one contract for file_id / file_ids
        scope_note: Optional[Dict[str, Any]] = None
        named = _named_file_scope()
        if named:
            if not file_ids:
                # CLOSE-02 U05-a/c: the file the user named is this turn's default scope (not a forced read).
                file_ids = list(named)
                scope_note = {"source": "named_in_message", "file_ids": list(named)}
            elif set(file_ids) - set(named):
                scope_note = {"source": "model_widened", "named_file_ids": list(named), "file_ids": list(file_ids)}
        stale: List[Dict[str, Any]] = []
        response = self.assembler.build(
            workspace_id,
            query,
            top_k=int(arguments.get("top_k") or 8),
            token_budget=budget,
            file_ids=file_ids or None,
            mode=mode,
            stale_sink=stale,
        )
        include_context = bool(arguments.get("include_context", True))
        payload = response.model_dump(mode="json")
        if scope_note is not None:
            payload["scope"] = scope_note
        if response.tentative_evidence:
            payload["tentative_evidence"] = True
        payload["mode_effective"] = payload.get("mode_effective") or mode.value
        payload["citations"] = payload.get("sources", [])
        if not include_context:
            payload["context_text"] = ""
        neighbors = max(0, min(int(arguments.get("neighbor_chunks") or 0), 3))
        payload["retrieved"] = self._locate_hits(workspace_id, context, payload.get("retrieved") or [], neighbors, stale)
        if stale:
            # WO-B01-S02 U2.2: hits of another revision of a pinned file were dropped, not cited.
            unique = {(item["file_id"], item["chunk_revision"]): item for item in stale}
            payload["stale_hits"] = list(unique.values())[:20]
        # A hit is a pointer into a document, never proof the document was read in full.
        payload["coverage_note"] = "search_results_are_excerpts"
        if not payload["retrieved"]:
            payload["no_search_results"] = True
        return self._with_coverage(workspace_id, payload)

    def _locate_hits(self, workspace_id, context, hits, neighbors, stale=None):
        """WP-03: give every hit a locator the reader accepts as-is, plus optional neighbours."""
        from app.workspace.pins import chunk_is_stale
        from app.workspace.reader import encode_cursor

        rows = self.manager.store.chunks_by_ids([hit["chunk_id"] for hit in hits])
        files: Dict[str, Any] = {}
        located = []
        for rank, hit in enumerate(hits):
            row = rows.get(hit["chunk_id"])
            if row is None or row["workspace_id"] != workspace_id:
                located.append(hit)
                continue
            if chunk_is_stale(hit["file_id"], row["file_revision"], stale):
                continue
            record = files.get(hit["file_id"])
            if record is None:
                record = files[hit["file_id"]] = self.manager.store.get_file(workspace_id, hit["file_id"]) or {}
            index = int(row["chunk_index"])
            current = record.get("revision") == row["file_revision"]
            item = {
                **hit,
                "document_ref": f"workspace:{hit['file_id']}@{row['file_revision']}",
                "chunk_index": index,
                "char_range": [row.get("offset_start"), row.get("offset_end")],
                "pdf_page_number": row.get("page_number"),
                "citation_ref": row.get("citation_id"),
                "revision_current": current,
                "returned_char_range": _excerpt_source_range(row, hit.get("excerpt") or ""),
                # Pass straight to workspace_read_file as {"file_id", "cursor"}: reads from this chunk.
                "read_cursor": encode_cursor(
                    hit["file_id"], row["file_revision"], record.get("content_hash") or "",
                    "indexed_chunks", {"chunk": max(0, index - neighbors)},
                ) if current and record.get("content_hash") else None,
            }
            if neighbors and rank < 5:
                window, _ = self.manager.store.chunk_window(
                    hit["file_id"], row["file_revision"], max(0, index - neighbors), 2 * neighbors + 1
                )
                item["neighbor_chunks"] = [
                    {"chunk_index": n["chunk_index"], "chunk_id": n["chunk_id"],
                     "pdf_page_number": n.get("page_number"), "text": sanitize_document_text(n["content"])[:1200]}
                    for n in window if n["chunk_index"] != index and n["workspace_id"] == workspace_id
                ]
            located.append(item)
        return located

    # -- write tools --------------------------------------------------------------
    def _workspace_create_file(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        rel = ensure_agent_writable_path(self._require(arguments, "path"))
        content = arguments.get("content")
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        # WO-R3.1 WO-04: a text write can never produce a valid Office/PDF/image file. Live R31-05:
        # after a refused rebuild the model wrote CSV-like text into sales-v2.xlsx (not a zip).
        suffix = PurePosixPath(rel).suffix.lower()
        if suffix in _BINARY_DOCUMENT_SUFFIXES:
            raise WorkspaceFailure(
                WorkspaceErrorCode.INVALID_REQUEST, path=rel, reason="binary_format_requires_document_tool",
                use="workspace_update_document" if self._find_rel(workspace_id, context.scope, rel) else "workspace_create_document",
            )
        existing = self._find_rel(workspace_id, context.scope, rel)
        if existing is not None and existing.kind is FileKind.FOLDER:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, path=rel, reason="is_a_folder")
        actual_hash = existing.content_hash if existing is not None else None
        if "candidate_base_hash" in context.extra and actual_hash != context.extra["candidate_base_hash"]:
            raise WorkspaceFailure(WorkspaceErrorCode.CONTENT_CONFLICT, path=rel)
        confirmed = bool(arguments.get("overwrite") and arguments.get("confirm_overwrite"))
        if existing is not None and not confirmed:
            from app.core.auth import current_run_approvals, has_user_approval

            grants = current_run_approvals.get() or frozenset()
            if has_user_approval(grants, tool_name="workspace_create_file", action="overwrite", target_path=rel):
                confirmed = True
        if existing is not None and not confirmed:
            raise WorkspaceFailure(
                WorkspaceErrorCode.APPROVAL_REQUIRED,
                path=rel,
                file_id=existing.file_id,
                current_revision=existing.revision,
                action="overwrite",
                required=["overwrite", "confirm_overwrite"],
            )
        request = WorkspaceWriteRequest(
            path=rel,
            content=content,
            mime_type=arguments.get("mime_type"),
            expected_content_hash=existing.content_hash if existing is not None else None,
            create_parents=bool(arguments.get("create_parents", True)),
            overwrite=confirmed,
        )
        result = self.manager.write_file(workspace_id, context.scope, request)
        payload = result.model_dump(mode="json")
        payload["created"] = existing is None
        payload["length"] = _length_of(content)  # CLOSE-02 A2-c: characters next to bytes, with their unit
        payload["injection_suspected"] = detect_injection(content)
        payload["file"] = payload.get("file") or {}
        payload["file"]["path"] = "/" + rel
        payload["file"]["relative_path"] = rel
        return payload

    # -- WO-R3.1 WO-03: one path contract for every workspace tool ---------------------------
    _PATH_KEYS = ("path", "output_path", "destination", "destination_path", "new_path", "parent_path")

    def _normalize_paths(self, arguments: Dict[str, Any], context: ToolInvocationContext):
        """Tools display paths as "/reports/a.pdf" (workspace-rooted); accept that form back.

        Handles leading "/", "./", trailing "/", Windows backslashes, and the workspace's own
        absolute root prefix (POSIX or Windows). Root references ("", "/", ".") map to "" for
        root listing instead of "." (which validate_relative_path rejects). Anything outside the
        workspace root, "..", foreign drive letters, UNC paths, and control chars are left for
        validate_relative_path to reject fail-closed.
        """

        notes: List[Dict[str, str]] = []
        workspace_id = arguments.get("workspace_id")
        root = None
        for key in self._PATH_KEYS:
            value = arguments.get(key)
            if not isinstance(value, str):
                continue
            if value.startswith("//") or value.startswith("\\\\"):
                continue
            if root is None and workspace_id:
                try:
                    record = self.manager.store.get_workspace(workspace_id) or {}
                    root = (record.get("root_path") or "").replace("\\", "/").rstrip("/")
                except Exception:
                    root = ""
            fixed = value.strip()
            # Normalize Windows backslashes when relative or matching workspace root
            fixed_slash = fixed.replace("\\", "/")
            if root:
                if fixed_slash == root or fixed_slash.lower() == root.lower():
                    fixed_slash = ""
                elif fixed_slash.startswith(root + "/") or fixed_slash.lower().startswith(root.lower() + "/"):
                    fixed_slash = fixed_slash[len(root):]
            # Do not rewrite foreign Windows drive paths (e.g. "D:/outside") — let validate_relative_path reject
            if len(fixed_slash) >= 2 and fixed_slash[1] == ":" and fixed_slash[0].isalpha():
                continue
            # Only normalize if the input had slash/dot/trailing-slash quirks
            if fixed_slash in {"", "/", "."}:
                fixed_slash = ""
            else:
                if fixed_slash.startswith("/"):
                    fixed_slash = fixed_slash.lstrip("/")
                while fixed_slash.startswith("./"):
                    fixed_slash = fixed_slash[2:]
                # Collapse interior "/./" segments without touching ".."
                while "/./" in fixed_slash:
                    fixed_slash = fixed_slash.replace("/./", "/")
                fixed_slash = fixed_slash.rstrip("/")
                if fixed_slash == ".":
                    fixed_slash = ""
            if fixed_slash != value:
                arguments = {**arguments, key: fixed_slash}
                notes.append({"argument": key, "given": value, "used": fixed_slash})
        return arguments, notes

    # -- WO-R3.1 WO-04: office artifact lifecycle -------------------------------------------
    def _artifacts(self):
        from app.workspace.artifacts import ArtifactLifecycle

        if self._agtools is None:
            from app.knowledge.providers import AgtoolsProvider

            self._agtools = AgtoolsProvider()
        return ArtifactLifecycle(
            self.manager, self._agtools,
            find_rel=self._find_rel,
            download_url=lambda ws, fid, rev: f"/api/v1/workspaces/{ws}/files/{fid}/content?revision={rev}",
        )

    def _artifact_call(self, fn):
        from app.knowledge.contracts import KnowledgeError
        from app.workspace.artifacts import ArtifactError

        try:
            return fn()
        except ArtifactError as exc:
            # Not saved: say so explicitly, with the reason; never a success-shaped payload.
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, saved=False, reason=exc.code,
                                   message=exc.message, **exc.context) from exc
        except KnowledgeError as exc:
            # The document engine refused the request (e.g. an operation it cannot apply): pass its
            # reason on so the caller can correct the arguments. Live R31-05/06 only saw
            # "execution_error" here and fell back to rebuilding the file.
            code = getattr(getattr(exc, "code", None), "value", None) or str(getattr(exc, "code", "engine_error"))
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, saved=False, reason=f"engine_{code}",
                                   message=str(getattr(exc, "message", None) or exc)[:500],
                                   detail=getattr(exc, "detail", None)) from exc
        except (WorkspaceFailure, ValueError):
            raise
        except Exception as exc:  # never a bare execution_error: name what failed, not where
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, saved=False, reason="artifact_internal_error",
                                   message=f"{type(exc).__name__}: {str(exc)[:300]}") from exc

    def _workspace_create_document(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        blocks = arguments.get("blocks")
        if not isinstance(blocks, list) or not blocks:
            raise ValueError("blocks must be a non-empty list")
        return self._artifact_call(lambda: self._artifacts().create(
            workspace_id, context.scope, path=ensure_agent_writable_path(self._require(arguments, "path")), blocks=blocks,
            sheet_name=arguments.get("sheet_name"),
            overwrite=bool(arguments.get("overwrite")), confirm_overwrite=bool(arguments.get("confirm_overwrite")),
        ))

    def _workspace_update_document(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        operations = arguments.get("operations")
        if not isinstance(operations, list) or not operations:
            raise ValueError("operations must be a non-empty list")
        identity = resolve_file(self.manager, workspace_id, context.scope, file_id=arguments.get("file_id"), path=arguments.get("path"))
        ensure_agent_writable_path(relative_path_of(identity))
        output_path = arguments.get("output_path")
        if output_path:
            output_path = ensure_agent_writable_path(output_path)
        return self._artifact_call(lambda: self._artifacts().update(
            workspace_id, context.scope, file_id=arguments.get("file_id"), path=arguments.get("path"),
            operations=operations, expected_revision=arguments.get("expected_revision"),
            output_path=output_path, overwrite=bool(arguments.get("overwrite")),
            confirm_overwrite=bool(arguments.get("confirm_overwrite")),
        ))

    def _workspace_patch_file(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        return self._commit_patch(workspace_id, context, self._prepare_patch(workspace_id, arguments, context))

    def _prepare_patch(self, workspace_id: str, arguments: Dict[str, Any], context: ToolInvocationContext):
        identity = resolve_file(
            self.manager,
            workspace_id,
            context.scope,
            file_id=arguments.get("file_id"),
            path=arguments.get("path"),
        )
        ensure_agent_writable_path(relative_path_of(identity))
        if identity.kind is not FileKind.FILE:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "folder has no content")
        expected = arguments.get("expected_revision")
        if expected is not None and int(expected) != identity.revision:
            raise WorkspaceFailure(
                WorkspaceErrorCode.REVISION_CONFLICT,
                expected_revision=int(expected),
                current_revision=identity.revision,
            )
        text, previous_revision, previous_hash = _read_text(self.manager, workspace_id, identity, context.scope)
        if text is None:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "binary file cannot be patched")
        updated = text
        replacements = 0
        edits = arguments.get("edits") or []
        if edits:
            for edit in edits:
                find = edit.get("find")
                replace = edit.get("replace")
                if not isinstance(find, str) or not isinstance(replace, str) or not find:
                    raise ValueError("edits need non-empty find/replace")
                occurrences = updated.count(find)
                if occurrences == 0:
                    raise WorkspaceFailure(WorkspaceErrorCode.PATCH_CONFLICT, reason="find_not_found", find=find[:120])
                if occurrences > 1 and not edit.get("all"):
                    raise WorkspaceFailure(
                        WorkspaceErrorCode.PATCH_CONFLICT,
                        reason="ambiguous_find",
                        occurrences=occurrences,
                        find=find[:120],
                    )
                updated = updated.replace(find, replace) if edit.get("all") else updated.replace(find, replace, 1)
                replacements += occurrences if edit.get("all") else 1
        if arguments.get("section") is not None:
            section = self._require(arguments, "section")
            content = arguments.get("content")
            if not isinstance(content, str):
                raise ValueError("content is required with section")
            updated, _found = replace_section(
                updated, section, content, append_if_missing=bool(arguments.get("append_if_missing", False))
            )
            replacements += 1
        if not edits and arguments.get("section") is None:
            raise ValueError("edits or section is required")
        return identity, text, updated, previous_revision, previous_hash, replacements

    def _commit_patch(self, workspace_id: str, context: ToolInvocationContext, staged) -> Dict[str, Any]:
        identity, text, updated, previous_revision, previous_hash, replacements = staged
        if updated == text:
            return {
                "file": self._entry(identity),
                "previous_revision": previous_revision,
                "revision": previous_revision,
                "diff": "",
                "replacements": 0,
                "no_change": True,
            }
        rel = relative_path_of(identity)
        if identity.content_origin is ContentOrigin.BLOB:
            # Blob (v1) workspaces have no path index for the write contract: reuse the v1
            # create/overwrite path with the revision guard instead.
            updated_identity = self.manager.create_file(
                workspace_id,
                context.scope,
                identity.name,
                updated.encode("utf-8"),
                parent_id=identity.parent_id,
                overwrite=True,
                expected_revision=previous_revision,
            )
            new_revision = updated_identity.revision
            content_hash = updated_identity.content_hash
            entry = self._entry(updated_identity)
        else:
            result = self.manager.write_file(
                workspace_id,
                context.scope,
                WorkspaceWriteRequest(
                    path=rel,
                    content=updated,
                    mime_type=identity.mime_type,
                    expected_content_hash=previous_hash,
                    create_parents=False,
                    overwrite=True,
                ),
            )
            new_revision = result.revision
            content_hash = result.content_hash
            entry = self._entry(result.file) if result.file is not None else self._entry(identity)
        return {
            "file": entry,
            "previous_revision": previous_revision,
            "revision": new_revision,
            "content_hash": content_hash,
            "diff": _unified_diff(rel, text, updated),
            "replacements": replacements,
            "length": _length_of(updated),  # CLOSE-02 A2-c
            "no_change": False,
        }

    def _workspace_move_file(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        identity = resolve_file(
            self.manager,
            workspace_id,
            context.scope,
            file_id=arguments.get("file_id"),
            path=arguments.get("path"),
        )
        new_rel = ensure_agent_writable_path(self._require(arguments, "new_path"))
        from_path = ensure_agent_writable_path(relative_path_of(identity))
        if new_rel == from_path:
            return {"file": self._entry(identity), "from_path": from_path, "to_path": new_rel, "no_change": True}
        existing = self._find_rel(workspace_id, context.scope, new_rel)
        if existing is not None and existing.file_id != identity.file_id:
            if not arguments.get("confirm_overwrite"):
                raise WorkspaceFailure(
                    WorkspaceErrorCode.APPROVAL_REQUIRED,
                    path=new_rel,
                    file_id=existing.file_id,
                    action="move_overwrite",
                    required=["confirm_overwrite"],
                )
            self.manager.delete_file(workspace_id, existing.file_id, context.scope)
        dir_rel, _sep, new_name = new_rel.rpartition("/")
        parent_id: Optional[str] = None
        if dir_rel:
            parent_id = self.manager.create_directory(workspace_id, context.scope, dir_rel).file_id
        expected = arguments.get("expected_revision")
        moved = identity
        if new_name and new_name != identity.name:
            moved = self.manager.rename_file(
                workspace_id,
                identity.file_id,
                context.scope,
                new_name,
                expected_revision=int(expected) if expected is not None else None,
            )
        if parent_id != identity.parent_id:
            moved = self.manager.move_file(workspace_id, identity.file_id, context.scope, parent_id)
        return {"file": self._entry(moved), "from_path": from_path, "to_path": relative_path_of(moved), "no_change": False}

    def _workspace_delete_file(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        identity = resolve_file(
            self.manager,
            workspace_id,
            context.scope,
            file_id=arguments.get("file_id"),
            path=arguments.get("path"),
        )
        rel_target = ensure_agent_writable_path(relative_path_of(identity))
        if not arguments.get("confirm"):
            from app.core.auth import current_run_approvals, has_user_approval

            grants = current_run_approvals.get() or frozenset()
            server_approved = has_user_approval(
                grants, tool_name="workspace_delete_file", action="delete", target_path=rel_target,
            ) or has_user_approval(
                grants, tool_name="workspace_delete_file", action="delete", target_path=identity.file_id,
            )
            if not server_approved:
                raise WorkspaceFailure(
                    WorkspaceErrorCode.APPROVAL_REQUIRED,
                    path=rel_target,
                    file_id=identity.file_id,
                    kind=identity.kind.value,
                    action="delete",
                    required=["confirm"],
                )
        result = self.manager.delete_file(workspace_id, identity.file_id, context.scope)
        result["path"] = rel_target
        return result

    def _workspace_create_directory(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        path = ensure_agent_writable_path(self._require(arguments, "path"))
        folder = self.manager.create_directory(workspace_id, context.scope, path)
        return {"workspace_id": workspace_id, "folder": self._entry(folder)}

    # -- deprecated v1 aliases ----------------------------------------------------
    def _workspace_search(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        query = self._require(arguments, "query")
        self.manager.ensure_open(workspace_id, context.scope)
        mode = SearchMode(arguments.get("mode") or SearchMode.HYBRID.value)
        response = self.retriever.search(
            workspace_id,
            query,
            mode=mode,
            top_k=int(arguments.get("top_k") or 8),
            file_ids=arguments.get("file_ids"),
        )
        return self._with_coverage(workspace_id, response.model_dump(mode="json"))

    def _workspace_get_context(self, arguments: Dict[str, Any], context: ToolInvocationContext) -> Dict[str, Any]:
        workspace_id = self._require(arguments, "workspace_id")
        query = self._require(arguments, "query")
        self.manager.ensure_open(workspace_id, context.scope)
        requested = arguments.get("token_budget")
        budget = int(requested) if requested else None
        if context.context_budget:
            budget = min(budget or context.context_budget, int(context.context_budget))
        response = self.assembler.build(
            workspace_id,
            query,
            top_k=int(arguments.get("top_k") or 8),
            token_budget=budget,
            file_ids=arguments.get("file_ids"),
            mode=SearchMode(arguments.get("search_mode") or SearchMode.HYBRID.value),
        )
        return response.model_dump(mode="json")

    # -- helpers ------------------------------------------------------------------
    def _with_coverage(self, workspace_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """FIX-11 (AGENTS.md non-blocking policy): while the folder scan or the index is incomplete,
        a search result says so; "no match" then does not cover the unindexed range."""

        try:
            counts = self.manager.store.status_counts(workspace_id)
            scan = self.manager.scan_status(workspace_id)
        except Exception:  # noqa: BLE001 - never fail the search over it, and never drop the caveat silently
            payload["index_coverage"] = {"complete": None, "note": "Index coverage could not be determined: "
                                         "no match does not mean the file or text does not exist."}
            return payload
        pending = sum(counts.get(state, 0) for state in ("PENDING", "INDEXING", "STALE"))
        scanning = scan.get("state") in ("queued", "scanning", "committing", "pending")
        unknown = scan.get("scan_applicable", True) and scan.get("state") == "ready" and scan.get("excluded") is None
        # REV.01 R03: a failed scan and files whose indexing failed also leave the searchable range incomplete
        scan_error = scan.get("state") == "error"
        index_failed = int(counts.get("FAILED", 0) or 0)
        if not pending and not scanning and not scan.get("partial") and not unknown and not scan_error and not index_failed:
            return payload
        payload["index_coverage"] = self._coverage_block(scan, counts, pending, scanning, listing=False)
        return payload

    def _with_listing_coverage(self, workspace_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """CLOSE-03 ADDENDUM 01 F01: a file listing / name search says when it does not cover the whole
        folder (files excluded by quota, unreadable, a truncated or unfinished scan), so a missing name is
        not reported as "does not exist". Index progress alone does not limit a listing."""

        try:
            scan = self.manager.scan_status(workspace_id)
            unknown = scan.get("scan_applicable", True) and scan.get("excluded") is None
            if not scan.get("partial") and not unknown and scan.get("state") not in ("queued", "scanning", "committing", "pending"):
                return payload
            counts = self.manager.store.status_counts(workspace_id)
        except Exception:  # noqa: BLE001 - never fail the listing over it, and never drop the caveat silently
            payload["listing_coverage"] = {"complete": None, "note": "Coverage of this listing could not be determined: "
                                           "do not conclude that a file does not exist."}
            return payload
        payload["listing_coverage"] = self._coverage_block(scan, counts, 0, scan.get("state") != "ready", listing=True)
        return payload

    @staticmethod
    def _coverage_block(scan: Dict[str, Any], counts: Dict[str, int], pending: int, scanning: bool, *, listing: bool):
        finished = scan.get("state") == "ready" and scan.get("excluded") is not None
        excluded = int(scan["excluded"]) if finished else None
        reasons = dict(scan.get("excluded_reasons") or {}) if finished else {}
        if scanning:
            note = ("Indexing is still in progress: results cover only indexed files. Read files directly "
                    "(workspace_read_file by path) for anything not yet indexed. The folder scan is still running, "
                    "so absence here is not proof that a file does not exist.")
        elif excluded:
            why = ", ".join(f"{k} {v}" for k, v in sorted(reasons.items()))
            note = (f"{excluded} file(s) found in the folder were not registered ({why}); they cannot be listed, "
                    "searched or read here. A name that is not found may be one of them: say it was not found "
                    "in the registered/indexed range, not that it does not exist.")
        elif scan.get("state") == "ready" and excluded is None and scan.get("scan_applicable", True):
            note = ("The folder's discovery summary is unknown (no completed scan on record since a restart or "
                    "upgrade): absence here is not proof that a file does not exist.")
        elif scan.get("partial"):
            note = ("The last folder scan was incomplete (depth/entry limit): some files may be missing here. "
                    "Absence here is not proof that a file does not exist.")
        elif scan.get("state") == "error":
            note = ("The last folder scan failed: the registered range may be incomplete. "
                    "Absence here is not proof that a file does not exist.")
        elif counts.get("FAILED"):
            note = (f"{counts.get('FAILED')} registered file(s) could not be indexed: search does not cover them. "
                    "Read them directly by path; no match here does not mean the text does not exist.")
        else:
            note = ("Indexing is still in progress: results cover only indexed files. Read files directly "
                    "(workspace_read_file by path) for anything not yet indexed.")
        return {
            "complete": False,
            "scan_state": scan.get("state"),
            "files_discovered": scan.get("discovered"),
            "files_registered": sum(counts.values()),
            "files_indexed": counts.get("READY", 0) + counts.get("PARTIAL", 0),
            "files_pending_index": pending,
            "files_index_failed": int(counts.get("FAILED", 0) or 0),
            "files_excluded": excluded,
            "excluded_reasons": reasons,
            "discovery_complete": scan.get("discovery_complete") if finished else None,
            "scan_partial": bool(scan.get("partial")),
            "note": note,
        }

    def _find_rel(self, workspace_id: str, scope: ScopeView, rel: str) -> Optional[FileIdentity]:
        for identity in self.manager.list_files(workspace_id, scope, recursive=True):
            if relative_path_of(identity) == rel:
                return identity
        return None

    @staticmethod
    def _entry(identity: FileIdentity) -> Dict[str, Any]:
        return {
            "file_id": identity.file_id,
            "kind": identity.kind.value,
            "name": identity.name,
            "path": identity.path,
            "relative_path": relative_path_of(identity),
            "size_bytes": identity.size_bytes,
            "revision": identity.revision,
            "content_hash": identity.content_hash,
            "index_status": identity.index_status.value if identity.index_status else None,
            "updated_at": identity.updated_at,
            "storage_provider": identity.storage_provider.value,
            "content_origin": identity.content_origin.value,
        }

    @staticmethod
    def _require(arguments: Dict[str, Any], key: str) -> str:
        value = arguments.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} is required")
        return value.strip()


WORKSPACE_TOOL_NAMES: Tuple[str, ...] = READ_TOOLS + WRITE_TOOLS
#: Registry namespace of the workspace agent tools (HF02 FIX-03): ``workspace_<op>`` -> ``workspace.<op>``.
WORKSPACE_TOOL_NAMESPACE = "workspace"
WORKSPACE_TOOL_PREFIX = WORKSPACE_TOOL_NAMESPACE + "_"


def install_workspace_tools(tool_registry: Any) -> List[str]:
    """CP-03 & R2-INT-FIX-03-BE: Register all 11 Workspace Agent Tools with server-side approval enforcement."""
    from app.core.auth import current_execution_scope, current_run_approvals, has_user_approval
    from app.workspace.runtime import get_runtime as _get_workspace_runtime

    from app.workflow.registry import EvidenceContract

    evidence = {
        "workspace_read_file": EvidenceContract(
            kind="workspace_file", rows=("result",), id_field="file_id",
            text_fields=("text",), argument_field="file_id",
            fallback_inputs={"file_id": "id"},
            fallback_options={"include_indexed_text": True, "max_tokens": 256},
        ),
        "workspace_retrieve": EvidenceContract(
            kind="workspace_file", rows=("result", "retrieved", "*"), id_field="file_id",
            text_fields=("excerpt",), argument_field="file_ids",
        ),
        "workspace_search_text": EvidenceContract(
            kind="workspace_file", rows=("result", "matches", "*"), id_field="file_id",
            text_fields=("hits.*.text",), argument_field="file_ids",
        ),
    }
    installed: List[str] = []
    existing_tools = getattr(tool_registry, "_tools", {})
    for spec in TOOL_MANIFEST["tools"]:
        tool_name = spec["name"]
        if tool_name in existing_tools:
            installed.append(tool_name)
            continue

        def _make_handler(tname: str, side_effects: str):
            async def _handler(**kwargs: Any) -> Dict[str, Any]:
                scope = current_execution_scope.get()
                if scope is None or not getattr(scope, "authenticated", False):
                    return {
                        "error": True,
                        "status": "error",
                        "code": "forbidden",
                        "message": "authenticated ExecutionScope is required for workspace tools",
                    }
                rt = _get_workspace_runtime()
                run_approvals = current_run_approvals.get()
                safe_args = dict(kwargs)

                # Beta safety guard: temporarily disable delete & destructive overwrite tools when AGCORE_WORKSPACE_ALLOW_DESTRUCTIVE_TOOLS=false
                import os as _os
                _allow_destructive_raw = _os.environ.get("AGCORE_WORKSPACE_ALLOW_DESTRUCTIVE_TOOLS")
                _allow_destructive = (
                    True
                    if _allow_destructive_raw is None
                    else _allow_destructive_raw.strip().lower() in ("1", "true", "yes")
                )

                if not _allow_destructive:
                    if tname == "workspace_delete_file":
                        return {
                            "error": True,
                            "status": "error",
                            "tool": tname,
                            "code": "destructive_tool_disabled",
                            "message": "workspace_delete_file is temporarily disabled in Beta deployment.",
                        }
                    if tname in {"workspace_create_file", "workspace_create_document", "workspace_update_document"} and (
                        safe_args.get("overwrite") or safe_args.get("confirm_overwrite")
                    ):
                        return {
                            "error": True,
                            "status": "error",
                            "tool": tname,
                            "code": "destructive_tool_disabled",
                            "message": "File overwrite via workspace_create_file is temporarily disabled in Beta deployment.",
                        }
                    if tname == "workspace_move_file" and safe_args.get("confirm_overwrite"):
                        return {
                            "error": True,
                            "status": "error",
                            "tool": tname,
                            "code": "destructive_tool_disabled",
                            "message": "Overwrite via workspace_move_file is temporarily disabled in Beta deployment.",
                        }

                # R2-INT-FIX-03-BE: Never trust LLM-supplied confirm / confirm_overwrite booleans!
                # Strip them first and grant ONLY when verified in server-side AgentRunRequest.approvals.
                if tname == "workspace_delete_file":
                    safe_args["confirm"] = False
                    target_path = safe_args.get("path")
                    if not target_path and safe_args.get("file_id") and safe_args.get("workspace_id"):
                        try:
                            fid_meta = rt.manager.get_file_metadata(safe_args["workspace_id"], safe_args["file_id"], scope)
                            target_path = relative_path_of(fid_meta)
                        except Exception:
                            target_path = safe_args.get("file_id")
                    if has_user_approval(run_approvals, tool_name=tname, action="delete", target_path=target_path):
                        safe_args["confirm"] = True
                elif tname in {"workspace_create_file", "workspace_create_document", "workspace_update_document"}:
                    safe_args["confirm_overwrite"] = False
                    target_path = safe_args.get("output_path") or safe_args.get("path")
                    if has_user_approval(run_approvals, tool_name=tname, action="overwrite", target_path=target_path):
                        safe_args["overwrite"] = True
                        safe_args["confirm_overwrite"] = True
                elif tname == "workspace_move_file":
                    safe_args["confirm_overwrite"] = False
                    target_path = safe_args.get("new_path")
                    if has_user_approval(run_approvals, tool_name=tname, action="move_overwrite", target_path=target_path):
                        safe_args["confirm_overwrite"] = True

                ctx = ToolInvocationContext(scope=scope)
                from app.verification.service import artifact_verification_applies, get_verification_service

                if tname in {"workspace_create_document", "workspace_update_document"}:
                    safe_args, _ = rt.tools._normalize_paths(safe_args, ctx)
                path = str(safe_args.get("path") or "")
                verification = None
                if tname in {"workspace_create_document", "workspace_update_document"}:
                    from app.workspace.artifacts import ArtifactError

                    workspace_id = rt.tools._require(safe_args, "workspace_id")
                    workspace = rt.manager.ensure_open(workspace_id, scope)
                    if workspace.root.read_only or not workspace.root.server_side_path_access:
                        return {"error": True, "code": "workspace_not_writable_on_server", "saved": False}

                    lifecycle = rt.tools._artifacts()
                    overwrite = bool(safe_args.get("overwrite"))
                    confirmed = bool(safe_args.get("confirm_overwrite"))
                    try:
                        if tname == "workspace_create_document":
                            blocks = safe_args.get("blocks")
                            if not isinstance(blocks, list) or not blocks:
                                raise ValueError("blocks must be a non-empty list")
                            staged = await asyncio.to_thread(
                                lifecycle.prepare_create, workspace_id, scope, path=path, blocks=blocks,
                                sheet_name=safe_args.get("sheet_name"), overwrite=overwrite,
                                confirm_overwrite=confirmed,
                            )
                        else:
                            operations = safe_args.get("operations")
                            if not isinstance(operations, list) or not operations:
                                raise ValueError("operations must be a non-empty list")
                            staged = await asyncio.to_thread(
                                lifecycle.prepare_update, workspace_id, scope,
                                file_id=safe_args.get("file_id"), path=safe_args.get("path"),
                                operations=operations, expected_revision=safe_args.get("expected_revision"),
                                output_path=safe_args.get("output_path"), overwrite=overwrite,
                                confirm_overwrite=confirmed,
                            )
                    except (WorkspaceFailure, ArtifactError, ValueError) as exc:
                        context = getattr(getattr(exc, "error", None), "context", None) or {}
                        code = getattr(exc, "code", None) or context.get("reason") or "artifact_stage_failed"
                        return {"error": True, "code": code, "message": str(exc), "saved": False}
                    verification = await get_verification_service().check_candidate(scope, staged[0], staged[2])
                    if verification["verdict"] != "GO":
                        return {"error": True, "code": "artifact_verification_required", "saved": False,
                                "verification": verification}
                    try:
                        saved = await asyncio.to_thread(
                            lifecycle.commit_candidate, workspace_id, scope, staged, verification=verification,
                        )
                    except (WorkspaceFailure, ArtifactError, ValueError) as exc:
                        return {"error": True, "code": "artifact_commit_failed", "message": str(exc), "saved": False,
                                "verification": verification}
                    return {"status": "ok", "result": saved}
                if tname == "workspace_patch_file":
                    started = time.monotonic()
                    try:
                        rt.tools._check_capability(tname, ctx)
                        arguments, path_notes = rt.tools._normalize_paths(safe_args, ctx)
                        workspace_id = rt.tools._require(arguments, "workspace_id")
                        staged = await asyncio.to_thread(rt.tools._prepare_patch, workspace_id, arguments, ctx)
                        identity, original, candidate, *_ = staged
                        target = relative_path_of(identity)
                        if candidate != original and artifact_verification_applies(target):
                            verification = await get_verification_service().check_candidate(
                                scope, target, candidate.encode("utf-8"),
                            )
                            if verification["verdict"] != "GO":
                                return {"error": True, "code": "artifact_verification_required", "saved": False,
                                        "verification": verification}
                        result = await asyncio.to_thread(rt.tools._commit_patch, workspace_id, ctx, staged)
                    except WorkspaceFailure as exc:
                        return {"tool": tname, "status": "error", "error": exc.error.model_dump(mode="json")}
                    except (ValueError, TypeError) as exc:
                        return {"tool": tname, "status": "error",
                                "error": {"code": "invalid_request", "message": str(exc)[:300]}}
                    if verification is not None:
                        result["verification"] = verification
                    if path_notes:
                        result["path_normalized"] = path_notes
                    return {"status": "ok", "tool": tname, "side_effects": side_effects,
                            "duration_ms": int((time.monotonic()-started)*1000), "result": result}

                if tname == "workspace_create_file" and artifact_verification_applies(path):
                    content = safe_args.get("content")
                    if isinstance(content, str):
                        workspace = rt.manager.ensure_open(safe_args["workspace_id"], scope)
                        # Browser-backed writes must return the existing client-write handoff.
                        if workspace.root.server_side_path_access:
                            if workspace.root.read_only:
                                return {"error": True, "code": "workspace_not_writable_on_server", "saved": False}
                            try:
                                cleaned, _ = rt.tools._normalize_paths(safe_args, ctx)
                                rel = validate_relative_path(cleaned["path"])
                            except InvalidRelativePath:
                                return {"error": True, "code": "invalid_path", "saved": False}
                            previous = rt.tools._find_rel(safe_args["workspace_id"], scope, rel)
                            if previous is not None and not safe_args.get("confirm_overwrite"):
                                return {"error": True, "code": "approval_required", "saved": False}
                            ctx.extra["candidate_base_hash"] = previous.content_hash if previous else None
                            verification = await get_verification_service().check_candidate(scope, path, content.encode("utf-8"))
                            if verification["verdict"] != "GO":
                                return {"error": True, "code": "artifact_verification_required", "saved": False,
                                        "verification": verification}

                if tname == "workspace_read_file" and safe_args.get("mode") == "summarize":
                    from app.runtime.adaptive_reading import summarize
                    from app.runtime.task_state import active_task_run

                    state = active_task_run.get()
                    if state is None:
                        return {"error": True, "code": "invalid_request", "message": "Summarize mode requires an active agent run."}
                    ctx.extra["runtime_summary"] = True
                    out = await asyncio.to_thread(rt.tools.invoke, tname, safe_args, ctx)
                    if out.get("status") == "ok":
                        source, objective, start, end = ctx.extra.pop("summary_input")
                        out["result"] = await summarize(state, source, out["result"], objective, start, end)
                elif tname in READ_TOOLS:
                    from app.runtime.task_state import active_task_run

                    state = active_task_run.get()
                    if tname == "workspace_read_file" and state is not None:
                        # Serialize only page sizing and spending. Cancellation leaves the read-only worker
                        # unable to mutate the run budget after the await has been cancelled.
                        ctx.extra["defer_read_budget"] = True
                        async with state.workspace_page_lock:
                            out = await asyncio.to_thread(rt.tools.invoke, tname, safe_args, ctx)
                            _spend_run_read_budget(ctx.extra.get("read_tokens", 0))
                    else:
                        out = await asyncio.to_thread(rt.tools.invoke, tname, safe_args, ctx)
                else:
                    out = rt.tools.invoke(tname, safe_args, ctx)
                if verification is not None and out.get("status") == "ok" and isinstance(out.get("result"), dict):
                    out["result"]["verification"] = verification
                # CP-02 #7: Never report server-side tool success when local_browser requires client_write
                inner = out.get("result") if isinstance(out, dict) else None
                if isinstance(inner, dict) and inner.get("client_write") is not None:
                    return {
                        "error": True,
                        "status": "error",
                        "tool": tname,
                        "code": "provider_mismatch",
                        "message": "local_browser workspace requires client_write completion which is unsupported in server tool runtime",
                        "client_write_required": True,
                        "client_write": inner.get("client_write"),
                    }
                if isinstance(out, dict) and out.get("status") != "ok":
                    err_code = (out.get("error") or {}).get("code") if isinstance(out.get("error"), dict) else None
                    return {"error": True, "code": err_code or out.get("status"), **out}
                return out

            _handler.__name__ = tname
            return _handler

        raw_se = str(spec.get("side_effects") or "none").lower()
        is_destructive = ("delete" in raw_se) or ("irreversible" in raw_se)
        mapped_se = "read" if (tool_name in READ_TOOLS) else ("destructive" if is_destructive else "write")
        handler_fn = _make_handler(tool_name, spec.get("side_effects", "none"))
        ev_obj = evidence.get(tool_name)
        from app.workflow.registry import UnifiedToolSpec

        ev_payload = ev_obj.model_dump() if hasattr(ev_obj, "model_dump") else (dict(ev_obj) if isinstance(ev_obj, dict) else None)
        # WO-B01-S01-HF02 FIX-03: canonical namespace is the functional area. The qualified name is
        # ``workspace.<operation>`` (wire ``workspace_<operation>``); the source stays ``builtin`` and
        # the capability keeps the historical identity ``workspace_<operation>``.
        if not tool_name.startswith(WORKSPACE_TOOL_PREFIX):
            raise ValueError(f"workspace tool outside the workspace_ family: {tool_name}")
        u_spec = UnifiedToolSpec(
            name=tool_name[len(WORKSPACE_TOOL_PREFIX):],
            namespace=WORKSPACE_TOOL_NAMESPACE,
            version="1.0.0",
            description=spec["description"],
            input_schema=spec["input_schema"],
            output_schema={"type": "object"},
            capability=tool_name,
            permission="read" if (tool_name in READ_TOOLS) else "write",
            side_effect=mapped_se,
            timeout_seconds=30.0,
            error_contract={"type": "object", "error_codes": ["tool_error", "tool_timeout", "tool_denied"]},
            approval_required=(mapped_se in ("write", "destructive")),
            source="builtin",
            requires_workspace_context=True,
            context_inputs=("workspace_id",),
            evidence=ev_payload,
        )
        tool_registry.register(u_spec, handler=handler_fn, supersede=True)
        installed.append(tool_name)
    return installed


def file_text_for_measure(runtime: Any, workspace_id: str, file_id: str, scope: Any, *, max_pages: int = 200):
    """CLOSE-02 A2-b: the whole current text of one Workspace file, read the same way workspace.read_file
    reads it (paging with its own cursor), for text.measure. Read-only; bounded by ``max_pages`` reads."""
    adapter = runtime.tools
    identity = resolve_file(adapter.manager, workspace_id, scope, file_id=file_id)
    content = adapter.manager.read_file(workspace_id, identity.file_id, scope)
    parts: List[str] = []
    arguments: Dict[str, Any] = {"mode": "auto"}
    for _ in range(max_pages):
        result = adapter.reader.read(identity=identity, content=content, workspace_id=workspace_id,
                                     arguments=arguments, max_tokens=100_000, sanitize=lambda text: text)
        parts.append(str(result.get("text") or ""))
        cursor = result.get("next_cursor")
        if not result.get("has_more") or not cursor:
            break
        arguments = {"mode": "auto", "cursor": cursor}
    return identity, "".join(parts)
