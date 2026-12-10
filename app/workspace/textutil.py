"""Token estimation and Korean-aware tokenization shared by chunking and keyword search."""
from __future__ import annotations

import re
from typing import Iterable, List, Sequence

_HANGUL = r"\uac00-\ud7a3"
_WORD_RE = re.compile(rf"[0-9A-Za-z{_HANGUL}]+(?:[._-][0-9A-Za-z{_HANGUL}]+)*")
_HANGUL_RUN_RE = re.compile(rf"[{_HANGUL}]+")


def estimate_tokens(text: str) -> int:
    """Approximate token count (Korean ~1.5 chars/token, other ~3.5 chars/token).

    Matches the estimator used by AGTools so chunk budgets stay comparable.
    """

    if not text:
        return 0
    hangul = len(re.findall(rf"[{_HANGUL}]", text))
    other = len(text) - hangul
    return max(1, int(hangul / 1.5 + other / 3.5))


def korean_bigrams(word: str) -> List[str]:
    """Syllable bigrams of a Hangul run so particles/inflections still match."""

    grams: List[str] = []
    for run in _HANGUL_RUN_RE.findall(word):
        if len(run) < 2:
            continue
        for index in range(len(run) - 1):
            grams.append(run[index : index + 2])
    return grams


def search_tokens(text: str, *, max_tokens: int = 20000) -> List[str]:
    """Tokens used for the keyword index: lowercased words plus Korean bigrams."""

    tokens: List[str] = []
    if not text:
        return tokens
    for word in _WORD_RE.findall(text.lower()):
        tokens.append(word)
        if len(tokens) >= max_tokens:
            return tokens
        for gram in korean_bigrams(word):
            tokens.append(gram)
            if len(tokens) >= max_tokens:
                return tokens
    return tokens


def fts_body(text: str, *, max_tokens: int = 20000) -> str:
    """Indexable FTS5 body: de-duplicated token stream (bigram-expanded)."""

    seen: set[str] = set()
    ordered: List[str] = []
    for token in search_tokens(text, max_tokens=max_tokens):
        if token in seen:
            continue
        seen.add(token)
        ordered.append(token)
    return " ".join(ordered)


def fts_query(text: str, *, max_terms: int = 32) -> str:
    """Safe FTS5 OR-query built from query tokens (quoted, no operator injection)."""

    terms: List[str] = []
    seen: set[str] = set()
    for token in search_tokens(text):
        if len(token) < 2 and not re.match(rf"^[{_HANGUL}]$", token):
            continue
        if token in seen:
            continue
        seen.add(token)
        terms.append(token)
        if len(terms) >= max_terms:
            break
    if not terms:
        return ""
    return " OR ".join('"' + term.replace('"', "") + '"' for term in terms)


def query_terms(text: str) -> List[str]:
    """Distinct query words (without bigram expansion) used for coverage scoring."""

    return [word for word in _WORD_RE.findall(text.lower()) if word]


def coverage(text: str, terms: Sequence[str]) -> float:
    if not terms:
        return 0.0
    lowered = text.lower()
    hits = sum(1 for term in terms if term in lowered)
    return hits / len(terms)


def merge_terms(sequence: Iterable[str]) -> List[str]:
    return [term for term in sequence if term]


def excerpt(text: str, query: str, *, max_chars: int = 480) -> str:
    """Query-centred excerpt with the query words kept intact."""

    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    lowered = cleaned.lower()
    position = -1
    for term in query_terms(query):
        found = lowered.find(term)
        if found >= 0 and (position < 0 or found < position):
            position = found
    if position < 0:
        return cleaned[:max_chars].rstrip() + "…"
    start = max(0, position - max_chars // 3)
    end = min(len(cleaned), start + max_chars)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(cleaned) else ""
    return prefix + cleaned[start:end].strip() + suffix


# --- WO-R34 WP-04: evidence coverage (retrieval-stage no-answer decision) ----------------------
_EVIDENCE_STOP = {
    "what", "which", "who", "whom", "whose", "when", "where", "why", "how", "does", "do", "did", "is", "are",
    "was", "were", "the", "a", "an", "of", "in", "on", "for", "to", "and", "or", "with", "by", "from", "at",
    "be", "it", "its", "that", "this", "these", "those", "can", "could", "should", "would", "will", "use",
    "used", "using", "about", "into", "than", "then", "there", "their", "they", "you", "your", "default",
    "무엇", "무엇인가", "무엇인가요", "무엇입니까", "어떤", "어떻게", "어느", "언제", "어디", "왜", "누가", "누구",
    "몇", "얼마", "있는", "있나요", "인가", "인가요", "입니까", "합니까", "하나요", "하는", "되는", "대한", "관련",
    "경우", "때", "것", "수", "등", "및", "또는", "그리고", "기본", "기본값", "기본으로",
}
_KO_SUFFIXES = sorted([
    "에서는", "으로는", "이라는", "에게서", "까지는", "에서도", "으로도", "인가요", "입니까", "이나요", "하나요", "되나요",
    "나요", "에서", "으로", "에게", "까지", "부터", "보다", "처럼", "이란", "라는", "이며", "이고", "에는", "에도",
    "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과", "도", "만", "요",
], key=len, reverse=True)


_EN_SUFFIXES = ("ations", "ation", "ments", "ment", "ings", "ing", "ions", "ion", "ies", "ied", "ly", "ed", "es", "s")


def evidence_terms(text: str) -> List[str]:
    out: List[str] = []
    for word in _WORD_RE.findall(text.lower()):
        if word in _EVIDENCE_STOP:
            continue
        if re.match(rf"^[{_HANGUL}]+$", word):
            for suffix in _KO_SUFFIXES:
                if word.endswith(suffix) and len(word) - len(suffix) >= 2:
                    word = word[: -len(suffix)]
                    break
            if len(word) < 2 or word in _EVIDENCE_STOP:
                continue
        elif len(word) < 3 and not word.isdigit():
            continue
        elif re.match(r"^[a-z]+$", word):
            # light inflection stripping (stem ≥ 4, matched as a substring): "quarterly" ~ "every quarter",
            # "inspection" ~ "inspects" — the Latin-script counterpart of the Korean particle stripping
            for suffix in _EN_SUFFIXES:
                if word.endswith(suffix) and len(word) - len(suffix) >= 4:
                    word = word[: -len(suffix)]
                    break
        if word not in out:
            out.append(word)
    return out


def evidence_coverage(text: str, terms: Sequence[str]) -> float:
    if not terms:
        return 0.0
    lowered = text.lower()
    return sum(1 for term in terms if term in lowered) / len(terms)


# WO-B01-S02 U2.6 PRE-GATE FIX-03: workspace text uses the confirmed attachment encoding contract
# (AGTools ``text_engine.decode_attachment_text``, FIX-03 order). AGCore cannot import across the
# component boundary, so the same order is kept here and pinned by a parity test.
_BINARY_SIGNATURES = (b"%PDF-", b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"\x89PNG\r\n\x1a\n",
                      b"\xff\xd8\xff", b"GIF87a", b"GIF89a")
_ALLOWED_CONTROLS = {"\t", "\n", "\r", "\f"}
MAX_CONTROL_RATIO = 0.01


def decode_text(data: bytes):
    """``(text, encoding)`` or ``(None, reason)`` with reason ``empty`` / ``binary_content`` / ``decode_failed``."""
    if not data:
        return None, "empty"
    if data.startswith(_BINARY_SIGNATURES) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return None, "binary_content"
    text = encoding = None
    for bom, codec, name in ((b"\xef\xbb\xbf", "utf-8", "utf-8-sig"), (b"\xff\xfe", "utf-16-le", "utf-16-le"),
                             (b"\xfe\xff", "utf-16-be", "utf-16-be")):
        if data.startswith(bom):
            try:
                text, encoding = data[len(bom):].decode(codec), name
            except UnicodeDecodeError:
                return None, "decode_failed"
            break
    if text is None:
        if b"\x00" in data:
            return None, "binary_content"
        for codec in ("utf-8", "cp949"):
            try:
                text, encoding = data.decode(codec), codec
                break
            except UnicodeDecodeError:
                continue
    if text is None:
        return None, "decode_failed"
    controls = sum(1 for ch in text if (ord(ch) < 32 or ord(ch) == 127) and ch not in _ALLOWED_CONTROLS)
    if "\x00" in text or (text and controls / len(text) > MAX_CONTROL_RATIO):
        return None, "binary_content"
    return text, encoding
