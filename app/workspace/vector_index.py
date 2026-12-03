"""WO-R34 WP-04: in-process vector matrix for workspace search (local acceleration, no new engine).

R3.3 loaded every vector *and its chunk text* from SQLite and computed cosine similarity in pure
Python on every query (10K chunks ≈ 1 s, 100K ≈ 10 s on the Pi). Here the vectors of one
``(workspace_id, index_key)`` are kept as an L2-normalised **int8** matrix (1 byte per dimension;
100K × 1024 ≈ 100 MB) and scored with numpy in blocks; the top candidates are then rescored exactly
from their float32 blobs. SQLite stays the source of truth: the cache is derived and is rebuilt
whenever the vector table's change token ``(count, max rowid)`` for that key changes.

Without numpy the retriever keeps the exact pure-Python path (``available() is False``).
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:  # numpy ships with the locked dependency set; degrade to exact Python scoring if absent
    import numpy as np
except Exception:  # pragma: no cover - exercised only on stripped installs
    np = None  # type: ignore[assignment]

BLOCK_ROWS = 8192


def available() -> bool:
    return np is not None


class _Entry:
    __slots__ = ("token", "chunk_ids", "file_ids", "file_index", "matrix", "dim", "nbytes")

    def __init__(self, token, chunk_ids, file_ids, file_index, matrix, dim):
        self.token = token
        self.chunk_ids = chunk_ids
        self.file_ids = file_ids
        self.file_index = file_index
        self.matrix = matrix
        self.dim = dim
        self.nbytes = int(matrix.nbytes + file_index.nbytes)


class VectorMatrixCache:
    """LRU of int8 matrices bounded by bytes. Thread-safe; one build per key at a time."""

    def __init__(self, max_bytes: int = 256 * 1024 * 1024) -> None:
        self.max_bytes = int(max_bytes)
        self._entries: "OrderedDict[Tuple[str, str], _Entry]" = OrderedDict()
        self._lock = threading.Lock()
        self.stats = {"hits": 0, "builds": 0, "evictions": 0}

    def _total(self) -> int:
        return sum(entry.nbytes for entry in self._entries.values())

    def get(self, store: Any, workspace_id: str, index_key: str) -> Optional[_Entry]:
        token = store.vector_token(workspace_id, index_key)
        key = (workspace_id, index_key)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.token == token:
                self._entries.move_to_end(key)
                self.stats["hits"] += 1
                return entry
        if token[0] == 0:
            return None
        rows = store.load_vector_blobs(workspace_id, index_key)
        entry = _build(rows, token)
        if entry is None:
            return None
        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            self.stats["builds"] += 1
            while self._total() > self.max_bytes and len(self._entries) > 1:
                self._entries.popitem(last=False)
                self.stats["evictions"] += 1
        return entry

    def invalidate(self, workspace_id: Optional[str] = None) -> None:
        with self._lock:
            for key in [k for k in self._entries if workspace_id is None or k[0] == workspace_id]:
                self._entries.pop(key, None)


def _build(rows: Sequence[Dict[str, Any]], token: Tuple[int, int]) -> Optional[_Entry]:
    if not rows:
        return None
    dims = {int(row["dim"]) for row in rows}
    dim = max(dims, key=lambda d: sum(1 for row in rows if int(row["dim"]) == d))
    usable = [row for row in rows if int(row["dim"]) == dim]
    matrix = np.empty((len(usable), dim), dtype=np.int8)
    file_ids: List[str] = []
    file_pos: Dict[str, int] = {}
    file_index = np.empty(len(usable), dtype=np.int32)
    chunk_ids: List[str] = []
    for i, row in enumerate(usable):
        vec = np.frombuffer(row["vector"], dtype=np.float32)
        norm = float(np.linalg.norm(vec))
        unit = vec / norm if norm > 0 else vec
        matrix[i] = np.clip(np.rint(unit * 127.0), -127, 127).astype(np.int8)
        file_id = row["file_id"]
        if file_id not in file_pos:
            file_pos[file_id] = len(file_ids)
            file_ids.append(file_id)
        file_index[i] = file_pos[file_id]
        chunk_ids.append(row["chunk_id"])
    return _Entry(token, chunk_ids, file_ids, file_index, matrix, dim)


def top_candidates(entry: _Entry, query: Sequence[float], allowed_file_ids: Optional[set], limit: int) -> List[Tuple[str, float]]:
    """Approximate top ``limit`` (chunk_id, cosine) restricted to allowed files (int8 scores)."""

    q = np.asarray(query, dtype=np.float32)
    if q.shape[0] != entry.dim:
        return []
    norm = float(np.linalg.norm(q))
    if norm <= 0:
        return []
    q = q / norm
    scores = np.empty(entry.matrix.shape[0], dtype=np.float32)
    for start in range(0, entry.matrix.shape[0], BLOCK_ROWS):
        block = entry.matrix[start:start + BLOCK_ROWS].astype(np.float32)
        scores[start:start + block.shape[0]] = block @ q
    scores /= 127.0
    if allowed_file_ids is not None:
        allowed = np.array([i for i, fid in enumerate(entry.file_ids) if fid in allowed_file_ids], dtype=np.int32)
        if allowed.size == 0:
            return []
        scores = np.where(np.isin(entry.file_index, allowed), scores, -2.0)
    k = min(limit, scores.shape[0])
    picked = np.argpartition(-scores, k - 1)[:k]
    picked = picked[np.argsort(-scores[picked])]
    return [(entry.chunk_ids[i], float(scores[i])) for i in picked if scores[i] > -1.5]


def exact_cosine(query: Sequence[float], blob: bytes) -> Optional[float]:
    if np is None:
        return None
    q = np.asarray(query, dtype=np.float32)
    v = np.frombuffer(blob, dtype=np.float32)
    if v.shape != q.shape:
        return None
    denom = float(np.linalg.norm(q) * np.linalg.norm(v))
    return float(np.dot(q, v) / denom) if denom > 0 else None


_DEFAULT = VectorMatrixCache()


def default_cache() -> VectorMatrixCache:
    return _DEFAULT
