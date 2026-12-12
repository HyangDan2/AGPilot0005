"""HF02-B3 as a deterministic Evidence Integrity Validator (WO-B01-S03 U3.4, Contract Lock §6, PO C-4).

Runs once on a finished run's final answer and the evidence that run actually retrieved. It checks
every workspace citation the answer uses:

* ``not_retrieved_in_run``  the citation id is not in any tool result of this run;
* ``citation_not_found``    the citation record does not exist (in the cited workspace);
* ``chunk_not_found``       the referenced chunk does not exist;
* ``page_mismatch``         the page the run reported is not the chunk's page;
* ``stale_revision``        the cited file revision is no longer the file's current revision;
* ``unauthorized_scope``    the citation belongs to a workspace this run was not authorized for.

It never changes the answer, never dispatches a model call, never calls a tool and never writes an
answer. A failed validation is recorded through the existing claim-check / partial-status contract
(a run with an invalid citation is not a verified success). No evaluator LLM is involved.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

VALIDATOR = "b3-evidence-integrity-v1"
_CITE = re.compile(r"\bcit_[a-f0-9]{4,}\b")


def cited_ids(answer: str) -> List[str]:
    seen: List[str] = []
    for match in _CITE.findall(answer or ""):
        if match not in seen:
            seen.append(match)
    return seen


def _walk(value: Any, out: Dict[str, Dict[str, Any]]) -> None:
    if isinstance(value, dict):
        cid = value.get("citation_id")
        if isinstance(cid, str) and _CITE.fullmatch(cid):
            record = out.setdefault(cid, {})
            for key in ("chunk_id", "file_id", "file_revision", "page_number", "workspace_id"):
                if value.get(key) is not None and key not in record:
                    record[key] = value[key]
        for child in value.values():
            _walk(child, out)
    elif isinstance(value, list):
        for child in value:
            _walk(child, out)


def run_evidence(messages: Iterable[Any]) -> Dict[str, Dict[str, Any]]:
    """Citations carried by successful tool results after the run's last user message."""

    items = list(messages or [])
    last_user = max((i for i, m in enumerate(items) if getattr(m, "role", None) == "user"), default=-1)
    found: Dict[str, Dict[str, Any]] = {}
    for message in items[last_user + 1:]:
        if getattr(message, "role", None) != "tool":
            continue
        try:
            payload = json.loads(getattr(message, "content", "") or "")
        except ValueError:
            continue
        if not isinstance(payload, dict) or payload.get("status") not in (None, "ok") or payload.get("error"):
            continue
        result = payload.get("result", payload)
        records: Dict[str, Dict[str, Any]] = {}
        _walk(result, records)
        ws = result.get("workspace_id") if isinstance(result, dict) else None
        for cid, record in records.items():
            if ws and "workspace_id" not in record:
                record["workspace_id"] = ws
            found.setdefault(cid, record)
    return found


def existing_workspace_store() -> Optional[Any]:
    """The workspace store if the runtime already exists — the validator never builds one."""

    from app.workspace import runtime as workspace_runtime

    current = workspace_runtime._RUNTIME
    return current.manager.store if current is not None else None


def authorized_workspaces(state: Any) -> Set[str]:
    """The bound workspace plus the workspaces this run's own tool calls named (each was scope-checked
    by the dispatcher before it ran). A result that claims any other workspace is out of scope."""

    allowed = {ws for ws in (getattr(state, "workspace_id", None),) if ws}
    items = list(getattr(state, "messages", None) or [])
    last_user = max((i for i, m in enumerate(items) if getattr(m, "role", None) == "user"), default=-1)
    for message in items[last_user + 1:]:
        for call in getattr(message, "tool_calls", None) or []:
            try:
                args = json.loads(call.function.arguments or "{}")
            except (ValueError, AttributeError):
                continue
            if isinstance(args, dict) and isinstance(args.get("workspace_id"), str):
                allowed.add(args["workspace_id"])
    return allowed


def validate(answer: str, messages: Iterable[Any], *, store: Optional[Any],
             authorized_workspaces: Set[str]) -> Dict[str, Any]:
    cited = cited_ids(answer)
    evidence = run_evidence(messages)
    findings: List[Dict[str, Any]] = []
    unverified: List[str] = []
    for cid in cited:
        record = evidence.get(cid)
        if record is None:
            findings.append({"citation_id": cid, "code": "not_retrieved_in_run"})
            continue
        ws = record.get("workspace_id")
        if ws is not None and ws not in authorized_workspaces:
            findings.append({"citation_id": cid, "code": "unauthorized_scope"})
            continue
        if store is None or ws is None:
            unverified.append(cid)
            continue
        citation = store.get_citation(ws, cid)
        if citation is None:
            findings.append({"citation_id": cid, "code": "citation_not_found"})
            continue
        if citation.get("workspace_id") != ws:
            findings.append({"citation_id": cid, "code": "unauthorized_scope"})
            continue
        current = store.get_file(ws, citation["file_id"])
        if current is None or int(current.get("revision") or 0) != int(citation["file_revision"]):
            findings.append({"citation_id": cid, "code": "stale_revision"})
            continue
        chunk = store.get_chunk(citation["chunk_id"])
        if chunk is None:
            findings.append({"citation_id": cid, "code": "chunk_not_found"})
            continue
        reported_page = record.get("page_number")
        if reported_page is not None and chunk.get("page_number") is not None and int(reported_page) != int(chunk["page_number"]):
            findings.append({"citation_id": cid, "code": "page_mismatch"})
            continue
    verdict = ("no_citations" if not cited else "invalid" if findings else "unverified" if unverified else "valid")
    return {"validator": VALIDATOR, "verdict": verdict, "cited": cited, "findings": findings,
            "unverified": unverified, "model_calls": 0, "answer_replaced": False}


def apply(state: Any, store_provider: Callable[[], Any]) -> Dict[str, Any]:
    """Validate a finished run and record the outcome; the answer text is never touched."""

    store = None
    if cited_ids(getattr(state, "final_answer", "") or ""):
        try:
            store = store_provider()
        except Exception:  # the validator records 'unverified'; it never fails the run itself
            store = None
    authorized = authorized_workspaces(state)
    report = validate(getattr(state, "final_answer", "") or "", getattr(state, "messages", None),
                      store=store, authorized_workspaces=authorized)
    if getattr(state, "context_report", None) is not None:
        state.context_report["grounded_synthesis"] = report
    if report["verdict"] == "invalid":
        checks = list(getattr(state, "claim_checks", None) or [])
        checks.append({"code": "citation_integrity_failed", "findings": report["findings"]})
        state.claim_checks = checks
        if state.status == "completed":
            state.status = "partial"
    return report
