"""Keyword, vector and hybrid (RRF) retrieval over workspace chunks."""
from __future__ import annotations

from array import array as float_array
import hashlib
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import (
    ProviderStatus,
    SearchMode,
    SearchResponse,
    SearchResult,
)
from app.workspace.embedding import EmbeddingProvider, EmbeddingUnavailable
from app.workspace.store import WorkspaceStore
from app.workspace.textutil import coverage, evidence_coverage, evidence_terms, excerpt, fts_query, query_terms
from app.workspace import vector_index


_LEGS = None
_LEGS_LOCK = __import__("threading").Lock()


def _legs():
    """Shared small pool for the keyword leg of hybrid searches."""

    global _LEGS
    with _LEGS_LOCK:
        if _LEGS is None:
            from concurrent.futures import ThreadPoolExecutor

            _LEGS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hybrid-kw")
        return _LEGS


class WorkspaceRetriever:
    def __init__(
        self,
        store: WorkspaceStore,
        settings: WorkspaceSettings,
        embedder: Optional[EmbeddingProvider],
    ) -> None:
        self.store = store
        self.settings = settings
        self.embedder = embedder
        self.vector_cache = vector_index.default_cache()
        self.vector_cache.max_bytes = int(getattr(settings, "vector_cache_max_bytes", self.vector_cache.max_bytes))

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _hash_label(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]

    def _file_map(
        self, workspace_id: str, file_ids: Optional[Sequence[str]] = None
    ) -> Dict[str, Dict[str, Any]]:
        rows = self.store.list_files(workspace_id, recursive=True, include_deleted=False)
        mapping = {row["file_id"]: row for row in rows if row["kind"] == "file"}
        if file_ids:
            allowed = set(file_ids)
            mapping = {file_id: row for file_id, row in mapping.items() if file_id in allowed}
        return mapping

    def embedder_available(self) -> bool:
        return bool(self.embedder is not None and getattr(self.embedder, "available", False))

    # ------------------------------------------------------------------ keyword
    def search_keyword(
        self,
        workspace_id: str,
        query: str,
        *,
        top_k: int = 8,
        file_ids: Optional[Sequence[str]] = None,
        mime_types: Optional[Sequence[str]] = None,
        min_score: float = 0.0,
    ) -> List[SearchResult]:
        match = fts_query(query)
        if not match:
            return []
        files = self._file_map(workspace_id, file_ids)
        if not files:
            return []
        if mime_types:
            allowed_mimes = {mime.lower() for mime in mime_types}
            files = {
                file_id: row
                for file_id, row in files.items()
                if (row.get("mime_type") or "").lower() in allowed_mimes
            }
            if not files:
                return []
        rows = self.store.search_keyword(workspace_id, match, max(top_k * 4, 20), list(files))
        if not rows:
            return []
        terms = query_terms(query)
        ev_terms = evidence_terms(query)
        strengths = [max(0.0, -float(row.get("rank") or 0.0)) for row in rows]
        peak = max(strengths) if strengths else 0.0
        scored: List[Tuple[float, Dict[str, Any]]] = []
        for row, strength in zip(rows, strengths):
            cov = coverage(row["content"], terms) if terms else 0.5
            normalized = (strength / peak) if peak > 0 else 0.0
            score = 0.6 * cov + 0.4 * normalized
            if score < min_score:
                continue
            scored.append((score, row))
        scored.sort(key=lambda item: (-item[0], item[1]["chunk_index"]))
        results: List[SearchResult] = []
        for score, row in scored[:top_k]:
            file_row = files.get(row["file_id"]) or {}
            results.append(
                SearchResult(
                    chunk_id=row["chunk_id"],
                    file_id=row["file_id"],
                    file_revision=int(row["file_revision"]),
                    file_name=file_row.get("name") or "",
                    page_number=row.get("page_number"),
                    section=row.get("section"),
                    excerpt=excerpt(row["content"], query),
                    score=round(score, 6),
                    keyword_score=round(score, 6),
                    vector_score=None,
                    matched_by=["keyword"],
                    term_coverage=round(evidence_coverage(row["content"], ev_terms), 4) if ev_terms else None,
                )
            )
        return results

    def _index_key(self) -> str:
        from app.workspace.index_identity import ensure_identity

        return ensure_identity(self.embedder, self.settings, self.store) or \
            f"{self.embedder.model_id}:{self.embedder.dimension}"

    # ------------------------------------------------------------------ vector
    def search_vector(
        self,
        workspace_id: str,
        query: str,
        *,
        top_k: int = 8,
        file_ids: Optional[Sequence[str]] = None,
        mime_types: Optional[Sequence[str]] = None,
        min_score: float = 0.0,
        embedding_query: Optional[str] = None,
    ) -> List[SearchResult]:
        if not self.embedder_available():
            return []
        index_key = self._index_key()
        files = self._file_map(workspace_id, file_ids)
        if mime_types and files:
            allowed_mimes = {mime.lower() for mime in mime_types}
            files = {
                file_id: row
                for file_id, row in files.items()
                if (row.get("mime_type") or "").lower() in allowed_mimes
            }
        if not files:
            return []
        if vector_index.available():
            entry = self.vector_cache.get(self.store, workspace_id, index_key)
            if entry is None:
                return []
            q_vals = [float(v) for v in self.embedder.embed_query(embedding_query or query)]
            if self._index_key() != index_key:
                return []  # identity changed while embedding the query: never compare across fingerprints
            approx = vector_index.top_candidates(entry, q_vals, set(files), max(top_k * 4, 40))
            rows = self.store.vector_rows_by_ids(workspace_id, index_key, [chunk_id for chunk_id, _ in approx])
            candidates: List[Tuple[float, Dict[str, Any]]] = []
            for row in rows:
                similarity = vector_index.exact_cosine(q_vals, row["vector"])
                if similarity is None or row["file_id"] not in files:
                    continue
                score = float(max(0.0, min(1.0, (similarity + 1.0) / 2.0)))
                if score < min_score:
                    continue
                row["_cosine"] = similarity
                candidates.append((score, row))
        else:
            candidates = self._scan_vectors(workspace_id, index_key, embedding_query or query, files, min_score)
        candidates.sort(key=lambda item: -item[0])
        ev_terms = evidence_terms(query)
        results: List[SearchResult] = []
        for score, row in candidates[:top_k]:
            file_row = files.get(row["file_id"]) or {}
            content = row.get("content") or ""
            results.append(
                SearchResult(
                    chunk_id=row["chunk_id"],
                    file_id=row["file_id"],
                    file_revision=int(row["file_revision"]),
                    file_name=file_row.get("name") or "",
                    page_number=row.get("page_number"),
                    section=row.get("section"),
                    excerpt=excerpt(content, query),
                    score=round(score, 6),
                    keyword_score=None,
                    vector_score=round(score, 6),
                    matched_by=["vector"],
                    term_coverage=round(evidence_coverage(content, ev_terms), 4) if ev_terms else None,
                )
            )
        return results

    def _scan_vectors(self, workspace_id, index_key, query, files, min_score):
        """Exact pure-Python scan (R3.3 path), used only when numpy is unavailable."""

        rows = [row for row in self.store.load_vectors(workspace_id, index_key) if row["file_id"] in files]
        if not rows:
            return []
        q_vals = [float(v) for v in self.embedder.embed_query(query)]
        query_norm = math.sqrt(sum(v * v for v in q_vals))
        if query_norm <= 0:
            return []
        q_unit = [v / query_norm for v in q_vals]
        candidates: List[Tuple[float, Dict[str, Any]]] = []
        for row in rows:
            vec = float_array("f")
            vec.frombytes(row["vector"])
            if len(vec) != len(q_unit):
                continue
            norm = math.sqrt(sum(v * v for v in vec))
            if norm <= 0:
                continue
            similarity = sum(a * b for a, b in zip(vec, q_unit)) / norm
            score = float(max(0.0, min(1.0, (similarity + 1.0) / 2.0)))
            if score < min_score:
                continue
            row["_cosine"] = similarity
            candidates.append((score, row))
        return candidates

    # ------------------------------------------------------------------ hybrid
    @staticmethod
    def _rrf_fuse(lists: Sequence[Sequence[SearchResult]], k: int = 60) -> List[SearchResult]:
        fused: Dict[str, Dict[str, Any]] = {}
        for results in lists:
            for position, result in enumerate(results, start=1):
                record = fused.setdefault(
                    result.chunk_id,
                    {
                        "result": result,
                        "score": 0.0,
                        "keyword": result.keyword_score,
                        "vector": result.vector_score,
                        "matched": set(),
                    },
                )
                record["score"] += 1.0 / (k + position)
                if result.keyword_score is not None:
                    record["keyword"] = max(record["keyword"] or 0.0, result.keyword_score)
                if result.vector_score is not None:
                    record["vector"] = max(record["vector"] or 0.0, result.vector_score)
                record["matched"].update(result.matched_by)
        maximum = 2.0 / (k + 1) if lists else 1.0
        fused_results: List[SearchResult] = []
        for record in fused.values():
            base: SearchResult = record["result"]
            fused_results.append(
                base.model_copy(
                    update={
                        "score": round(min(1.0, record["score"] / maximum), 6),
                        "keyword_score": record["keyword"],
                        "vector_score": record["vector"],
                        "matched_by": sorted(record["matched"]),
                    }
                )
            )
        fused_results.sort(key=lambda item: -item.score)
        return fused_results

    def _chunk_positions(self, results: Sequence[SearchResult]) -> Dict[str, int]:
        # WO-R34: only the result chunks' positions are needed (R3.3 read every chunk of every result
        # file, with its text — ~1.8 s per query at 100K chunks on the Pi).
        return self.store.chunk_indexes([result.chunk_id for result in results])

    def _suppress_adjacent(self, results: Sequence[SearchResult], limit: int) -> List[SearchResult]:
        """Keep the best chunk when neighbouring chunks of the same file both match."""

        positions = self._chunk_positions(results)
        kept: List[SearchResult] = []
        kept_positions: set[Tuple[str, int]] = set()
        for result in results:
            index = positions.get(result.chunk_id)
            if index is not None:
                if (result.file_id, index - 1) in kept_positions or (result.file_id, index + 1) in kept_positions:
                    continue
                kept_positions.add((result.file_id, index))
            kept.append(result)
            if len(kept) >= limit:
                break
        return kept

    # ------------------------------------------------------------------ entry point
    def search(
        self,
        workspace_id: str,
        query: str,
        *,
        mode: SearchMode = SearchMode.HYBRID,
        top_k: Optional[int] = None,
        file_ids: Optional[Sequence[str]] = None,
        mime_types: Optional[Sequence[str]] = None,
        min_score: Optional[float] = None,
        allow_degraded: bool = True,
        embedding_query: Optional[str] = None,
    ) -> SearchResponse:
        from app.workspace.manager import WorkspaceFailure
        from app.workspace.contracts import WorkspaceErrorCode

        cleaned = (query or "").strip()
        if not cleaned:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_REQUEST, "empty query")
        limit = max(1, min(int(top_k or self.settings.search_default_top_k), self.settings.search_max_top_k))
        threshold = float(self.settings.search_min_score if min_score is None else min_score)

        requested = SearchMode(mode)
        effective = requested
        degraded = False
        reason: Optional[str] = None
        provider_status = ProviderStatus(keyword="ok", embedding="ok")

        embedding_ready = self.embedder_available()
        if requested in {SearchMode.VECTOR, SearchMode.HYBRID} and not embedding_ready:
            if not allow_degraded:
                raise WorkspaceFailure(
                    WorkspaceErrorCode.EMBEDDING_UNAVAILABLE, "embedding provider unavailable"
                )
            effective = SearchMode.KEYWORD
            degraded = True
            reason = "embedding_unavailable"
            provider_status.embedding = "unavailable"

        keyword_results: List[SearchResult] = []
        vector_results: List[SearchResult] = []
        try:
            keyword_future = None
            if effective in {SearchMode.KEYWORD, SearchMode.HYBRID}:
                keyword_call = lambda: self.search_keyword(  # noqa: E731
                    workspace_id,
                    cleaned,
                    top_k=limit,
                    file_ids=file_ids,
                    mime_types=mime_types,
                    min_score=threshold,
                )
                if effective is SearchMode.HYBRID and embedding_ready:
                    # R34: the two legs are independent reads (SQLite and numpy release the GIL):
                    # hybrid latency is max(keyword, vector), not their sum.
                    keyword_future = _legs().submit(keyword_call)
                else:
                    keyword_results = keyword_call()
            if effective in {SearchMode.VECTOR, SearchMode.HYBRID} and embedding_ready:
                vector_results = self.search_vector(
                    workspace_id,
                    cleaned,
                    top_k=limit,
                    file_ids=file_ids,
                    mime_types=mime_types,
                    min_score=threshold,
                    **({'embedding_query':embedding_query} if embedding_query else {}),
                )
                if effective is SearchMode.HYBRID and not vector_results:
                    index_key = self._index_key()
                    if self.store.count_vectors(workspace_id, index_key) == 0:
                        # U3.2: chunks exist but no vector under the active fingerprint yet -> the
                        # index is (re)building; never fall back to vectors of another fingerprint.
                        building = self.store.count_chunks(workspace_id) > 0
                        unreadable = 0 if building else self.store.count_unreadable_files(workspace_id)
                        if building:
                            provider_status.embedding = "index_building"
                        elif unreadable > 0:
                            provider_status.embedding = "content_unavailable"
                        else:
                            provider_status.embedding = "empty_index"
                        from app.workspace.index_identity import reindex_required
                        if building and reindex_required(self.embedder, self.store, workspace_id):
                            # HF01 WP-04: identity unprovable after a restart; waits for an explicit reindex
                            provider_status.embedding = "reindex_required"
                        effective = SearchMode.KEYWORD
                        degraded = True
                        reason = reason or ("source_bytes_unavailable" if unreadable > 0 else "vector_index_empty")
        except EmbeddingUnavailable:
            if keyword_future is not None:
                keyword_results = keyword_future.result()
                keyword_future = None
            provider_status.embedding = "unavailable"
            if effective in {SearchMode.VECTOR, SearchMode.HYBRID}:
                if not allow_degraded:
                    raise WorkspaceFailure(
                        WorkspaceErrorCode.EMBEDDING_UNAVAILABLE, "embedding provider failed"
                    )
                effective = SearchMode.KEYWORD
                degraded = True
                reason = "embedding_failed"
                vector_results = []

        if keyword_future is not None:
            keyword_results = keyword_future.result()
        semantic_coverage = self._semantic_coverage(workspace_id, embedding_ready, effective)
        if semantic_coverage is not None and semantic_coverage["state"] == "partial":
            # ADDENDUM 01 AD-4: while reindex is required, only vectors under the current key (files
            # first embedded in this process) are searched, fused with keyword results; the old key's
            # vectors are never read (C-3). Said in the response, not hidden.
            provider_status.embedding = "partial_reindex_required"
        if effective is SearchMode.KEYWORD:
            results = keyword_results
        elif effective is SearchMode.VECTOR:
            results = vector_results
        else:
            results = self._rrf_fuse([keyword_results, vector_results], k=self.settings.search_rrf_k)
            results = self._suppress_adjacent(results, limit)
        results = results[:limit]
        semantic = bool(embedding_ready and getattr(self.embedder, "semantic", False) and effective is not SearchMode.KEYWORD)
        if embedding_ready and not getattr(self.embedder, "semantic", False):
            provider_status.embedding = "local_hash"  # lexical hashing, stated (not a semantic model)
        evidence = self._evidence(results, semantic)
        if semantic and self.settings.adaptive_evidence_enabled and not evidence["found"] and not file_ids:
            self._retain_plausible_evidence(results, evidence)
        # Open searches drop unrelated filler when nothing is evidence; a search scoped to files the
        # user explicitly referenced keeps its results (the reference itself is the relevance signal).
        evidence["gated"] = not file_ids
        if not evidence["found"] and not file_ids:
            results = []
        return SearchResponse(
            workspace_id=workspace_id,
            query=cleaned,
            mode_requested=requested,
            mode_effective=effective,
            degraded=degraded,
            degradation_reason=reason,
            provider_status=provider_status,
            total_matches=len(results),
            results=results,
            no_answer=not evidence["found"] and not file_ids,
            evidence=evidence,
            semantic=semantic,
            semantic_coverage=semantic_coverage,
        )

    #: ADDENDUM 01 AD-4: what the user is told while a reindex is pending.
    PARTIAL_SEMANTIC_NOTE = "의미 검색은 일부 파일만 적용 중, 재색인 필요"
    NO_SEMANTIC_NOTE = "의미 검색 대기 중(키워드 검색), 재색인 필요"

    def _semantic_coverage(self, workspace_id: str, embedding_ready: bool, effective: SearchMode) -> Optional[Dict[str, Any]]:
        if not embedding_ready:
            return None
        from app.workspace.index_identity import reindex_required

        if not reindex_required(self.embedder, self.store, workspace_id):
            return None
        key = self._index_key()
        active = self.store.count_vectors(workspace_id, key) if key else 0
        missing = max(0, self.store.count_chunks(workspace_id) - active)
        partial = active > 0 and effective is not SearchMode.KEYWORD
        return {"state": "partial" if partial else "none", "reindex_required": True,
                "active_vectors": active, "missing_vectors": missing,
                "message": self.PARTIAL_SEMANTIC_NOTE if partial else self.NO_SEMANTIC_NOTE}

    def _evidence(self, results: Sequence[SearchResult], semantic: bool) -> Dict[str, Any]:
        """Retrieval-stage evidence decision (WO-R34 WP-04): is anything here actually about the query?"""

        # WO-B01-S03-HF01 WP-02: thresholds come from the retrieval policy bound to the active index
        # (product default unless a calibrated policy binds to it); the policy is reported, not hidden.
        from .retrieval_policy import resolve as resolve_policy
        policy = resolve_policy(getattr(self.embedder, "fingerprint_doc", None) if semantic else None,
                                self.settings, semantic=semantic)
        min_cov, min_sim = policy["min_term_coverage"], policy["min_similarity"]
        best_cov = max((r.term_coverage or 0.0 for r in results), default=0.0)
        best_sim = max(((2.0 * r.vector_score - 1.0) for r in results if r.vector_score is not None), default=None)
        by_terms = best_cov >= min_cov
        by_meaning = bool(semantic and best_sim is not None and best_sim >= min_sim)
        return {"found": bool(results) and (by_terms or by_meaning), "best_term_coverage": round(best_cov, 4),
                "best_similarity": None if best_sim is None else round(best_sim, 4),
                "min_term_coverage": min_cov, "min_similarity": min_sim if semantic else None,
                "basis": "terms" if by_terms else ("meaning" if by_meaning else "none"),
                "policy": {k: policy[k] for k in ("policy_id", "policy_version", "calibration_status", "evidence_ref",
                                                  "candidates")}}

    @staticmethod
    def _retain_plausible_evidence(results: Sequence[SearchResult], evidence: Dict[str, Any]) -> None:
        """Keep a separated semantic leader as tentative context below the normal evidence floor.

        Compare distinct files so a document with overlapping chunks cannot create apparent
        corroboration. This is an admission decision. Sufficiency requires answering the question
        from the text and is left to the grounded synthesis step.
        """
        best_by_file: Dict[str, SearchResult] = {}
        for item in results:
            if item.vector_score is None:
                continue
            existing = best_by_file.get(item.file_id)
            if existing is None or item.vector_score > existing.vector_score:
                best_by_file[item.file_id] = item
        ranked = sorted(best_by_file.values(), key=lambda item: item.vector_score, reverse=True)
        if len(ranked) < 5:
            return
        leader = ranked[0]
        score = round(2 * leader.vector_score - 1, 6)
        runner_gap = round(2 * (leader.vector_score - ranked[1].vector_score), 6)
        background_gap = round(2 * (leader.vector_score - ranked[4].vector_score), 6)
        floor = evidence["min_similarity"]
        separated = score >= floor - 0.08 and background_gap >= 0.018
        outlier = score >= floor - 0.15 and runner_gap >= 0.08
        agreement = score >= floor - 0.12 and background_gap >= 0.025 and len(leader.matched_by) > 1
        if separated or outlier or agreement:
            evidence.update(found=True, basis="adaptive_semantic", tentative=True)
        evidence.update(adaptive_runner_gap=runner_gap, adaptive_background_gap=background_gap,
                        adaptive_decision="retained" if evidence.get("tentative") else "weak_or_ambiguous")
