"""Select query-specific passages from an already retrieved and authorized candidate pool."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from app.workspace.contracts import SearchResult
from app.workspace.textutil import estimate_tokens, evidence_coverage, evidence_terms

_SENTENCE = re.compile(r"(?<=[.!?。])\s+|\n+")
_FACETS = re.compile(r"\b(?:and what|and where|and when|and which|and who|and how|and whether)\b|[?？;]|(?:그리고|및)\s+", re.I)
_MULTIPART = re.compile(r"\b(?:both|respectively|compare|which .{1,80} and (?:what|where|when)|when and where|time and place)\b|각각|비교|몇\s*시에.*어디|어느.*무슨", re.I)


@dataclass(frozen=True)
class Passage:
    result: SearchResult
    chunk: dict[str, Any]
    text: str
    relevance: float
    terms: frozenset[str]
    facets: frozenset[int]


def query_facets(query: str) -> list[list[str]]:
    return [terms for part in _FACETS.split(query) if (terms := evidence_terms(part))]


def _best_window(text: str, terms: list[str], budget: int) -> str:
    if estimate_tokens(text) <= budget:
        return text
    parts = [line.strip() for line in _SENTENCE.split(text) if line.strip()]
    ranked = []
    for index, part in enumerate(parts):
        if estimate_tokens(part) > budget:
            continue
        window = part
        ranked.append((evidence_coverage(window, terms), -estimate_tokens(window), -index, window))
        for end in range(index + 1, min(index + 4, len(parts))):
            candidate = window + " " + parts[end]
            if estimate_tokens(candidate) > budget:
                break
            window = candidate
            ranked.append((evidence_coverage(window, terms), -estimate_tokens(window), -index, window))
    if not ranked:
        return ""
    coverage, _, _, window = max(ranked)
    # Without a local match, an arbitrary slice of a long cross-language chunk may omit its answer.
    return window if coverage else ""


def select_passages(query: str, candidates: list[tuple[SearchResult, dict[str, Any], str]], *,
                    semantic: bool, budget: int, adaptive: bool = False) -> list[Passage]:
    """Stable MMR-like selection with distinct facet support and limited corroboration."""
    facets = query_facets(query)
    terms = list(dict.fromkeys(term for facet in facets for term in facet))
    pool = []
    for result, chunk, text in candidates:
        excerpt = _best_window(text, terms, max(72, min(580, budget - 85)))
        if not excerpt:
            continue
        lexical = evidence_coverage(excerpt, terms)
        semantic_score = (2 * result.vector_score - 1) if semantic and result.vector_score is not None else 0.0
        score = (0.74 * semantic_score + 0.18 * lexical + 0.08 * result.score) if semantic else (0.7 * lexical + 0.3 * result.score)
        matches = frozenset(i for i, facet in enumerate(facets) if evidence_coverage(excerpt, facet) >= 0.45)
        pool.append(Passage(result, chunk, excerpt, score, frozenset(evidence_terms(excerpt)), matches))

    selected = []
    covered: set[int] = set()
    multipart = len(facets) > 1 or bool(_MULTIPART.search(query))
    limit = 6 if multipart else 5
    best = max((item.relevance for item in pool), default=0.0)
    # A relative cutoff can favor a near-topic distractor on cross-language queries. Keep a
    # small competing set unless the leading passage directly covers most of the question.
    leader = max(pool, key=lambda item: item.relevance, default=None)
    direct = leader and evidence_coverage(leader.text, terms) >= 0.6
    minimum = 2 if direct and not multipart else 4
    if adaptive and leader and not multipart and direct and len(leader.result.matched_by) > 1:
        rivals = [p.relevance for p in pool if p.result.file_id != leader.result.file_id]
        if not rivals or leader.relevance - max(rivals) >= 0.16:
            minimum, limit = 1, 2
    if adaptive and multipart:
        limit = min(8, max(limit, 2 * len(facets)))
    while pool and len(selected) < limit:
        def utility(item):
            # Identical-topic duplicates are less valuable than a source with another facet.
            overlap = max((len(item.terms & prior.terms) / max(1, len(item.terms | prior.terms))
                           for prior in selected), default=0.0)
            diversity = 0.06 if adaptive and multipart and all(p.result.file_id != item.result.file_id for p in selected) else 0.0
            return item.relevance + 0.11 * len(item.facets - covered) - 0.16 * overlap + diversity

        item = max(pool, key=utility)
        pool.remove(item)
        if len(selected) >= minimum and item.relevance < best - 0.14 and not (item.facets - covered):
            continue
        if any(item.terms == previous.terms for previous in selected):
            continue
        selected.append(item)
        covered.update(item.facets)
    return selected
