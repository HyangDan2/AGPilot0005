"""CLOSE-02 A2: a deterministic length measurement, so a length claim ("1000자") comes from a tool, not an estimate.

"글자" (a character) is a user-perceived character after NFC normalisation: a Hangul syllable, a letter with
its combining marks, an emoji with its modifiers/ZWJ sequence, or a flag pair each count once. Both counts
(with and without whitespace) are returned with their unit, next to lines, words and UTF-8 bytes.
"""
from __future__ import annotations

import unicodedata
from typing import Any, Dict, Optional

UNIT = "nfc_grapheme"
MAX_TEXT_CHARS = 2_000_000

_ZWJ = "‍"


def _extends(ch: str) -> bool:
    """A code point that attaches to the previous one instead of starting a new character."""
    if ch == _ZWJ or "︀" <= ch <= "️" or "\U0001f3fb" <= ch <= "\U0001f3ff" or "\U000e0020" <= ch <= "\U000e007f":
        return True
    if unicodedata.category(ch) in ("Mn", "Me", "Mc"):
        return True
    # conjoining Hangul jamo left after NFC (no precomposed syllable exists for them) stay one character
    return "ᅠ" <= ch <= "ᇿ" or "ힰ" <= ch <= "퟿"


def _is_regional(ch: str) -> bool:
    return "\U0001f1e6" <= ch <= "\U0001f1ff"


def graphemes(text: str):
    """Yield user-perceived characters of ``text`` (already NFC)."""
    current = ""
    previous_zwj = False
    regional_open = False
    for ch in text:
        if not current:
            current, regional_open, previous_zwj = ch, _is_regional(ch), False
            continue
        if _extends(ch):
            current += ch
            previous_zwj = ch == _ZWJ
            continue
        if previous_zwj:  # emoji ZWJ sequence: the next pictograph joins the same character
            current += ch
            previous_zwj = False
            continue
        if regional_open and _is_regional(ch):  # a flag is two regional indicators
            current += ch
            regional_open = False
            continue
        yield current
        current, regional_open, previous_zwj = ch, _is_regional(ch), False
    if current:
        yield current


def measure_text(text: str) -> Dict[str, Any]:
    nfc = unicodedata.normalize("NFC", text or "")
    chars = list(graphemes(nfc))
    without = [g for g in chars if not g.isspace()]
    return {
        "unit": UNIT,
        "normalization": "NFC",
        "chars_with_spaces": len(chars),
        "chars_without_spaces": len(without),
        "lines": (nfc.count("\n") + 1) if nfc else 0,
        "words": len(nfc.split()),
        "utf8_bytes": len(nfc.encode("utf-8")),
        "definition": "글자 = NFC 정규화 후 사용자가 보는 한 글자(한글 음절·이모지·결합 문자 포함 1자). "
                      "chars_with_spaces는 공백·줄바꿈 포함, chars_without_spaces는 제외.",
    }


async def text_measure(text: Optional[str] = None, workspace_id: Optional[str] = None,
                       file_id: Optional[str] = None) -> Dict[str, Any]:
    """Measure ``text``, or the current text of one Workspace file (read-only)."""
    if text is not None and file_id:
        return {"error": True, "code": "invalid_arguments", "message": "give either text or file_id, not both"}
    if text is not None:
        if len(text) > MAX_TEXT_CHARS:
            return {"error": True, "code": "invalid_arguments", "message": "text is too long to measure here"}
        return {"source": "text", **measure_text(text)}
    if not (workspace_id and file_id):
        return {"error": True, "code": "invalid_arguments", "message": "text, or workspace_id and file_id, is required"}
    from app.core.auth import current_execution_scope
    from app.workspace.runtime import get_runtime
    from app.workspace.tools import file_text_for_measure

    scope = current_execution_scope.get()
    if scope is None:
        return {"error": True, "code": "access_denied", "message": "no caller scope"}
    try:
        identity, body = file_text_for_measure(get_runtime(), workspace_id, file_id, scope)
    except Exception as exc:  # noqa: BLE001 - a canonical workspace error, never a raw exception
        code = getattr(getattr(exc, "error", None), "code", None)
        return {"error": True, "code": getattr(code, "value", None) or "file_not_readable",
                "message": "the file text could not be read"}
    return {"source": "workspace_file", "file_id": identity.file_id, "name": identity.name,
            "revision": identity.revision, **measure_text(body)}
