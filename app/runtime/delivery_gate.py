"""WO-R35-FIX002-A.1 (G-04) — Actual Delivery Hard Gate with Byte Read-back & Format Floor.

Executed inside AgentRunner._run_loop() before any run can be marked completed:
- Never trusts LLM self-claimed completion.
- Never accepts bare artifact_id or len(bytes) > 0 alone: performs real backing-store
  byte read-back, access permission check, revision check, SHA-256 verification, and
  minimum structural format validation (ZIP/DOCX/XLSX/PPTX/PDF/JSON/CSV/TXT).
- Zero benchmark-specific or tool-name-specific hardcoded completion rules.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from app.runtime.state import AgentState

__all__ = [
    "DELIVERY_CONTRACT_HARNESS_INSTRUCTION",
    "DeliveryVerdict",
    "validate_artifact_format",
    "verify_actual_delivery",
]

DELIVERY_CONTRACT_HARNESS_INSTRUCTION = (
    "Structured deliverable contract: Whenever the user asks (in any wording or language) to create, generate, "
    "write, export, or save a deliverable file (such as a report, markdown/text note, JSON/CSV data file, "
    "document, spreadsheet, or slide deck), you MUST: "
    "(1) declare the exact target file in structured JSON as "
    "`<delivery_contract>{\"required_artifacts\":[{\"path\":\"<relative_path>\",\"format\":\"<ext>\"}]}</delivery_contract>`, "
    "(2) actually invoke the appropriate write/generate tool to persist that file in the active workspace, and "
    "(3) confirm the saved path from the tool observation before finishing. "
    "Never claim a file was created without calling a tool and observing its success, and never drop or weaken "
    "user-declared required_artifacts. "
    "For read-only Q&A or inspection requests that do not ask for a file, do NOT emit a delivery_contract and do NOT create files."
)


@dataclass
class DeliveryVerdict:
    status: str  # "completed" | "partial" | "failed" | "awaiting_approval" | "cancelled"
    partial: bool
    outcome: Optional[str] = None
    reasons: List[str] = field(default_factory=list)
    verified_artifacts: List[Dict[str, Any]] = field(default_factory=list)


_OOXML_REQUIRED_ENTRIES: Dict[str, Tuple[str, ...]] = {
    "docx": ("[Content_Types].xml", "word/document.xml"),
    "xlsx": ("[Content_Types].xml", "xl/workbook.xml"),
    "pptx": ("[Content_Types].xml", "ppt/presentation.xml"),
}


def validate_artifact_format(raw_bytes: bytes, fmt: str) -> Optional[str]:
    """G-04 Artifact Integrity Floor: returns error code string on failure, None on pass."""
    if not raw_bytes:
        return "artifact_empty"
    ext = (fmt or "").strip().lower().lstrip(".")

    if ext == "zip" or ext in _OOXML_REQUIRED_ENTRIES:
        buf = io.BytesIO(raw_bytes)
        if not zipfile.is_zipfile(buf):
            return f"artifact_invalid_zip:{ext}"
        try:
            buf.seek(0)
            with zipfile.ZipFile(buf, "r") as zf:
                if zf.testzip() is not None:
                    return f"artifact_corrupt_zip:{ext}"
                names = set(zf.namelist())
        except (zipfile.BadZipFile, OSError, ValueError):
            return f"artifact_corrupt_zip:{ext}"
        if not names:
            return f"artifact_empty_zip:{ext}"
        required = _OOXML_REQUIRED_ENTRIES.get(ext, ())
        missing = [entry for entry in required if entry not in names]
        if missing:
            return f"artifact_invalid_{ext}:missing_{','.join(missing)}"
        return None

    if ext == "pdf":
        if not raw_bytes.startswith(b"%PDF-"):
            return "artifact_invalid_pdf:missing_header"
        if b"%%EOF" not in raw_bytes[-1024:]:
            return "artifact_invalid_pdf:missing_eof"
        return None

    if ext == "json":
        try:
            text = raw_bytes.decode("utf-8")
            json.loads(text)
        except (UnicodeDecodeError, ValueError):
            return "artifact_invalid_json"
        return None

    if ext == "csv":
        try:
            text = raw_bytes.decode("utf-8")
            rows = [row for row in csv.reader(io.StringIO(text)) if any(cell.strip() for cell in row)]
            if not rows:
                return "artifact_empty_csv"
        except (UnicodeDecodeError, csv.Error):
            return "artifact_invalid_csv"
        return None

    # Default text/markdown/generic UTF-8 floor
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return f"artifact_invalid_utf8:{ext or 'txt'}"
    if not text.strip():
        return f"artifact_empty_text:{ext or 'txt'}"
    return None


def _read_backing_artifact(
    art: Mapping[str, Any],
    *,
    backing_store: Any = None,
    workspace_id: Optional[str] = None,
    execution_scope: Any = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Verify one candidate artifact via actual byte read-back, SHA-256, and format floor (G-04)."""
    path = art.get("path")
    expected_hash = art.get("expected_sha256") or art.get("sha256")
    declared_fmt = str(art.get("format") or (path.rsplit(".", 1)[-1].lower() if isinstance(path, str) and "." in path else "txt"))

    # 1. In-memory dict / fixture backing store
    files_map = None
    if isinstance(backing_store, Mapping):
        files_map = backing_store
    elif backing_store is not None and isinstance(getattr(backing_store, "files", None), Mapping):
        files_map = getattr(backing_store, "files")

    if path and files_map is not None:
        if path not in files_map:
            return None, f"artifact_missing:{path}"
        raw_content = files_map[path]
        raw_bytes = bytes(raw_content) if isinstance(raw_content, (bytes, bytearray)) else str(raw_content).encode("utf-8")
        fmt_err = validate_artifact_format(raw_bytes, declared_fmt)
        if fmt_err:
            return None, f"{fmt_err}:{path}"
        actual_hash = hashlib.sha256(raw_bytes).hexdigest()
        if expected_hash and str(expected_hash) != actual_hash:
            return None, f"artifact_hash_mismatch:{path}"
        return {
            **dict(art),
            "path": path,
            "bytes": len(raw_bytes),
            "sha256": actual_hash,
            "format": declared_fmt,
            "revision": int(art.get("revision") or 1),
            "verified": True,
        }, None

    # 2. Live WorkspaceManager backing store (official permission-checked iter_file byte read-back)
    file_id = art.get("file_id")
    if (file_id or path) and workspace_id and execution_scope is not None:
        try:
            from app.workspace.runtime import get_runtime
            from app.workspace.tools import resolve_file

            manager = get_runtime().manager
            if file_id:
                ident = manager.get_file_metadata(workspace_id, str(file_id), execution_scope)
            else:
                ident = resolve_file(manager, workspace_id, execution_scope, path=str(path).lstrip("/"))
            expected_rev = art.get("revision")
            if expected_rev is not None and int(ident.revision) != int(expected_rev):
                return None, f"artifact_revision_mismatch:{ident.file_id}"
            chunks = list(
                manager.iter_file(
                    workspace_id,
                    str(ident.file_id),
                    execution_scope,
                    revision=ident.revision,
                )
            )
            raw_bytes = b"".join(chunks)
            rel_path = (ident.relative_path or ident.path).lstrip("/")
            fmt = str(art.get("format") or (rel_path.rsplit(".", 1)[-1].lower() if "." in rel_path else "txt"))
            fmt_err = validate_artifact_format(raw_bytes, fmt)
            if fmt_err:
                return None, f"{fmt_err}:{rel_path}"
            actual_hash = hashlib.sha256(raw_bytes).hexdigest()
            stored_hash = getattr(ident, "content_hash", None)
            if stored_hash and str(stored_hash).removeprefix("sha256:") != actual_hash:
                return None, f"artifact_hash_mismatch:{ident.file_id}"
            if expected_hash and str(expected_hash).removeprefix("sha256:") != actual_hash:
                return None, f"artifact_hash_mismatch:{ident.file_id}"
            return {
                **dict(art),
                "file_id": ident.file_id,
                "path": rel_path,
                "bytes": len(raw_bytes),
                "sha256": actual_hash,
                "revision": ident.revision,
                "format": fmt,
                "verified": True,
            }, None
        except Exception as exc:  # noqa: BLE001
            return None, f"artifact_storage_error:{file_id or path}:{type(exc).__name__}"

    # 3. HF03 Live Delta D06 (F-LIVE-11): a Canvas artifact this run created is read back from the Canvas
    #    store through its own visibility-checked contract and hashed against the revision's recorded hash.
    artifact_id = art.get("artifact_id")
    if artifact_id and not path and not file_id and execution_scope is not None:
        try:
            from app.canvas.service import get_canvas_service

            expected_rev = art.get("revision")
            got = get_canvas_service().manager.get(
                execution_scope, str(artifact_id), revision=int(expected_rev) if expected_rev is not None else None)
            content = got.get("content")
            revision_row = got.get("revision") or {}
            if not isinstance(content, str):
                return None, f"artifact_unverified:{artifact_id}"
            raw_bytes = content.encode("utf-8")
            actual_hash = hashlib.sha256(raw_bytes).hexdigest()
            stored_hash = str(revision_row.get("content_hash") or "").removeprefix("sha256:")
            if not stored_hash or stored_hash != actual_hash:
                return None, f"artifact_hash_mismatch:{artifact_id}"
            if expected_hash and str(expected_hash).removeprefix("sha256:") != actual_hash:
                return None, f"artifact_hash_mismatch:{artifact_id}"
            return {
                **dict(art),
                "artifact_id": str(artifact_id),
                "kind": "canvas_artifact",
                "bytes": len(raw_bytes),
                "sha256": actual_hash,
                "revision": int(revision_row.get("revision") or expected_rev or 1),
                "verified": True,
            }, None
        except Exception as exc:  # noqa: BLE001 - an artifact that cannot be read back is never accepted
            return None, f"artifact_storage_error:{artifact_id}:{type(exc).__name__}"

    # 4. Bare artifact_id / unverified path with NO backing-store byte read-back -> FAIL CLOSED
    target = path or art.get("artifact_id") or art.get("document_id") or "unknown"
    return None, f"artifact_unverified:{target}"


def _extract_llm_delivery_contract(state: AgentState) -> Tuple[List[Dict[str, Any]], List[str]]:
    """RC-03 / Amendment §1: Parse optional structured ``<delivery_contract>{...}</delivery_contract>`` JSON
    emitted by the LLM harness for natural-language deliverable requests.

    Zero regex/keyword heuristics on user prompt text; strictly structured JSON declared by the model.
    Malformed or incomplete ``<delivery_contract>`` blocks are reported as errors (never silently ignored).
    """
    extracted: List[Dict[str, Any]] = []
    errors: List[str] = []
    start_tag = "<delivery_contract>"
    end_tag = "</delivery_contract>"
    texts: List[str] = []
    for msg in list(getattr(state, "messages", ()) or ()):
        if getattr(msg, "role", None) == "assistant" and isinstance(getattr(msg, "content", None), str):
            texts.append(msg.content)
    if isinstance(getattr(state, "final_answer", None), str) and state.final_answer not in texts:
        texts.append(state.final_answer)
    for text in texts:
        idx = 0
        while True:
            s = text.find(start_tag, idx)
            if s < 0:
                break
            e = text.find(end_tag, s + len(start_tag))
            if e < 0:
                errors.append("delivery_contract_unclosed")
                break
            raw = text[s + len(start_tag):e].strip()
            idx = e + len(end_tag)
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                errors.append("delivery_contract_invalid_json")
                continue
            if not isinstance(parsed, Mapping):
                errors.append("delivery_contract_invalid_object")
                continue
            items = parsed.get("required_artifacts")
            if not isinstance(items, list):
                errors.append("delivery_contract_missing_required_artifacts")
                continue
            for item in items:
                if not isinstance(item, Mapping) or not (item.get("path") or item.get("format")):
                    errors.append("delivery_contract_invalid_artifact_entry")
                    continue
                extracted.append(dict(item))
    return extracted, errors


# FIX-10: managed authoring targets (a corrected draft of the same skill/workflow id is a recovery).
_RECOVERY_TARGET_KEYS = ("path", "filename", "output_path", "file_id", "doc_id", "base_ref", "target_ref", "query",
                         "skill_id", "workflow_id", "item_id")
# U2.6 FC-04: argument errors a model corrects by reading the same target differently (another sheet,
# another section, no stale cursor). Only failed *reads* qualify; a failed write is never recovered by a read.
_CORRECTABLE_READ_CODES = frozenset({"invalid_arguments", "invalid_request", "section_not_found", "cursor_invalid",
                                     "stale_reference"})
_READ_TARGET_KEYS = ("path", "file_id", "file_ref", "doc_id", "document_id")


def _spec(shared_runtime: Any, name: str) -> Any:
    registry = getattr(shared_runtime, "registry", None) if shared_runtime is not None else None
    try:
        return registry.get(name) if registry is not None else None
    except Exception:  # noqa: BLE001 - unknown tool: not provably a read
        return None


def _is_read_tool(shared_runtime: Any, name: str) -> bool:
    spec = _spec(shared_runtime, name)
    return bool(spec is not None and getattr(spec, "is_read_only", False))


def _read_targets(args: Mapping[str, Any]) -> set:
    return {str(v).strip() for k, v in dict(args or {}).items() if k in _READ_TARGET_KEYS and str(v or "").strip()}


def _declares_file_target(spec: Any) -> bool:
    """INT01-R1 REG-01: does the tool's own input schema take a file / document target?

    A tool that declares one (``path``, ``file_id``, ``file_ref``, ``doc_id``, ``document_id``) is a
    file read even when the failed call omitted that target: the target was missing, so DC-02 applies.
    Only a tool whose schema has no such parameter (a search over a scope) is targetless by nature.
    An unknown tool or schema is treated as file-bound, so DC-02 is never relaxed by missing metadata."""
    if spec is None:
        return True
    schema = getattr(spec, "input_schema", None)
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    if not isinstance(props, Mapping):
        return True
    return any(key in props for key in _READ_TARGET_KEYS)


def _has_result(content: Any) -> bool:
    """INT01-R1 REG-01: the retried call actually returned a tool result (success evidence)."""
    if content is None:
        return False
    text = content if isinstance(content, str) else str(content)
    return text.strip() not in ("", "null", "None", "{}", "[]", '""')


def _content_read(trace: Any, content: Any, targets: set, shared_runtime: Any) -> bool:
    """Gate 2 DC-02: the read actually returned content of the failed target, judged by the existing
    EvidenceTracker rules (text, chunk, page, citation, or the tool's declared evidence text fields).
    Inventory, file info and outlines are structure, not content, and never count."""
    from app.knowledge.references import (CoverageStatus, DocumentReference, EvidenceTracker,
                                          ReferenceSourceType)

    if content is None:
        return False
    spec = _spec(shared_runtime, trace.tool_name)
    # same evidence key as the runtime (graph.py, HF02 FIX-03)
    if spec is not None and getattr(spec, "source", None) == "builtin" and getattr(spec, "capability", None):
        name = spec.capability
    else:
        name = trace.tool_name[len("builtin."):] if trace.tool_name.startswith("builtin.") else trace.tool_name
    kind = ReferenceSourceType.SESSION_ATTACHMENT if name.startswith("document.") else ReferenceSourceType.WORKSPACE_FILE
    try:
        tracker = EvidenceTracker([DocumentReference(source_type=kind, document_id=t, file_id=t, name=t)
                                   for t in sorted(targets)])
        tracker.record_tool_result(name, dict(trace.arguments or {}), content, is_error=False,
                                   evidence_contract=getattr(spec, "evidence", None) if spec is not None else None,
                                   side_effect=getattr(spec, "side_effect", None) if spec is not None else None)
    except (ValueError, TypeError, AttributeError):
        return False
    return any(e.status is CoverageStatus.COVERED for e in tracker.entries)


def _read_recovered(tr: Any, subsequent: List[Any], shared_runtime: Any, results: Mapping[str, Any]) -> bool:
    """A failed read with a correctable argument error is recovered only when a later read-only call on the
    same file / document completed AND its tool result carries content of that file (DC-02). The same tool and
    another read tool meet the same evidence contract; a read of another file, a metadata-only call, an empty
    result or a failed write never recovers it."""
    if tr.error_code not in _CORRECTABLE_READ_CODES or not _is_read_tool(shared_runtime, tr.tool_name):
        return False
    targets = _read_targets(tr.arguments)
    if not targets:
        return False
    for s in subsequent:
        if s.status != "completed" or not _is_read_tool(shared_runtime, s.tool_name):
            continue
        same = targets & _read_targets(s.arguments)
        if same and _content_read(s, results.get(s.tool_call_id), same, shared_runtime):
            return True
    return False


def _scope_limited_lookup(trace: Any, content: Any, shared_runtime: Any) -> bool:
    """CLOSE-03 ADDENDUM 02 R06: a read-only lookup the tool itself refused because the target is outside the
    registered range (context.scope_limited, effect not_applied, not retryable) changed nothing and is not an
    infrastructure failure: the run is answered as partial (scope_incomplete), not failed."""
    if not _is_read_tool(shared_runtime, trace.tool_name) or not isinstance(content, str):
        return False
    try:
        parsed = json.loads(content) or {}
    except (TypeError, ValueError):
        return False
    error = parsed.get("error") if isinstance(parsed, dict) else None
    if isinstance(error, dict):
        context = error.get("context")
    else:
        # HF03 Live Delta D03: the dispatcher's own tool-error payload is {"error": true, "code", "message",
        # "retryable", "context"}; its context is top-level (the nested form above is the adapter's).
        context = parsed.get("context") if isinstance(parsed, dict) and error is True else None
    return (isinstance(context, dict) and context.get("scope_limited") is True
            and context.get("effect") == "not_applied" and context.get("retryable") is False)


def _preflight_refused(trace: Any, content: Any, shared_runtime: Any) -> bool:
    spec = _spec(shared_runtime, trace.tool_name)
    if spec is None or getattr(spec, "source", None) != "builtin" or not isinstance(content, str):
        return False
    try:
        context = (json.loads(content) or {}).get("context") or {}
    except (TypeError, ValueError, AttributeError):
        return False
    return isinstance(context, dict) and context.get("stage") == "preflight" and context.get("effect") == "not_applied"


def _restore_stall_recovered(trace: Any, content: Any, subsequent: List[Any]) -> bool:
    """CLOSE-04 F01: a bounded evidence-restore refusal sent nothing and changed nothing. It does not fail
    the run when the requested text was already in the provider prompt, or when a later restore of the
    same evidence reference completed (the model moved on to new pages)."""
    if trace.error_code != "evidence_restore_no_progress":
        return False
    try:
        context = (json.loads(content) or {}).get("context") or {} if isinstance(content, str) else {}
    except (TypeError, ValueError, AttributeError):
        context = {}
    if isinstance(context, dict) and context.get("held_by_tool_call_id"):
        return True
    reference = (trace.arguments or {}).get("reference")
    return bool(reference) and any(
        s.status == "completed" and s.tool_name == trace.tool_name and (s.arguments or {}).get("reference") == reference
        for s in subsequent)


def _same_recovery_target(
    failed_args: Mapping[str, Any],
    succeeded_args: Mapping[str, Any],
    *,
    error_code: Optional[str] = None,
) -> bool:
    """RC-03: Same tool name counts as retry recovery ONLY when the target/arguments match
    (or when an ``invalid_arguments`` call self-corrects by supplying missing fields without
    changing any already-declared target key).
    """
    f_args = dict(failed_args or {})
    s_args = dict(succeeded_args or {})
    f_targets = {k: f_args[k] for k in _RECOVERY_TARGET_KEYS if f_args.get(k) not in (None, "")}
    s_targets = {k: s_args[k] for k in _RECOVERY_TARGET_KEYS if s_args.get(k) not in (None, "")}
    if error_code == "invalid_arguments":
        return all(s_targets.get(k) == v for k, v in f_targets.items())
    if f_targets or s_targets:
        return f_targets == s_targets
    return f_args == s_args


def _artifact_produced_by_trace(trace_args: Mapping[str, Any], verified_artifacts: List[Dict[str, Any]]) -> bool:
    """RC-03: Check that a subsequent fallback trace actually corresponds to a verified artifact of this run."""
    t_args = dict(trace_args or {})
    t_path = t_args.get("path") or t_args.get("filename") or t_args.get("output_path")
    t_fid = t_args.get("file_id")
    if t_path:
        return any(str(v.get("path") or "") == str(t_path) for v in verified_artifacts)
    if t_fid:
        return any(str(v.get("file_id") or "") == str(t_fid) for v in verified_artifacts)
    return False


def verify_actual_delivery(
    state: AgentState,
    *,
    shared_runtime: Any = None,
    backing_store: Any = None,
) -> DeliveryVerdict:
    """Common Actual Delivery Hard Gate executed inside AgentRunner._run_loop() (G-04)."""
    if shared_runtime is not None and getattr(shared_runtime, "pending_approval", None) is not None:
        return DeliveryVerdict(
            status="awaiting_approval",
            partial=False,
            outcome="awaiting_human_approval",
            reasons=["awaiting_approval"],
        )
    if state.status == "cancelled":
        return DeliveryVerdict(status="cancelled", partial=False, outcome="cancelled")

    # 1. Verify every written artifact via byte read-back, SHA-256, run_id binding, and format floor
    candidates = list(getattr(shared_runtime, "written_artifacts", ()) or ()) if shared_runtime is not None else []
    store = backing_store if backing_store is not None else getattr(shared_runtime, "office", None)
    verified_artifacts: List[Dict[str, Any]] = []
    artifact_errors: List[str] = []
    for art in candidates:
        art_run_id = art.get("run_id")
        if art_run_id is not None and str(art_run_id) != str(state.run_id):
            target = art.get("path") or art.get("file_id") or art.get("artifact_id") or "unknown"
            artifact_errors.append(f"artifact_run_id_mismatch:{target}")
            continue
        ver, err = _read_backing_artifact(
            art,
            backing_store=store,
            workspace_id=state.workspace_id,
            execution_scope=state.execution_scope,
        )
        if err:
            artifact_errors.append(err)
        elif ver is not None:
            ver.setdefault("run_id", state.run_id)
            verified_artifacts.append(ver)
    if artifact_errors:
        return DeliveryVerdict(
            status="failed",
            partial=False,
            outcome="artifact_verification_failed",
            reasons=artifact_errors,
            verified_artifacts=verified_artifacts,
        )

    # 2. A2-04 / Amendment §1: Combine explicit caller required_artifacts (never droppable by LLM)
    # with any structured LLM-declared inferred_required_artifacts (zero regex/keyword hardcoding).
    effective_required: List[Dict[str, Any]] = []
    for item in list(getattr(state, "required_artifacts", ()) or ()):
        if isinstance(item, Mapping):
            effective_required.append(dict(item))
    for item in list(getattr(state, "inferred_required_artifacts", ()) or ()):
        if isinstance(item, Mapping):
            effective_required.append(dict(item))
    # Also accept structured delivery_contract metadata if populated in shared_context or emitted by the LLM
    sc_contract = (getattr(state, "shared_context", None) or {}).get("delivery_contract")
    if isinstance(sc_contract, Mapping):
        for item in sc_contract.get("required_artifacts") or ():
            if isinstance(item, Mapping):
                effective_required.append(dict(item))
    llm_required, contract_errors = _extract_llm_delivery_contract(state)
    if contract_errors:
        return DeliveryVerdict(
            status="failed",
            partial=False,
            outcome="delivery_contract_invalid",
            reasons=contract_errors,
            verified_artifacts=verified_artifacts,
        )
    for item in llm_required:
        effective_required.append(item)

    missing_required: List[str] = []
    for req in effective_required:
        _FMT_ALIASES = {"markdown": "md", "text": "txt", "yaml": "yml"}
        raw_req_path = req.get("path")
        req_path = str(raw_req_path).strip().lstrip("/") if raw_req_path else None
        req_fmt = (req.get("format") or "").strip().lower().lstrip(".")
        req_fmt = _FMT_ALIASES.get(req_fmt, req_fmt)
        if not req_fmt and req_path and "." in req_path:
            req_fmt = req_path.rsplit(".", 1)[-1].lower()
            req_fmt = _FMT_ALIASES.get(req_fmt, req_fmt)
        matched = any(
            str(v.get("run_id") or state.run_id) == str(state.run_id)
            and (not req_path or str(v.get("path") or "").strip().lstrip("/") == req_path)
            and (
                not req_fmt
                or _FMT_ALIASES.get((v.get("format") or "").strip().lower().lstrip("."), (v.get("format") or "").strip().lower().lstrip(".")) == req_fmt
            )
            for v in verified_artifacts
        )
        if not matched:
            missing_required.append(f"required_artifact_missing:{req_path or req_fmt or 'unspecified'}")
    if missing_required:
        return DeliveryVerdict(
            status="failed",
            partial=False,
            outcome="required_artifact_missing",
            reasons=missing_required,
            verified_artifacts=verified_artifacts,
        )

    # 3. Generic zero-hit retrieval detection (ZERO hardcoded tool names!)
    tool_messages = [m for m in state.messages if m.role == "tool"]
    parsed_outputs: List[Tuple[str, Any]] = []
    for msg in tool_messages:
        try:
            parsed_outputs.append((msg.name or "", json.loads(msg.content or "{}")))
        except Exception:  # noqa: BLE001
            parsed_outputs.append((msg.name or "", msg.content))

    retrieval_outputs = [
        (name, val) for name, val in parsed_outputs
        if isinstance(val, dict) and not val.get("error") and "hit_count" in val
    ]
    retrieval_names = {name for name, _ in retrieval_outputs}
    non_retrieval_success = [
        t for t in state.traces if t.status == "completed" and t.tool_name not in retrieval_names
    ]
    if retrieval_outputs and not non_retrieval_success and all(val.get("hit_count") == 0 for _, val in retrieval_outputs):
        return DeliveryVerdict(
            status="completed",
            partial=True,
            outcome="no_results",
            reasons=["no_results"],
            verified_artifacts=verified_artifacts,
        )

    # 4. RC-03: Requirement-bound unrecovered tool failure check (ZERO hardcoded tool/benchmark names!)
    # A failed operation is recovered ONLY if:
    # (a) the same tool subsequently completed on the SAME target/arguments (retry recovery), OR
    # (b) a subsequent DIFFERENT fallback tool produced a verified artifact of THIS run that
    #     corresponds to that fallback call (never an unrelated pre-existing artifact or mismatched path).
    tool_results = {m.tool_call_id: m.content for m in tool_messages if getattr(m, "tool_call_id", None)}
    scope_limited: List[str] = []
    for idx, tr in enumerate(state.traces):
        if tr.status != "failed":
            continue
        if _scope_limited_lookup(tr, tool_results.get(tr.tool_call_id), shared_runtime):
            scope_limited.append(tr.error_code or "scope_limited")
            continue
        subsequent = state.traces[idx + 1 :]
        # DC-02: a failed read with a correctable argument code is recovered by the same tool only under the
        # same evidence contract as any other read: the later result must carry content of that target.
        read_fix = tr.error_code in _CORRECTABLE_READ_CODES and _is_read_tool(shared_runtime, tr.tool_name)
        # INT01-R1 REG-01: DC-02 is a file-content rule. It applies when the failed call named a file or the
        # tool's schema takes one (a missing target stays file-bound). A read-only tool with no file target in
        # its schema (a scoped search) is recovered only by the same tool completing with corrected arguments
        # (RC-03) AND returning a tool result; a different tool or an empty result never recovers it.
        file_bound = read_fix and (bool(_read_targets(tr.arguments))
                                   or _declares_file_target(_spec(shared_runtime, tr.tool_name)))
        # FIX-10: a builtin call refused by its read-only preflight had no effect at all, so the same
        # tool completing later with corrected arguments (even a corrected id) recovers it.
        preflight_refused = _preflight_refused(tr, tool_results.get(tr.tool_call_id), shared_runtime)
        same_tool_recovered = any(
            s.status == "completed"
            and s.tool_name == tr.tool_name
            and (preflight_refused or _same_recovery_target(tr.arguments, s.arguments, error_code=tr.error_code))
            and (not read_fix
                 or (_content_read(s, tool_results.get(s.tool_call_id),
                                   _read_targets(s.arguments) or {"_"}, shared_runtime) if file_bound
                     else _has_result(tool_results.get(s.tool_call_id))))
            for s in subsequent
        )
        failed_path = (tr.arguments or {}).get("path") or (tr.arguments or {}).get("filename") or (tr.arguments or {}).get("output_path")
        fallback_artifact_recovered = False
        if verified_artifacts:
            for s in subsequent:
                if s.status != "completed" or s.tool_name == tr.tool_name:
                    continue
                if not _artifact_produced_by_trace(s.arguments, verified_artifacts):
                    continue
                # If the failed call targeted a specific file path, an unrelated path does NOT recover it
                # unless explicit required_artifacts were already declared & fully satisfied above.
                s_path = (s.arguments or {}).get("path") or (s.arguments or {}).get("filename") or (s.arguments or {}).get("output_path")
                if failed_path and s_path and str(failed_path) != str(s_path) and not effective_required:
                    continue
                fallback_artifact_recovered = True
                break
        if not (same_tool_recovered or fallback_artifact_recovered
                or _read_recovered(tr, subsequent, shared_runtime, tool_results)
                or _restore_stall_recovered(tr, tool_results.get(tr.tool_call_id), subsequent)):
            return DeliveryVerdict(
                status="failed",
                partial=False,
                outcome="tool_failed_unrecovered",
                reasons=[tr.error_code or f"tool_failed:{tr.tool_name}"],
                verified_artifacts=verified_artifacts,
            )

    # 5. Grounded final answer required
    if not (state.final_answer or "").strip():
        return DeliveryVerdict(status="failed", partial=False, outcome="empty_answer", reasons=["empty_answer"])
    if scope_limited:
        return DeliveryVerdict(status="completed", partial=True, outcome="scope_incomplete",
                               reasons=sorted(set(scope_limited)), verified_artifacts=verified_artifacts)

    if runtime_reasons := getattr(state, "runtime_partial_reasons", {}):
        reasons = list(runtime_reasons)
        return DeliveryVerdict(status="partial", partial=True, outcome=reasons[0], reasons=reasons,
                               verified_artifacts=verified_artifacts)

    return DeliveryVerdict(
        status="completed",
        partial=False,
        outcome="delivered",
        verified_artifacts=verified_artifacts,
    )
