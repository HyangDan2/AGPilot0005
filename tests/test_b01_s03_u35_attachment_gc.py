"""WO-B01-S03 U3.5 — attachment orphan GC dry run: report-only, every §7 protection, idempotent."""
from __future__ import annotations

import ast
import inspect
import json

from app.core import attachment_gc as gc
from app.core.attachment_registry import AttachmentRegistry

NOW = 2_000_000_000.0
DAY = 86_400


class Scope:
    tenant_id, owner_id, service_id = "t", "o", "s"


def _iso(ts):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _state(tmp_path):
    reg = AttachmentRegistry(tmp_path / "archive.sqlite3")
    bound = reg.begin_upload(Scope(), "conv1", display_name="a.pdf", size_bytes=1, detected_type="pdf", sha256="x")
    reg.finish_upload(bound, upstream_document_id="doc_bound", parse_status="completed")
    parsing = reg.begin_upload(Scope(), "conv1", display_name="b.pdf", size_bytes=1, detected_type="pdf", sha256="y")
    reg.finish_upload(parsing, upstream_document_id="doc_parsing", parse_status="processing")
    gone = reg.begin_upload(Scope(), "conv1", display_name="c.pdf", size_bytes=1, detected_type="pdf", sha256="z")
    reg.finish_upload(gone, upstream_document_id="doc_deleted_ref", parse_status="completed")
    reg.mark_deleted(Scope(), "conv1", "att-doc_deleted_ref")
    reg.record_physical_delete(Scope(), "conv1", "att-doc_deleted_ref", "failed", {"reason": "agtools_unreachable"})
    pending = reg.begin_upload(Scope(), "conv1", display_name="e.pdf", size_bytes=1, detected_type="pdf", sha256="v")
    reg.finish_upload(pending, upstream_document_id="doc_delete_pending", parse_status="completed")
    reg.mark_deleted(Scope(), "conv1", "att-doc_delete_pending")
    interrupted = reg.begin_upload(Scope(), "conv1", display_name="d.pdf", size_bytes=1, detected_type="pdf", sha256="w")
    reg.fail_upload(interrupted, "interrupted")
    old = _iso(NOW - 3 * DAY)
    docs = [
        {"document_id": "doc_bound", "created_at": old, "status": "completed"},
        {"document_id": "doc_parsing", "created_at": old, "status": "completed"},
        {"document_id": "doc_deleted_ref", "created_at": old, "status": "completed"},
        {"document_id": "doc_orphan", "created_at": old, "status": "completed"},
        {"document_id": "doc_young", "created_at": _iso(NOW - 600), "status": "completed"},
        {"document_id": "doc_no_time", "created_at": None, "status": "completed"},
        {"document_id": "doc_agtools_busy", "created_at": old, "status": "processing"},
        {"document_id": "doc_in_run", "created_at": old, "status": "completed"},
        {"document_id": "doc_knowledge", "created_at": old, "status": "completed"},
        {"document_id": "doc_ref_unknown", "created_at": old, "status": "completed"},
        {"document_id": "doc_delete_pending", "created_at": old, "status": "completed"},
    ]
    refs = {d["document_id"]: False for d in docs}
    refs["doc_knowledge"] = True
    refs["doc_ref_unknown"] = None
    return reg, docs, refs


def _report(tmp_path, **kw):
    reg, docs, refs = _state(tmp_path)
    rows = gc.registry_rows(str(reg.path))
    return gc.report(now=NOW, grace=DAY, registry=rows, agtools_documents=docs, agtools_referenced=refs,
                     active_document_ids={"doc_in_run"}, **kw)


def test_only_fully_unreferenced_old_documents_are_candidates(tmp_path):
    r = _report(tmp_path)
    assert r["mode"] == "report_only" and r["ttl_auto_delete"] is False and r["deleted"] == 0
    cands = {c["document_id"] for c in r["candidates"]}
    assert cands == {"doc_orphan", "doc_deleted_ref"}
    why = {p["document_id"]: p["protected_by"] for p in r["protected"]}
    assert "session_attachment_reference" in why["doc_bound"]
    assert "parse_or_delete_in_progress" in why["doc_parsing"] and "session_attachment_reference" in why["doc_parsing"]
    assert why["doc_young"] == ["within_grace_period"]
    assert why["doc_no_time"] == ["created_at_unknown"]
    assert why["doc_agtools_busy"] == ["agtools_processing"]
    assert why["doc_in_run"] == ["active_run_or_operation"]
    assert why["doc_knowledge"] == ["agtools_reference"]
    assert why["doc_ref_unknown"] == ["agtools_reference_unknown"]
    assert why["doc_delete_pending"] == ["physical_delete_pending"]   # an in-flight delete is never doubled
    assert r["counts"]["untracked_registry_rows"] == 1


def test_recovery_in_progress_protects_everything(tmp_path):
    r = _report(tmp_path, recovery_in_progress=True)
    assert r["candidates"] == [] and all("recovery_in_progress" in p["protected_by"] for p in r["protected"])


def test_report_is_idempotent_and_read_only(tmp_path):
    reg, docs, refs = _state(tmp_path)
    before = (tmp_path / "archive.sqlite3").read_bytes()
    a = gc.report(now=NOW, grace=DAY, registry=gc.registry_rows(str(reg.path)), agtools_documents=docs, agtools_referenced=refs)
    b = gc.report(now=NOW, grace=DAY, registry=gc.registry_rows(str(reg.path)), agtools_documents=list(reversed(docs)),
                  agtools_referenced=refs)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert (tmp_path / "archive.sqlite3").read_bytes() == before


def test_grace_period_default_minimum_and_clamp():
    assert gc.grace_seconds({})["grace_seconds"] == 86_400
    assert gc.grace_seconds({"AGCORE_ATTACHMENT_GC_GRACE_SECONDS": "7200"})["grace_seconds"] == 7200
    low = gc.grace_seconds({"AGCORE_ATTACHMENT_GC_GRACE_SECONDS": "60"})
    assert low["grace_seconds"] == 3600 and low["clamped"] is True


def test_module_has_no_delete_path():
    src = inspect.getsource(gc)
    tree = ast.parse(src)
    calls = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
             for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not calls & {"unlink", "remove", "rmtree", "mark_deleted", "record_physical_delete", "delete"}
    statements = [n.args[0].value for n in ast.walk(tree) if isinstance(n, ast.Call)
                  and getattr(n.func, "attr", "") == "execute" and n.args and isinstance(n.args[0], ast.Constant)]
    assert statements and all(s.lstrip().upper().startswith("SELECT") for s in statements)
    assert "mode=ro" in src
