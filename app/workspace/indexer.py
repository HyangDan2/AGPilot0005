"""Document indexing: queue, lifecycle states, revision guards and recovery."""
from __future__ import annotations

import array as _array
import hashlib
import math as _math
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from app.workspace.chunking import SourceChunk
from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import (
    EmbedderStatus,
    IndexJob,
    IndexState,
    IndexCoverage,
    IndexSummary,
    SearchMode,
)
from app.workspace.ingest import CompositeIngestor, ExtractionError, ParserUnavailable
from app.workspace.manager import WorkspaceFailure, WorkspaceManager
from app.workspace.textutil import estimate_tokens, fts_body

_RETRYABLE_CODES = {"parser_unavailable", "parser_timeout", "parser_failed", "internal_error", "storage_unavailable"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _chunk_id(file_id: str, revision: int, index: int, content_hash: str) -> str:
    digest = hashlib.sha256(f"{file_id}|{revision}|{index}|{content_hash}".encode("utf-8")).hexdigest()
    return f"wc_{digest[:12]}"


def _citation_id(workspace_id: str, file_id: str, revision: int, chunk_id: str) -> str:
    digest = hashlib.sha256(f"{workspace_id}|{file_id}|{revision}|{chunk_id}".encode("utf-8")).hexdigest()
    return f"cit_{digest[:12]}"


class WorkspaceIndexer:
    def __init__(
        self,
        manager: WorkspaceManager,
        settings: WorkspaceSettings,
        ingestor: CompositeIngestor,
        *,
        embedder: Optional[Any] = None,
        clock: Callable[[], str] = _now,
    ) -> None:
        self.manager = manager
        self.store = manager.store
        self.storage = manager.storage
        self.settings = settings
        self.embedding_stats = {"embedded": 0, "reused": 0}
        self.ingestor = ingestor
        self.embedder = embedder
        self.clock = clock
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None
        manager.add_file_listener(self._on_file_changed)

    # ------------------------------------------------------------------ queue
    def _on_file_changed(self, workspace_id: str, record: Optional[Dict[str, Any]]) -> None:
        if not record or record.get("kind") != "file":
            return
        try:
            self.enqueue(
                workspace_id,
                record["file_id"],
                int(record["revision"]),
                content_hash=record.get("content_hash"),
            )
        except Exception:
            # Reconciliation will pick the file up on the next run.
            pass

    def enqueue(
        self,
        workspace_id: str,
        file_id: str,
        revision: int,
        *,
        content_hash: Optional[str] = None,
        force: bool = False,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not force and self.store.count_jobs("PENDING") >= self.settings.index_max_pending:
                return None
            record = {
                "job_id": "wj_" + hashlib.sha256(
                    f"{file_id}|{revision}|{self.clock()}".encode("utf-8")
                ).hexdigest()[:12],
                "workspace_id": workspace_id,
                "file_id": file_id,
                "file_revision": int(revision),
                "state": IndexState.PENDING.value,
                "attempts": 0,
                "max_attempts": int(self.settings.index_max_attempts),
                "error_code": None,
                "error_detail": None,
                "content_hash": content_hash,
                "force": 1 if force else 0,
                "created_at": self.clock(),
                "started_at": None,
                "finished_at": None,
            }
            job = self.store.create_index_job(record)
            if job["state"] == IndexState.PENDING.value:
                self._mark_status(job, IndexState.PENDING, at=self.clock())
            return job

    def reconcile(self, workspace_id: Optional[str] = None, limit: int = 25) -> int:
        """Create jobs for files awaiting indexing without an active job."""

        created = 0
        for record in self.store.files_awaiting_index(workspace_id, limit=limit):
            if self.store.count_jobs("PENDING") >= self.settings.index_max_pending:
                break
            self.enqueue(
                record["workspace_id"],
                record["file_id"],
                int(record["revision"]),
                content_hash=record.get("content_hash"),
            )
            created += 1
        return created

    # ------------------------------------------------------------------ processing
    def run_pending(self, limit: int = 10, workspace_id: Optional[str] = None) -> int:
        """Drain up to `limit` jobs synchronously (tests, CLI and the preview worker)."""

        self.reconcile(workspace_id)
        processed = 0
        while processed < max(1, limit):
            job = self.store.claim_next_job(self.clock())
            if job is None:
                break
            # The queue is process-wide; a claimed job is always processed so no job is lost.
            self._process(job)
            processed += 1
        return processed

    def process_job(self, job: Dict[str, Any]) -> None:
        self._process(job)

    def _mark_status(
        self, job: Dict[str, Any], state: IndexState, *, at: str, error: Optional[str] = None
    ) -> bool:
        return self.store.mark_index_status(
            job["workspace_id"], job["file_id"], state.value, at=at,
            error=error, expected_revision=int(job["file_revision"]),
            active_job_id=job["job_id"] if state is IndexState.INDEXING else None,
        )

    def _fail(
        self,
        job: Dict[str, Any],
        code: str,
        detail: str,
        *,
        retryable: bool,
    ) -> None:
        attempts = int(job.get("attempts") or 0)
        max_attempts = int(job.get("max_attempts") or self.settings.index_max_attempts)
        at = self.clock()
        if retryable and attempts < max_attempts:
            if self.store.requeue_job(job["job_id"], at, error_code=code):
                self._mark_status(job, IndexState.PENDING, error=code, at=at)
            return
        if self.store.finish_job(job["job_id"], IndexState.FAILED.value, at=at, error_code=code, error_detail=detail):
            if self._mark_status(job, IndexState.FAILED, error=code, at=at):
                self.manager._emit(job["workspace_id"], job["file_id"], "index.status_changed", int(job["file_revision"]), {"state": "FAILED", "code": code})

    def _process(self, job: Dict[str, Any]) -> None:
        workspace_id = job["workspace_id"]
        file_id = job["file_id"]
        revision = int(job["file_revision"])
        at = self.clock()

        file_record = self.store.get_file(workspace_id, file_id, include_deleted=True)
        if file_record is None or file_record.get("deleted_at"):
            self.store.finish_job(job["job_id"], IndexState.CANCELLED.value, at=at, error_code="file_deleted")
            return
        if int(file_record["revision"]) != revision:
            self.store.finish_job(job["job_id"], IndexState.CANCELLED.value, at=at, error_code="stale_revision")
            return

        # Content-hash dedup: identical revision already indexed.
        existing_chunks = self.store.count_chunks_for_file(file_id, revision)
        if (
            0 < existing_chunks < self.settings.index_max_chunks_per_file
            and file_record.get("index_status") == IndexState.READY.value
            and not int(job.get("force") or 0)
            and file_record.get("content_hash")
            and file_record.get("content_hash") == job.get("content_hash", file_record.get("content_hash"))
        ):
            self.store.finish_index(job["job_id"], IndexState.READY.value, at=at,
                                    error_code=file_record.get("index_error"), error_detail=None)
            return

        if not self._mark_status(job, IndexState.INDEXING, at=at):
            self.store.finish_job(job["job_id"], IndexState.CANCELLED.value, at=at, error_code="stale_revision")
            return
        self.manager._emit(workspace_id, file_id, "index.status_changed", revision, {"state": "INDEXING"})

        try:
            workspace = self.store.get_workspace(workspace_id)
            tenant_id = workspace["tenant_id"] if workspace else ""
            if not workspace:
                raise ExtractionError("storage_unavailable", "workspace row missing")
            # Zero-copy files are read from the workspace root; the returned hash is the actual
            # content hash, so a file changed under us cancels this job instead of indexing stale bytes.
            try:
                data, actual_hash = self.manager.read_revision_bytes(workspace, file_record, revision)
            except WorkspaceFailure as exc:
                if (exc.error.context or {}).get("client_read_required"):
                    # WP-06: a browser-folder file the browser never sent. Nothing on the server
                    # can read it, so it is not an index failure to retry.
                    raise ExtractionError("content_not_captured", exc.error.message) from exc
                raise ExtractionError("storage_unavailable", exc.error.message or exc.error.code.value) from exc
            except Exception as exc:  # unreadable root/file
                raise ExtractionError("storage_unavailable", str(exc)) from exc
            expected_hash = None
            revision_row = self.store.get_revision(file_id, revision)
            if revision_row is not None:
                expected_hash = revision_row.get("content_hash")
            if expected_hash and actual_hash and expected_hash != actual_hash:
                stale_at = self.clock()
                if self.store.finish_job(job["job_id"], IndexState.CANCELLED.value, at=stale_at, error_code="stale_revision"):
                    self._mark_status(job, IndexState.STALE, error="stale_revision", at=stale_at)
                return

            ingestor = self.ingestor.for_scope(tenant_id, workspace["owner_id"])
            result = ingestor.extract(file_record["name"], file_record.get("mime_type"), data)

            chunk_rows = self._build_chunk_rows(
                workspace_id=workspace_id,
                file_id=file_id,
                revision=revision,
                chunks=result.chunks,
                parser_version=result.parser_version,
                chunking_version=result.chunking_version,
            )
            reusable = self._reusable_vectors(workspace_id, chunk_rows)  # before the old chunks are replaced
            written = self.store.replace_chunks_if_current(
                workspace_id, file_id, revision, chunk_rows, active_job_id=job["job_id"],
            )
            if not written:
                self.store.finish_job(job["job_id"], IndexState.CANCELLED.value, at=self.clock(), error_code="stale_revision")
                return

            embedding_error: Optional[str] = None
            if self.embedder is not None:
                embedding_error = self._embed_chunks(workspace_id, file_id, revision, chunk_rows, reusable)

            coverage = IndexCoverage(indexed_chunks=len(chunk_rows), extracted_chunks=len(result.chunks))
            partial = coverage.indexed_chunks < coverage.extracted_chunks
            state = IndexState.PARTIAL if partial else IndexState.READY
            if not self.store.finish_index(
                job["job_id"], state.value, at=self.clock(),
                error_code="chunk_limit" if partial else embedding_error,
                error_detail=coverage.model_dump_json(),
            ):
                return
            self.manager._emit(
                workspace_id, file_id, "index.status_changed", revision,
                {"state": state.value, "chunks": coverage.indexed_chunks,
                 "coverage": coverage.model_dump(), "embedding_error": embedding_error},
            )
        except ExtractionError as exc:
            from app.workspace.capabilities import NOT_APPLICABLE_CODES

            if exc.code in NOT_APPLICABLE_CODES:
                # The file is fine; it just has no text to index (WO-R3.1 WO-01). Not FAILED.
                skipped_at = self.clock()
                if self.store.finish_job(job["job_id"], IndexState.SKIPPED.value, at=skipped_at, error_code=exc.code, error_detail=exc.detail):
                    if self._mark_status(job, IndexState.SKIPPED, error=exc.code, at=skipped_at):
                        self.manager._emit(workspace_id, file_id, "index.status_changed", revision, {"state": "SKIPPED", "code": exc.code})
                return
            detail = exc.detail or exc.code
            if getattr(exc, "reason", None):
                detail = f"{exc.reason}: {detail}"[:500]
            retryable = exc.retryable if getattr(exc, "retryable", None) is not None else exc.code in _RETRYABLE_CODES
            self._fail(job, exc.code, detail, retryable=retryable)
        except Exception as exc:  # pragma: no cover - defensive
            self._fail(job, "internal_error", str(exc)[:500], retryable=True)

    def _build_chunk_rows(
        self,
        *,
        workspace_id: str,
        file_id: str,
        revision: int,
        chunks: List[SourceChunk],
        parser_version: str,
        chunking_version: str,
    ) -> List[Dict[str, Any]]:
        now = self.clock()
        limited = chunks[: self.settings.index_max_chunks_per_file]
        rows: List[Dict[str, Any]] = []
        for index, chunk in enumerate(limited):
            content = chunk.content
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            chunk_id = _chunk_id(file_id, revision, index, digest)
            rows.append(
                {
                    "chunk_id": chunk_id,
                    "citation_id": _citation_id(workspace_id, file_id, revision, chunk_id),
                    "workspace_id": workspace_id,
                    "file_id": file_id,
                    "file_revision": revision,
                    "chunk_index": index,
                    "content": content,
                    "content_hash": "sha256:" + digest,
                    "token_count": int(chunk.token_count or estimate_tokens(content)),
                    "page_number": chunk.page_number,
                    "section": chunk.section,
                    "offset_start": int(chunk.offset_start),
                    "offset_end": int(chunk.offset_end),
                    "parser_version": parser_version,
                    "chunking_version": chunking_version,
                    "created_at": now,
                    "fts_body": fts_body(content),
                }
            )
        return rows

    def _reusable_vectors(self, workspace_id: str, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        embedder = self.embedder
        if embedder is None or not getattr(embedder, "available", False) or not hasattr(self.store, "vectors_for_hashes"):
            return {}
        index_key = getattr(embedder, "index_key", None)
        if not index_key:
            return {}
        try:
            return {"index_key": index_key, "vectors": self.store.vectors_for_hashes(workspace_id, index_key, [row["content_hash"] for row in rows])}
        except Exception:  # reuse is an optimisation; never fail indexing for it
            return {}

    def _embed_chunks(
        self, workspace_id: str, file_id: str, revision: int, rows: List[Dict[str, Any]],
        reusable: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        embedder = self.embedder
        if embedder is None:
            return None
        if not getattr(embedder, "available", False):
            return "embedding_unavailable"
        try:
            reuse = (reusable or {}).get("vectors") or {}
            if reuse and (reusable or {}).get("index_key") != getattr(embedder, "index_key", None):
                reuse = {}
            # WO-R34: chunks whose exact text was already embedded under this index key are reused
            missing = [i for i, row in enumerate(rows) if row["content_hash"] not in reuse]
            texts = [rows[i]["content"] for i in missing]
            fresh: List[List[float]] = []
            batch_size = max(1, int(getattr(embedder, "batch_size", 32)))
            for start in range(0, len(texts), batch_size):
                fresh.extend(embedder.embed_documents(texts[start : start + batch_size]))
            if len(fresh) != len(missing):
                return "embedding_dimension_mismatch"
            self.embedding_stats["embedded"] += len(missing)
            self.embedding_stats["reused"] += len(rows) - len(missing)
            vectors: List[List[float]] = [None] * len(rows)  # type: ignore[list-item]
            for i, vector in zip(missing, fresh):
                vectors[i] = vector
            for i, row in enumerate(rows):
                if vectors[i] is None:
                    _dim, blob = reuse[row["content_hash"]]
                    restored = _array.array("f")
                    restored.frombytes(blob)
                    vectors[i] = list(restored)
            # A provider may learn its dimension from the first response (the Gateway reports it),
            # so the index key and dimension are taken after embedding rather than before.
            index_key = getattr(embedder, "index_key", None) or f"{embedder.model_id}:{embedder.dimension}"
            dim = int(getattr(embedder, "dimension", 0) or 0)
            if len(vectors) != len(rows):
                return "embedding_dimension_mismatch"
            prepared = []
            for row, vector in zip(rows, vectors):
                vals = [float(v) for v in vector]
                if not dim:
                    dim = len(vals)
                if len(vals) != dim:
                    return "embedding_dimension_mismatch"
                norm = _math.sqrt(sum(v * v for v in vals))
                if norm > 0:
                    vals = [v / norm for v in vals]
                buf = _array.array("f", vals).tobytes()
                prepared.append((row["chunk_id"], workspace_id, index_key, dim, buf))
            self.store.upsert_vectors_if_current(file_id, revision, prepared)
            if hasattr(self.store, "remember_embeddings"):
                by_id = {row["chunk_id"]: row["content_hash"] for row in rows}
                self.store.remember_embeddings(workspace_id, index_key, [(by_id[cid], d, blob) for cid, _w, _k, d, blob in prepared if cid in by_id])
            return None
        except Exception:
            return "embedding_failed"

    # ------------------------------------------------------------------ public API
    def reindex(self, workspace_id: str, scope: Any, file_id: Optional[str] = None) -> List[IndexJob]:
        manager = self.manager
        manager.ensure_open(workspace_id, scope)
        if file_id is not None:
            targets = [manager.get_file_metadata(workspace_id, file_id, scope)]
        else:
            targets = [
                item
                for item in manager.list_files(workspace_id, scope, recursive=True)
                if item.kind.value == "file"
            ]
        jobs: List[IndexJob] = []
        at = self.clock()
        for record in targets:
            self.store.mark_index_status(workspace_id, record.file_id, IndexState.PENDING.value, error=None, at=at)
            job = self.enqueue(
                workspace_id,
                record.file_id,
                int(record.revision),
                content_hash=record.content_hash,
                force=True,
            )
            if job is not None:
                jobs.append(self._job_view(job))
        return jobs

    def cancel(self, workspace_id: str, scope: Any, file_id: str) -> Optional[IndexJob]:
        self.manager.ensure_open(workspace_id, scope)
        self.manager.get_file_metadata(workspace_id, file_id, scope)
        at = self.clock()
        self.store.cancel_jobs_for_file(file_id, at, reason="cancelled")
        self.store.mark_index_status(workspace_id, file_id, IndexState.CANCELLED.value, error="cancelled", at=at)
        jobs = self.store.list_jobs(workspace_id, file_id=file_id, limit=1)
        return self._job_view(jobs[0]) if jobs else None

    def list_jobs(self, workspace_id: str, scope: Any, state: Optional[str] = None, file_id: Optional[str] = None) -> List[IndexJob]:
        self.manager.get_workspace(workspace_id, scope)
        return [self._job_view(row) for row in self.store.list_jobs(workspace_id, state=state, file_id=file_id)]

    def status(self, workspace_id: str, scope: Any) -> IndexSummary:
        self.manager.get_workspace(workspace_id, scope)
        counts = self.store.status_counts(workspace_id)
        embedder = self.embedder
        embedder_status = EmbedderStatus(
            provider=getattr(embedder, "provider_name", "none") if embedder else "none",
            model_id=getattr(embedder, "model_id", "none") if embedder else "none",
            dimension=int(getattr(embedder, "dimension", 0)) if embedder else 0,
            available=bool(getattr(embedder, "available", False)) if embedder else False,
            degraded_reason=None if embedder and getattr(embedder, "available", False) else "embedding_unavailable",
        )
        modes = [SearchMode.KEYWORD]
        if embedder_status.available:
            modes.append(SearchMode.VECTOR)
            modes.append(SearchMode.HYBRID)
        return IndexSummary(
            workspace_id=workspace_id,
            files_total=sum(counts.values()),
            ready=counts.get(IndexState.READY.value, 0),
            partial=counts.get(IndexState.PARTIAL.value, 0),
            indexing=counts.get(IndexState.INDEXING.value, 0),
            pending=counts.get(IndexState.PENDING.value, 0),
            failed=counts.get(IndexState.FAILED.value, 0),
            stale=counts.get(IndexState.STALE.value, 0),
            cancelled=counts.get(IndexState.CANCELLED.value, 0),
            skipped=counts.get(IndexState.SKIPPED.value, 0),
            chunks_total=self.store.count_chunks(workspace_id),
            embedder=embedder_status,
            retrieval_modes=modes,
        )

    @staticmethod
    def _job_view(row: Dict[str, Any]) -> IndexJob:
        coverage = None
        detail = row.get("error_detail")
        if detail and row["state"] in (IndexState.READY.value, IndexState.PARTIAL.value):
            try:
                coverage = IndexCoverage.model_validate_json(detail)
            except ValueError:
                pass
        return IndexJob(
            job_id=row["job_id"],
            workspace_id=row["workspace_id"],
            file_id=row["file_id"],
            file_revision=int(row["file_revision"]),
            state=IndexState(row["state"]),
            coverage=coverage,
            attempts=int(row.get("attempts") or 0),
            max_attempts=int(row.get("max_attempts") or 3),
            error_code=row.get("error_code"),
            error_detail=row.get("error_detail"),
            created_at=row["created_at"],
            started_at=row.get("started_at"),
            finished_at=row.get("finished_at"),
        )

    # ------------------------------------------------------------------ worker
    def start(self, interval: float = 0.5) -> None:
        if self._worker and self._worker.is_alive():
            return
        try:
            self.store.mark_uncaptured_browser_files()
        except Exception:  # pragma: no cover - a repair must never block the worker
            pass
        self._stop.clear()
        self._worker = threading.Thread(target=self._loop, args=(interval,), name="workspace-indexer", daemon=True)
        self._worker.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        worker = self._worker
        if worker and worker.is_alive():
            worker.join(timeout=timeout)
        if worker is not None and not worker.is_alive():
            self._worker = None

    def _loop(self, interval: float) -> None:
        concurrency = max(1, int(self.settings.index_max_concurrency))
        with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="ws-index") as pool:
            futures: List[Future] = []
            while not self._stop.is_set():
                try:
                    futures = [future for future in futures if not future.done()]
                    self.reconcile()
                    while not self._stop.is_set() and len(futures) < concurrency:
                        job = self.store.claim_next_job(self.clock())
                        if job is None:
                            break
                        futures.append(pool.submit(self._process, job))
                    if futures:
                        wait(futures, timeout=interval, return_when=FIRST_COMPLETED)
                    else:
                        self._stop.wait(interval)
                except Exception:  # pragma: no cover - worker must survive
                    self._stop.wait(interval)
