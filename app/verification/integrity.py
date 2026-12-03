"""WO-R34 WP-06: structural integrity of a staged correction against the original.

A correction is committed only when it keeps what the original had (unless the failing criterion is
about exactly that). Zero model calls: every rule here is deterministic.

| kind | must hold |
|---|---|
| markdown/text | ≥ 90 % of the original's non-empty lines kept; headings ⊇ original; every original table keeps
  its column count and row count; code fences balanced |
| html | element counts of table/tr/img/a not reduced; no new script, inline event handler or external URL |
| docx | ≥ 90 % paragraph text kept; table count and each table's rows×cols not reduced; images kept |
| xlsx | sheet set equal; no formula replaced by a value; ≥ 90 % of non-empty cells unchanged |
| pptx | slide count kept; per-slide text ≥ 90 % kept; images kept |
"""

from __future__ import annotations

import io
import re
from typing import Any, Dict, List, Tuple

KEEP_RATIO = 0.9


def _lines(text: str) -> List[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def kept_ratio(original: List[str], fixed: List[str]) -> float:
    if not original:
        return 1.0
    remaining = set(fixed)
    return sum(1 for item in original if item in remaining) / len(original)


def _md_tables(text: str) -> List[Tuple[int, int]]:
    tables, rows = [], []
    for line in text.splitlines() + [""]:
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            if not re.match(r"^\|[\s:|-]+\|$", stripped):
                rows.append(len(stripped.strip("|").split("|")))
        elif rows:
            tables.append((len(rows), max(rows)))
            rows = []
    return tables


def _check(name: str, ok: bool, detail: str) -> Dict[str, Any]:
    return {"id": name, "status": "pass" if ok else "fail", "detail": detail}


def check_markdown(original: str, fixed: str) -> List[Dict[str, Any]]:
    out = []
    ratio = kept_ratio(_lines(original), _lines(fixed))
    out.append(_check("lines_kept", ratio >= KEEP_RATIO, f"원본 줄 {round(ratio * 100)}% 유지"))
    heads = {h.strip() for h in re.findall(r"^#{1,6}\s+(.+)$", original, re.M)}
    missing = heads - {h.strip() for h in re.findall(r"^#{1,6}\s+(.+)$", fixed, re.M)}
    out.append(_check("headings_kept", not missing, "제목 유지" if not missing else f"사라진 제목: {sorted(missing)[:5]}"))
    before, after = _md_tables(original), _md_tables(fixed)
    shrunk = [i for i, (rows, cols) in enumerate(before)
              if i >= len(after) or after[i][0] < rows or after[i][1] != cols]
    out.append(_check("tables_kept", not shrunk, f"표 {len(before)}개 유지" if not shrunk else f"줄었거나 열이 바뀐 표: {shrunk}"))
    out.append(_check("code_fences_balanced", fixed.count("```") % 2 == 0, "코드 블록 짝 맞음"))
    return out


def check_html(original: str, fixed: str) -> List[Dict[str, Any]]:
    def count(tag: str, text: str) -> int:
        return len(re.findall(rf"<{tag}\b", text, re.I))

    out = []
    reduced = [tag for tag in ("table", "tr", "img", "a") if count(tag, fixed) < count(tag, original)]
    out.append(_check("elements_kept", not reduced, "요소 유지" if not reduced else f"줄어든 요소: {reduced}"))
    new_script = count("script", fixed) > count("script", original)
    handlers = len(re.findall(r"\son[a-z]+\s*=", fixed, re.I)) > len(re.findall(r"\son[a-z]+\s*=", original, re.I))
    urls = set(re.findall(r"(?:src|href)\s*=\s*[\"']?(https?://[^\"'\s>]+)", fixed, re.I)) - \
        set(re.findall(r"(?:src|href)\s*=\s*[\"']?(https?://[^\"'\s>]+)", original, re.I))
    out.append(_check("no_new_active_content", not (new_script or handlers or urls),
                      "새 스크립트·이벤트·외부 URL 없음" if not (new_script or handlers or urls)
                      else f"추가됨: script={new_script} handler={handlers} urls={sorted(urls)[:3]}"))
    text_o = re.sub(r"<[^>]+>", "\n", original)
    text_f = re.sub(r"<[^>]+>", "\n", fixed)
    ratio = kept_ratio(_lines(text_o), _lines(text_f))
    out.append(_check("text_kept", ratio >= KEEP_RATIO, f"원본 텍스트 {round(ratio * 100)}% 유지"))
    return out


def check_docx(original: bytes, fixed: bytes) -> List[Dict[str, Any]]:
    import docx

    a, b = docx.Document(io.BytesIO(original)), docx.Document(io.BytesIO(fixed))
    ratio = kept_ratio([p.text.strip() for p in a.paragraphs if p.text.strip()],
                       [p.text.strip() for p in b.paragraphs if p.text.strip()])
    out = [_check("paragraphs_kept", ratio >= KEEP_RATIO, f"문단 {round(ratio * 100)}% 유지")]
    shapes_a = [(len(t.rows), len(t.columns)) for t in a.tables]
    shapes_b = [(len(t.rows), len(t.columns)) for t in b.tables]
    shrunk = [i for i, (r, c) in enumerate(shapes_a) if i >= len(shapes_b) or shapes_b[i][0] < r or shapes_b[i][1] < c]
    out.append(_check("tables_kept", not shrunk, f"표 {len(shapes_a)}개 유지" if not shrunk else f"줄어든 표: {shrunk}"))
    images = lambda d: sum(1 for rel in d.part.rels.values() if "image" in rel.reltype)  # noqa: E731
    out.append(_check("images_kept", images(b) >= images(a), f"이미지 {images(a)}→{images(b)}"))
    return out


def check_xlsx(original: bytes, fixed: bytes) -> List[Dict[str, Any]]:
    import openpyxl

    a = openpyxl.load_workbook(io.BytesIO(original), data_only=False)
    b = openpyxl.load_workbook(io.BytesIO(fixed), data_only=False)
    out = [_check("sheets_kept", set(a.sheetnames) == set(b.sheetnames), f"시트 {a.sheetnames} → {b.sheetnames}")]
    total = same = formula_lost = 0
    for name in a.sheetnames:
        if name not in b.sheetnames:
            continue
        sb = b[name]
        for row in a[name].iter_rows():
            for cell in row:
                if cell.value is None or cell.value == "":
                    continue
                total += 1
                other = sb[cell.coordinate].value
                if other == cell.value:
                    same += 1
                if isinstance(cell.value, str) and cell.value.startswith("=") and not (isinstance(other, str) and other.startswith("=")):
                    formula_lost += 1
    out.append(_check("no_formula_to_value", formula_lost == 0, f"값으로 바뀐 수식 {formula_lost}개"))
    ratio = same / total if total else 1.0
    out.append(_check("cells_kept", ratio >= KEEP_RATIO, f"비어 있지 않은 셀 {round(ratio * 100)}% 그대로"))
    return out


def check_pptx(original: bytes, fixed: bytes) -> List[Dict[str, Any]]:
    from pptx import Presentation

    a, b = Presentation(io.BytesIO(original)), Presentation(io.BytesIO(fixed))
    out = [_check("slides_kept", len(b.slides) >= len(a.slides), f"슬라이드 {len(a.slides)}→{len(b.slides)}")]

    def texts(slide) -> List[str]:
        return [p.text.strip() for shape in slide.shapes if shape.has_text_frame
                for p in shape.text_frame.paragraphs if p.text.strip()]

    def pictures(prs) -> int:
        return sum(1 for slide in prs.slides for shape in slide.shapes if shape.shape_type == 13)

    low = [i + 1 for i, slide in enumerate(a.slides)
           if i < len(b.slides) and kept_ratio(texts(slide), texts(b.slides[i])) < KEEP_RATIO]
    out.append(_check("slide_text_kept", not low, "슬라이드 텍스트 유지" if not low else f"텍스트가 줄어든 슬라이드: {low}"))
    out.append(_check("images_kept", pictures(b) >= pictures(a), f"이미지 {pictures(a)}→{pictures(b)}"))
    return out


def check(kind: str, original: bytes, fixed: bytes) -> Dict[str, Any]:
    """``{"ok", "checks", "failed"}``; an unreadable staged file fails (never committed unchecked)."""

    try:
        if kind in ("markdown", "text"):
            checks = check_markdown(original.decode("utf-8", "replace"), fixed.decode("utf-8", "replace"))
        elif kind == "html":
            checks = check_html(original.decode("utf-8", "replace"), fixed.decode("utf-8", "replace"))
        elif kind == "docx":
            checks = check_docx(original, fixed)
        elif kind == "xlsx":
            checks = check_xlsx(original, fixed)
        elif kind == "pptx":
            checks = check_pptx(original, fixed)
        else:
            checks = [_check("bytes_present", bool(fixed), "형식별 구조 검사 없음: 내용 존재만 확인")]
    except Exception as exc:  # noqa: BLE001 - a staged file we cannot parse is not committed
        checks = [_check("parse", False, f"수정본을 읽을 수 없습니다: {type(exc).__name__}")]
    failed = [item["id"] for item in checks if item["status"] == "fail"]
    return {"ok": not failed, "checks": checks, "failed": failed}
