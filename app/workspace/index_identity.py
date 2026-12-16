"""Index identity: canonical embedding-index fingerprint (WO-B01-S03 U3.2, Contract Lock §4 / §4.1).

A vector index is identified by everything that changes the vectors or how they are compared:
provider/model (A), parser/chunking (B) and vector space (C). The canonical document is serialized
deterministically and hashed (SHA-256). The index key keeps the old ``{model_id}:{dimension}`` head and
adds ``:fp-<16 hex>``; compatibility is always decided on the **full** SHA-256, never on the key alone.

* Credentials are never part of the fingerprint.
* ``REVISION_UNKNOWN`` never proves sameness: such an identity carries a per-process epoch, so vectors
  persisted by another process are never reused automatically.
* The same truncated key with a different full fingerprint is a collision: fail closed.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from typing import Any, Dict, Optional

from app.workspace.chunking import CHUNKING_VERSION

FINGERPRINT_SCHEMA = "hdai-index-fingerprint/v1"
REVISION_UNKNOWN = "REVISION_UNKNOWN"
LOCAL_HASH_REVISION = "local-hash-r34"          # bump when LocalHashEmbeddingProvider's features change
LOCAL_PARSER_VERSION = "local-text-v1"         # app.workspace.ingest local parser (per-file parser_version kept on chunks)
INGEST_PIPELINE_VERSION = "r2w-ingest-v1"      # bump when the composite ingestor's text extraction changes
VECTOR_STORAGE = "float32+int8_l2_cache"
_PROCESS_EPOCH = uuid.uuid4().hex             # identities with an unverifiable revision are process-local


class IndexIdentityCollision(RuntimeError):
    """Two different full fingerprints share one truncated index key."""


def canonical(doc: Dict[str, Any]) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def fingerprint_sha(doc: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical(doc).encode("utf-8")).hexdigest()


def _provider_group(embedder: Any, settings: Any) -> Dict[str, Any]:
    name = type(embedder).__name__
    model_id = str(getattr(embedder, "model_id", "") or "")
    dim = int(getattr(embedder, "dimension", 0) or 0)
    if name == "LocalHashEmbeddingProvider":
        return {"provider_kind": "local_hash", "route_identity": "local_hash", "endpoint_identity": None,
                "model_id": model_id, "model_revision": LOCAL_HASH_REVISION, "dimension": dim,
                "provider_config": {}, "semantic": False}
    facts = dict(getattr(embedder, "profile_facts", {}) or {})
    if name == "GatewayEmbeddingProvider":
        dta = facts.get("capability_source") == "dta_embedding_route"
        route = str(getattr(embedder, "route", "") or "")
        profile_id = facts.get("profile_id")
        route_identity = (f"dta:{route}/embedding->{facts.get('model_config_id') or profile_id}" if dta
                          else f"gateway:{route}/{profile_id}@v{facts.get('version')}" if profile_id
                          else f"gateway:{route}/capability:{getattr(embedder, 'capability_source', '')}")
        return {"provider_kind": "dta" if dta else "gateway", "route_identity": route_identity,
                "endpoint_identity": facts.get("endpoint_fingerprint") or facts.get("embedding_identity"),
                "model_id": model_id, "model_revision": facts.get("model_revision") or REVISION_UNKNOWN,
                "dimension": dim,
                "provider_config": {"max_input_chars": int(getattr(embedder, "max_input_tokens", 0)) * 4},
                "semantic": True}
    url = str(getattr(embedder, "url", "") or "")
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    return {"provider_kind": "remote", "route_identity": f"remote:{parts.path}",
            "endpoint_identity": f"{parts.scheme}://{parts.hostname}:{parts.port}" if parts.hostname else None,
            "model_id": model_id, "model_revision": REVISION_UNKNOWN, "dimension": dim,
            "provider_config": {}, "semantic": bool(getattr(embedder, "semantic", True))}


def fingerprint_document(embedder: Any, settings: Any) -> Dict[str, Any]:
    provider = _provider_group(embedder, settings)
    input_types = set(getattr(embedder, "input_types", ()) or ())
    template = str(getattr(embedder, "query_template", "") or "") or None
    doc = {
        "schema": FINGERPRINT_SCHEMA,
        "provider": provider,
        "chunking": {
            "parser": {"local": LOCAL_PARSER_VERSION, "pipeline": INGEST_PIPELINE_VERSION, "remote": "agtools(per-file parser_version)"},
            "chunker": CHUNKING_VERSION,
            "chunk_size": int(getattr(settings, "chunk_target_tokens", 0)),
            "chunk_max": int(getattr(settings, "chunk_max_tokens", 0)),
            "overlap": int(getattr(settings, "chunk_overlap_tokens", 0)),
            "chunk_unit": "agcore_estimate_tokens",
            "preprocessing": {"embedding_max_input_chars": provider["provider_config"].get("max_input_chars")},
        },
        "vector_space": {
            "normalization": "l2",            # every stored vector is L2-normalised by the indexer
            "storage": VECTOR_STORAGE,
            "distance_metric": "cosine",
            "query_input_type": "query" if "query" in input_types else None,
            "passage_input_type": "passage" if "passage" in input_types else None,
            "query_prefix": template,
            "passage_prefix": None,
        },
    }
    if provider["model_revision"] == REVISION_UNKNOWN and provider["semantic"]:
        doc["unverified_epoch"] = _PROCESS_EPOCH  # C-3 guard 4/5: never reuse across processes
    return doc


def index_key_for(model_id: str, dimension: int, sha: str) -> str:
    return f"{model_id}:{dimension}:fp-{sha[:16]}"


def apply_identity(embedder: Any, settings: Any, store: Optional[Any] = None) -> Optional[str]:
    """(Re)compute the embedder's fingerprint and fingerprinted index key; register it in ``store``.

    Returns the index key, or None if the embedder has no usable identity. On a truncated-key
    collision the embedder is made unavailable (``index_identity_collision``)."""

    if embedder is None:
        return None
    doc = fingerprint_document(embedder, settings)
    sha = fingerprint_sha(doc)
    key = index_key_for(doc["provider"]["model_id"], doc["provider"]["dimension"], sha)
    embedder.fingerprint_doc, embedder.fingerprint = doc, sha
    embedder.index_key = key
    if store is not None and hasattr(store, "register_index_identity"):
        try:
            store.register_index_identity(key, sha, canonical(doc))
        except IndexIdentityCollision:
            embedder.available = False
            embedder.unavailable_reason = "index_identity_collision"
    return key


_IDENTITY_LOCK = threading.RLock()


def ensure_identity(embedder: Any, settings: Any, store: Any) -> Optional[str]:
    """Re-validate the identity before every index/search use (C-3 guard 6): a profile change,
    a dimension learned from the provider or a settings change yields a new fingerprint and key."""

    if embedder is None:
        return None
    with _IDENTITY_LOCK:  # CLOSE-02 U04-c: identity changes happen once, under one lock
        return _ensure_identity(embedder, settings, store)


def _ensure_identity(embedder: Any, settings: Any, store: Any) -> Optional[str]:
    doc = fingerprint_document(embedder, settings)
    sha = fingerprint_sha(doc)
    seen = getattr(embedder, "_identity_seen", None)
    if seen is None:
        seen = set()
        embedder._identity_seen = seen
    if (sha != getattr(embedder, "fingerprint", None) or (id(store), sha) not in seen
            or not str(getattr(embedder, "index_key", "")).endswith(f":fp-{sha[:16]}")):
        key = apply_identity(embedder, settings, store)
        if getattr(embedder, "unavailable_reason", None) != "index_identity_collision":
            seen.add((id(store), sha))
        return key
    return embedder.index_key


# ---------------------------------------------------------------- WO-B01-S03-HF01 WP-04
# An identity whose provider revision is unknown carries a per-process epoch (C-3), so after a
# restart its key changes and the old vectors become stale. Re-embedding them automatically would
# turn every restart into a full external re-embedding; instead the workspace is marked
# ``reindex_required`` (keyword-only search, cause recorded) until an explicit reindex request
# authorises the rebuild for the current (process-local) key. Identities with a known revision are
# unaffected: their key is stable across restarts and their vectors are reused as before.
REINDEX_REASON = "revision_unknown_restart"


def _without_epoch(doc: Dict[str, Any]) -> str:
    return canonical({k: v for k, v in (doc or {}).items() if k != "unverified_epoch"})


def reindex_required(embedder: Any, store: Any, workspace_id: str) -> bool:
    doc = getattr(embedder, "fingerprint_doc", None)
    key = getattr(embedder, "index_key", None)
    if not doc or "unverified_epoch" not in doc or not key or store is None:
        return False
    if (workspace_id, key) in getattr(embedder, "_reindex_authorized", set()):
        return False
    try:
        keys = store.vector_keys(workspace_id)
    except Exception:
        return False
    # CLOSE-02 U01-a: vectors this process created for new or changed files do not lift the block; the
    # previous process's vectors are still unprovable, so only an explicit reindex authorises their rebuild.
    mine = _without_epoch(doc)
    for other, count in keys.items():
        if other == key or not count:
            continue
        row = store.index_identity(other)
        if not row:
            continue
        try:
            prior = json.loads(row["canonical"])
        except (TypeError, ValueError):
            continue
        if "unverified_epoch" in prior and _without_epoch(prior) == mine:
            return True                    # same identity from an earlier process: identity unprovable
    return False


def authorize_reindex(embedder: Any, workspace_id: str) -> Optional[str]:
    """Record an explicit rebuild request for the current key (process-local, like the key itself)."""
    key = getattr(embedder, "index_key", None)
    if key:
        seen = getattr(embedder, "_reindex_authorized", None)
        if seen is None:
            seen = set()
            setattr(embedder, "_reindex_authorized", seen)
        seen.add((workspace_id, key))
    return key
