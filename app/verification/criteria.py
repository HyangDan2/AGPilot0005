"""WO-R33 WP-06: verification criteria, frozen before anything executes.

A criterion has an ``id``, a ``type`` (functional / structural / content / numerical / visual /
accessibility / policy), a ``method`` (``deterministic`` — decided from a file check, or
``vision`` — decided from rendered pages), ``required`` and a ``description``.

Sources, in this order: the artifact type's defaults, the workflow definition's criteria, and
the user's requirements (one criterion per line).  The list is frozen with a checksum when the
run starts; a correction iteration can never change what "done" means.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional

__all__ = ["default_criteria", "freeze_criteria", "VISUAL_WORDS"]

#: deterministic check id (AGTools) -> criterion
_DETERMINISTIC: Dict[str, List[Dict[str, Any]]] = {
    "_all": [
        {"id": "file-opens", "type": "functional", "method": "deterministic", "checks": ["non_empty", "opens"],
         "required": True, "description": "결과물 파일이 비어 있지 않고 정상적으로 열린다"},
    ],
    "pptx": [
        {"id": "slides-present", "type": "structural", "method": "deterministic", "checks": ["slides_present"],
         "required": True, "description": "슬라이드가 1장 이상 있다"},
        {"id": "shapes-within-slide", "type": "structural", "method": "deterministic", "checks": ["shapes_within_slide"],
         "required": True, "description": "모든 도형이 슬라이드 영역 안에 있다"},
        {"id": "no-visual-overflow", "type": "visual", "method": "vision", "required": True,
         "description": "텍스트·표·이미지가 잘리거나 서로 겹치거나 슬라이드 밖으로 넘치지 않는다"},
    ],
    "docx": [
        {"id": "has-content", "type": "structural", "method": "deterministic", "checks": ["has_text"],
         "required": True, "description": "본문 텍스트나 표가 있다"},
        {"id": "page-layout-clean", "type": "visual", "method": "vision", "required": True,
         "description": "표와 텍스트가 페이지 경계에서 잘리거나 서로 겹치지 않는다 (내용이 짧아 남는 여백은 문제가 아님)"},
    ],
    "xlsx": [
        {"id": "no-formula-errors", "type": "numerical", "method": "deterministic", "checks": ["no_formula_errors"],
         "required": True, "description": "수식 오류(#REF!, #DIV/0! 등) 셀이 없다"},
        {"id": "cells-readable", "type": "visual", "method": "vision", "required": False,
         "description": "열 너비가 부족해 ####로 보이거나 잘린 셀이 없다"},
    ],
    "pdf": [
        {"id": "pages-present", "type": "structural", "method": "deterministic", "checks": ["pages_present"],
         "required": True, "description": "페이지가 1쪽 이상 있다"},
        {"id": "pages-legible", "type": "visual", "method": "vision", "required": True,
         "description": "내용이 전혀 없는 빈 페이지, 깨진 글자, 잘린 표가 없다 (내용이 짧아 남는 여백은 문제가 아님)"},
    ],
    "markdown": [
        {"id": "text-decodes", "type": "structural", "method": "deterministic", "checks": ["utf8_text"],
         "required": True, "description": "UTF-8 텍스트로 읽힌다"},
        {"id": "rendered-structure", "type": "visual", "method": "vision", "required": False,
         "description": "제목·목록·표가 렌더링된 페이지에서 올바른 구조로 보인다"},
    ],
    "html": [
        {"id": "text-decodes", "type": "structural", "method": "deterministic", "checks": ["utf8_text"],
         "required": True, "description": "UTF-8 텍스트로 읽힌다"},
        {"id": "page-renders", "type": "visual", "method": "vision", "required": True,
         "description": "내용이 표시되고, 텍스트가 상자 밖으로 넘치거나 다른 요소와 겹치지 않는다"},
    ],
    "image": [
        {"id": "image-decodes", "type": "structural", "method": "deterministic", "checks": ["image_decodes"],
         "required": True, "description": "이미지가 정상적으로 열린다"},
    ],
}
_DETERMINISTIC["text"] = _DETERMINISTIC["markdown"]

VISUAL_WORDS = re.compile(r"(레이아웃|잘리|잘림|겹치|겹침|넘치|넘침|정렬|색|폰트|글꼴|여백|보이|시각|디자인|배치|"
                          r"layout|overflow|overlap|clip|align|colou?r|font|visual|look)", re.I)


def default_criteria(kind: str) -> List[Dict[str, Any]]:
    return [dict(item) for item in _DETERMINISTIC["_all"] + _DETERMINISTIC.get(kind, [])]


def _from_requirements(text: str) -> List[Dict[str, Any]]:
    out = []
    lines = [line.strip(" -*•\t") for line in re.split(r"[\n;]+", text or "")]
    for index, line in enumerate([line for line in lines if len(line) >= 4][:10], start=1):
        out.append({"id": f"user-{index}", "type": "visual" if VISUAL_WORDS.search(line) else "content",
                    "method": "vision", "required": True, "description": line[:300], "source": "user"})
    return out


def freeze_criteria(kind: str, *, requirements: str = "", definition: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    criteria = [{**item, "source": "default"} for item in default_criteria(kind)]
    for item in ((definition or {}).get("criteria") or []):
        if isinstance(item, Mapping) and item.get("id") and item.get("description"):
            criteria.append({"id": f"wf-{item['id']}", "type": str(item.get("type") or "content"),
                             "method": "vision" if item.get("type") in ("visual", "content", "accessibility") else "deterministic",
                             "checks": list(item.get("checks") or []) or ["non_empty", "opens"],
                             "required": bool(item.get("required", True)),
                             "description": str(item["description"])[:300], "source": "workflow"})
    criteria += _from_requirements(requirements)
    seen, unique = set(), []
    for item in criteria:
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        unique.append(item)
    digest = hashlib.sha256(json.dumps(unique, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return {"criteria": unique, "checksum": f"sha256:{digest}", "kind": kind}
