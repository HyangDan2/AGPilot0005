"""WO-B01-S03-HF01 WP-02: retrieval (evidence-gate) policy, separated from the index fingerprint.

An index fingerprint says which vectors are comparable; a retrieval policy says how a search result
is admitted as evidence. Policies are data (``retrieval_policies.json``, or the file named by
``AGCORE_RETRIEVAL_POLICY_FILE``) and bind to an index identity by matching fields of the
fingerprint document (model id, dimension, query role encoding / prefix). They are never part of the
fingerprint, so changing a threshold never invalidates or re-embeds vectors.

Resolution for one search:
  * a policy with status ``calibrated`` whose ``binds_to`` matches the active index -> that policy;
  * otherwise the product default policy (thresholds from the existing settings), reported with
    ``calibration_status`` ``product_default`` when the index is one of its reference bindings and
    ``uncalibrated_for_index`` when it is not (stated, never hidden).
``diagnostic_candidate`` policies never apply; matching candidates are only listed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

SCHEMA = "hdai-retrieval-policy/v1"
DEFAULT_FILE = Path(__file__).with_name("retrieval_policies.json")
APPLICABLE = ("product_default", "calibrated")
_cache: Dict[str, Any] = {}


def _load(path: Optional[str] = None) -> List[Dict[str, Any]]:
    p = Path(path or os.environ.get("AGCORE_RETRIEVAL_POLICY_FILE") or DEFAULT_FILE)
    try:
        stamp = (str(p), p.stat().st_mtime_ns)
    except OSError:
        return []
    if _cache.get("stamp") != stamp:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            policies = data.get("policies") if isinstance(data, dict) and data.get("schema") == SCHEMA else []
        except (OSError, ValueError):
            policies = []
        _cache.update(stamp=stamp, policies=[x for x in policies or [] if isinstance(x, dict) and x.get("policy_id")])
    return list(_cache["policies"])


def index_binding(fingerprint_doc: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The identity fields a policy may bind to (never the epoch, never a credential)."""
    if not fingerprint_doc:
        return {"semantic": False}
    prov, vs = fingerprint_doc.get("provider") or {}, fingerprint_doc.get("vector_space") or {}
    # Behind a Gateway profile the index model id is the Gateway reference; the provider model it
    # serves is part of the profile's embedding identity "gateway:<ref>-><provider model>@<host>".
    endpoint = prov.get("endpoint_identity")
    served = endpoint.split("->", 1)[1].rsplit("@", 1)[0] if isinstance(endpoint, str) and "->" in endpoint else None
    return {"semantic": bool(prov.get("semantic")), "model_id": prov.get("model_id"), "served_model": served,
            "dimension": prov.get("dimension"), "query_input_type": vs.get("query_input_type"),
            "query_prefix": vs.get("query_prefix")}


def _matches(binds_to: Optional[Dict[str, Any]], binding: Dict[str, Any]) -> bool:
    def same(k, v):
        return binding.get(k) == v or (k == "model_id" and v is not None and binding.get("served_model") == v)
    return isinstance(binds_to, dict) and bool(binds_to) and all(same(k, v) for k, v in binds_to.items())


def resolve(fingerprint_doc: Optional[Dict[str, Any]], settings: Any, *, semantic: bool) -> Dict[str, Any]:
    binding = index_binding(fingerprint_doc) if semantic else {"semantic": False}
    policies = _load()
    chosen = next((p for p in policies if p.get("status") == "calibrated" and _matches(p.get("binds_to"), binding)), None)
    candidates = [p["policy_id"] for p in policies if p.get("status") == "diagnostic_candidate" and _matches(p.get("binds_to"), binding)]
    if chosen is not None:
        return {"policy_id": chosen["policy_id"], "policy_version": chosen.get("version", 1), "calibration_status": "calibrated",
                "min_term_coverage": float(chosen["min_term_coverage"]), "min_similarity": float(chosen["min_similarity"]),
                "evidence_ref": chosen.get("evidence_ref"), "candidates": candidates}
    default = next((p for p in policies if p.get("status") == "product_default"), {"policy_id": "product-default", "version": 1})
    refs = default.get("reference_bindings") or [{"semantic": False}]
    status = "product_default" if any(_matches(r, binding) for r in refs) else "uncalibrated_for_index"
    return {"policy_id": default["policy_id"], "policy_version": default.get("version", 1), "calibration_status": status,
            "min_term_coverage": float(getattr(settings, "search_evidence_min_coverage", 0.0)),
            "min_similarity": float(getattr(settings, "search_evidence_min_similarity", 1.0)),
            "evidence_ref": default.get("evidence_ref"), "candidates": candidates}


def candidates_for(fingerprint_doc: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Diagnostic candidates bound to this index, for evaluation only (never applied)."""
    binding = index_binding(fingerprint_doc)
    return [dict(p) for p in _load() if p.get("status") == "diagnostic_candidate" and _matches(p.get("binds_to"), binding)]
