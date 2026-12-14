"""WO-R33 WP-03: learn a reusable workspace skill from a verified run.

Procedure (every step is visible in the proposal record)::

    verify   the run finished and has successful tool calls (nothing is learned from a failure)
    extract  a model turn (task_instructions, reasoning off) turns the request + tool sequence into
             a skill outline; argument *values* never leave the run, only argument names
    dedupe   name clashes get a new name, similar skills are listed (Library and workspace)
    propose  SKILL.md text + diff + validation, stored as a proposal
    approve  a human approves -> .agcore/skills/<name>/SKILL.md is created (never overwritten)
    refresh  the workspace skill catalog is rebuilt and the skill is confirmed as registered

A completion-time suggestion is offered once per run fingerprint: proposing, approving or
dismissing marks it as seen.  The Library is never modified by learning.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from app.library.definitions import validate_item
from app.library.project import ProjectError, _similarity
from app.library.secret_scan import find_secrets

__all__ = ["SkillLearning", "LearningError", "get_skill_learning", "LEARN_INTENT"]

#: Natural-language request to learn (the HD2AI composer offers /learn on a match, AGCore accepts both).
LEARN_INTENT = re.compile(r"(스킬로\s*(저장|만들|등록)|이\s*(작업|방법)을?\s*(기억|학습)|learn\s+this|save\s+(this\s+)?as\s+a\s+skill)", re.I)

_TASK = (
    "You turn one successfully completed assistant task into a reusable skill for the same project. "
    "Answer with ONE JSON object only (no prose, no code fence) with keys: "
    "name (kebab-case, 3-40 chars, describes the job), description (one sentence, Korean), "
    "when_to_use (one sentence, Korean), steps (3-8 short imperative Korean steps that reproduce the job, "
    "naming the tools in the order they were used), checks (1-4 Korean checks that confirm the result). "
    "Use only the tools listed. Never include file contents, personal data, credentials or values from the arguments."
)


class LearningError(RuntimeError):
    def __init__(self, code: str, detail: str = "", *, status: int = 400, **context: Any) -> None:
        self.code = code
        self.status = status
        self.context = context
        super().__init__(f"{code}: {detail}" if detail else code)


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return cleaned[:40].strip("-")


def run_evidence(trace_rows: List[Mapping[str, Any]]) -> Dict[str, Any]:
    ok = [row for row in trace_rows if row.get("status") == "completed"]
    sequence = []
    for row in ok:
        entry = {"tool": str(row.get("tool_name") or row.get("capability") or ""),
                 "argument_names": sorted(str(key) for key in (row.get("arguments") or {}))[:12]}
        if entry["tool"] and (not sequence or sequence[-1] != entry):
            sequence.append(entry)
    return {"successful_calls": len(ok), "failed_calls": len(trace_rows) - len(ok), "sequence": sequence}


class SkillLearning:
    def __init__(self, project: Any, *, state_path: Optional[str] = None, gateway_factory: Any = None) -> None:
        self.project = project
        if state_path is None:
            from app.config import STATE_DIR

            state_path = str(Path(STATE_DIR) / "learning" / "state.json")
        self.path = Path(state_path)
        self._gateway_factory = gateway_factory
        self._lock = threading.RLock()

    # -- state --------------------------------------------------------------------------
    def _state(self, *, strict: bool = False) -> Dict[str, Any]:
        if not self.path.is_file():
            return {"proposals": {}, "seen": {}}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            if strict:
                raise LearningError("learning_state_unavailable", status=503) from exc
            return {"proposals": {}, "seen": {}}

    def _save(self, state: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    @staticmethod
    def fingerprint(workspace_id: str, request: str, evidence: Mapping[str, Any]) -> str:
        tools = "|".join(item["tool"] for item in evidence.get("sequence", []))
        normalized = re.sub(r"\s+", " ", (request or "").strip().lower())[:400]
        return hashlib.sha256(f"{workspace_id}\0{tools}\0{normalized}".encode("utf-8")).hexdigest()[:24]

    # -- eligibility --------------------------------------------------------------------
    def suggestion(self, *, workspace_id: str, owner: str, request: str, status: str,
                   traces: List[Mapping[str, Any]]) -> Dict[str, Any]:
        evidence = run_evidence(traces)
        fingerprint = self.fingerprint(workspace_id, request, evidence)
        if status not in ("completed", "partial"):
            return {"eligible": False, "reason": "run_not_completed", "fingerprint": fingerprint}
        if evidence["successful_calls"] < 2:
            return {"eligible": False, "reason": "too_few_verified_steps", "fingerprint": fingerprint}
        if fingerprint in self._state()["seen"].get(f"{owner}/{workspace_id}", []):
            return {"eligible": False, "reason": "already_offered", "fingerprint": fingerprint}
        return {"eligible": True, "fingerprint": fingerprint, "evidence": evidence}

    def mark_seen(self, workspace_id: str, owner: str, fingerprint: str) -> None:
        with self._lock:
            state = self._state()
            seen = state.setdefault("seen", {}).setdefault(f"{owner}/{workspace_id}", [])
            if fingerprint not in seen:
                seen.append(fingerprint)
                del seen[:-500]
            self._save(state)

    # -- proposal -----------------------------------------------------------------------
    async def propose(self, *, workspace_id: str, scope: Any, run: Mapping[str, Any], hint: str = "",
                      existing_skills: List[Mapping[str, Any]]) -> Dict[str, Any]:
        owner = str(getattr(scope, "owner_id", "") or "")
        access = self.project.access(workspace_id, scope)
        if not access["writable"]:
            raise LearningError("project_read_only", access["limitation"], status=409)
        traces = list(run.get("traces") or [])
        evidence = run_evidence(traces)
        if run.get("status") not in ("completed", "partial"):
            raise LearningError("nothing_verified_to_learn", "the run did not complete", status=409)
        if evidence["successful_calls"] < 1:
            raise LearningError("nothing_verified_to_learn", "the run has no successful tool call", status=409)
        request = str(run.get("request") or "")
        fingerprint = self.fingerprint(workspace_id, request, evidence)
        outline, extractor = await self._extract(scope, request, str(run.get("answer") or ""), evidence, hint)
        name = _slug(outline.get("name") or "") or _slug(hint) or "learned-skill"
        if len(name) < 3:
            name = f"learned-{name or 'skill'}"
        taken = {str(item.get("name")) for item in existing_skills}
        renamed_from = None
        if name in taken:
            renamed_from = name
            suffix = 2
            while f"{name}-{suffix}" in taken:
                suffix += 1
            name = f"{name}-{suffix}"
        description = str(outline.get("description") or hint or request)[:200].replace("\n", " ")
        similar = [{"name": item.get("name"), "description": item.get("description"),
                    "similarity": round(_similarity(description, str(item.get("description") or "")), 3)}
                   for item in existing_skills]
        similar = [item for item in similar if item["similarity"] >= 0.45]
        text = render_skill(name, description, outline, evidence, request=request, run_id=str(run.get("run_id") or ""))
        findings = find_secrets(text)
        if findings:
            raise LearningError("credential_not_allowed", ", ".join(findings), status=422)
        report = validate_item("skills", name, {"SKILL.md": text})
        proposal = {
            "proposal_id": f"lrn_{uuid.uuid4().hex[:12]}", "status": "proposed", "workspace_id": workspace_id,
            "owner": owner, "created_at": time.time(), "run_id": run.get("run_id"), "fingerprint": fingerprint,
            "name": name, "renamed_from": renamed_from, "path": f".agcore/skills/{name}/SKILL.md", "text": text,
            "diff": "".join(difflib.unified_diff([], text.splitlines(keepends=True), fromfile="/dev/null",
                                                 tofile=f".agcore/skills/{name}/SKILL.md")),
            "validation": dict(report), "similar": similar, "evidence": evidence, "extractor": extractor,
            "steps": ["verify", "extract", "dedupe", "propose"],
        }
        with self._lock:
            state = self._state()
            state["proposals"][proposal["proposal_id"]] = proposal
            seen = state.setdefault("seen", {}).setdefault(f"{owner}/{workspace_id}", [])
            if fingerprint not in seen:
                seen.append(fingerprint)
            self._save(state)
        return proposal

    async def _extract(self, scope: Any, request: str, answer: str, evidence: Mapping[str, Any], hint: str):
        tools = ", ".join(item["tool"] for item in evidence["sequence"])
        payload = (f"사용자 요청: {request[:1200]}\n추가 지시: {hint[:400]}\n사용한 도구 순서: {tools}\n"
                   f"도구별 인자 이름: {json.dumps(evidence['sequence'], ensure_ascii=False)[:1500]}\n"
                   f"최종 답변 요약(앞부분): {answer[:800]}")
        gateway = None
        try:
            gateway = self._gateway_factory(scope) if self._gateway_factory else _default_gateway(scope)
        except Exception:  # noqa: BLE001
            gateway = None
        if gateway is not None:
            try:
                from app.gateway.client import GatewayMessage

                reply = await gateway.complete(messages=[GatewayMessage(role="user", content=payload)],
                                               task_instructions=_TASK, reasoning_effort="off", temperature=0.1,
                                               max_tokens=900, timeout_seconds=90)
                outline = _parse_json(getattr(reply, "content", "") or "")
                if outline:
                    return outline, "model"
            except Exception:  # noqa: BLE001 - fall back to the deterministic outline
                pass
        steps = [f"{item['tool']} 도구를 사용합니다 (인자: {', '.join(item['argument_names']) or '없음'})."
                 for item in evidence["sequence"]]
        return {"name": hint or request[:40], "description": (hint or request)[:200], "when_to_use": request[:200],
                "steps": steps, "checks": ["결과 파일이나 답변이 요청을 충족하는지 확인합니다."]}, "deterministic"

    def capture_s05(self, state) -> None:
        from app.library.learning_s05 import digest, experience

        if state.execution_scope is None or not state.workspace_id or state.parent_run_id is not None:
            return
        if state.status not in {"completed", "partial", "failed", "cancelled"}:
            return
        self.project.access(state.workspace_id, state.execution_scope)
        captured = experience(state)
        captured["digest"] = digest(captured)
        captured["status"] = "CAPTURED"
        with self._lock:
            storage = self._state(strict=True)
            experiences = storage.setdefault("experiences", {})
            if state.run_id not in experiences:
                experiences[state.run_id] = captured
                self._save(storage)

    def list_s05_experiences(self, workspace_id, scope) -> list[dict]:
        from app.library.learning_s05 import identity

        self.project.access(workspace_id, scope)
        expected = identity(scope, workspace_id)
        return [item for item in self._state(strict=True).get("experiences", {}).values() if item["scope"] == expected]

    def s05_propose(self, workspace_id, scope, run_id, kind="skills") -> dict:
        from app.library.learning_s05 import PREFIX, candidate_checksum, digest, workflow_candidate

        source = next((item for item in self.list_s05_experiences(workspace_id, scope) if item["run_id"] == run_id), None)
        if source is None or source["outcome"] not in {"completed", "recovered"}:
            raise LearningError("nothing_verified_to_learn", status=409)
        provided = {key: val for key, val in source.items() if key not in {"digest", "status"}}
        if digest(provided) != source["digest"]:
            raise LearningError("learning_source_tampered", status=409)
        evidence = run_evidence(source["traces"])
        if not evidence["successful_calls"] or not source["tool_revisions"]:
            raise LearningError("nothing_verified_to_learn", status=409)
        fingerprint = digest({
            "scope": source["scope"], "kind": kind, "revisions": source["tool_revisions"],
            "sequence": [(row["tool"], row["arguments"], row["status"], row["error"]) for row in source["traces"]],
        })
        name = f"{PREFIX}{fingerprint[:16]}"
        family = digest({"scope": source["scope"], "kind": kind,
                         "tools": [row["tool"] for row in source["traces"] if row["status"] == "completed"]})
        with self._lock:
            storage = self._state(strict=True)
            proposals = storage.setdefault("proposals", {})
            if name in proposals:
                return self.get_scoped(name, scope, workspace_id=workspace_id)
            if kind == "workflows":
                text = json.dumps(workflow_candidate(name, source), ensure_ascii=False, indent=2)
                filename = f"{name}.json"
            else:
                outline = {"steps": [f"Review the current inputs and contract of {item['tool']}."
                                     for item in evidence["sequence"]],
                           "checks": ["Verify actual results and their provenance."]}
                text = render_skill(name, "Scoped procedure from observed tool contracts.", outline, evidence,
                                    request="", run_id=run_id)
                filename = "SKILL.md"
            report = validate_item(kind, name, {filename: text})
            if not report.ok or find_secrets(text):
                raise LearningError("learning_candidate_invalid", status=422)
            record = {
                "proposal_id": name, "name": name, "kind": kind, "policy": "s05",
                **source["scope"], "status": "DRAFT", "run_id": run_id, "text": text,
                "evidence": {"source_digest": source["digest"], "tool_revisions": source["tool_revisions"]},
                "extractor": "trajectory_metadata", "validation": dict(report),
                "revision": candidate_checksum(kind, name, text), "family": family, "created_at": time.time(),
                "evaluation": None, "promotion": None,
            }
            proposals[name] = record
            self._save(storage)
            return record

    def get_scoped(self, proposal_id, scope, *, workspace_id=None) -> dict:
        from app.library.learning_s05 import identity

        proposal = self.get(proposal_id, str(scope.owner_id))
        if proposal.get("policy") == "s05":
            expected = identity(scope, workspace_id or proposal["workspace_id"])
            if any(proposal.get(key) != value for key, value in expected.items()):
                raise LearningError("proposal_not_found", status=404)
            self.project.access(proposal["workspace_id"], scope)
        return proposal

    def begin_s05_evaluation(self, proposal_id, scope, revision) -> dict:
        from app.library.learning_s05 import candidate_checksum, digest
        from app.workflow.omni import get_omni_bridge

        with self._lock:
            proposal = self.get_scoped(proposal_id, scope)
            if proposal.get("policy") != "s05" or proposal.get("revision") != revision:
                raise LearningError("learning_revision_conflict", status=409)
            if proposal["status"] not in {"DRAFT", "EVALUATING"}:
                raise LearningError("proposal_not_open", status=409)
            storage = self._state(strict=True)
            record = storage["proposals"][proposal_id]
            kind, text = record["kind"], record["text"]
            path = self.project.item_path(kind, proposal_id)
            structural = validate_item(kind, proposal_id, {path.rsplit("/", 1)[-1]: text})
            source = storage.get("experiences", {}).get(record["run_id"]) or {}
            source_snapshot = {key: value for key, value in source.items() if key not in {"digest", "status"}}
            bridge = get_omni_bridge(create=True)
            checks = {
                "schema": structural.ok,
                "candidate_integrity": revision == candidate_checksum(kind, proposal_id, text) and not find_secrets(text),
                "provenance": digest(source_snapshot) == source.get("digest") == record["evidence"]["source_digest"],
                "contracts": bool(bridge and all(
                    (spec := bridge.registry.get(name)) is not None and spec.revision_digest() == expected
                    for name, expected in record["evidence"]["tool_revisions"].items()
                )),
            }
            record["preflight"] = checks
            record["status"] = "EVALUATING" if all(checks.values()) else "REJECTED"
            self._save(storage)
            return record

    def record_s05_evaluation(self, proposal_id, scope, revision, cases) -> dict:
        """Trusted evaluator result intake. No HTTP endpoint accepts an externally supplied verdict."""
        from dataclasses import asdict

        from app.library.learning_s05 import digest, eligible_evaluation

        with self._lock:
            proposal = self.get_scoped(proposal_id, scope)
            if (proposal.get("status") != "EVALUATING" or proposal.get("revision") != revision
                    or not proposal.get("preflight") or not all(proposal["preflight"].values())):
                raise LearningError("learning_revision_conflict", status=409)
            storage = self._state(strict=True)
            record = storage["proposals"][proposal_id]
            if not all(case.real_provider for case in cases):
                return record
            observed = [asdict(case) for case in cases]
            record["evaluation"] = {"revision": revision, "digest": digest(observed), "cases": observed}
            record["status"] = "APPROVAL_PENDING" if eligible_evaluation(cases) else "REJECTED"
            self._save(storage)
            return record

    def s05_item_active(self, workspace_id, scope, kind, item_id, checksum) -> bool:
        from app.library.learning_s05 import identity

        proposal = self._state(strict=True).get("proposals", {}).get(item_id)
        if not (proposal and proposal.get("kind") == kind and proposal.get("status") == "ACTIVE"
                and proposal.get("revision") == checksum and proposal.get("promotion")
                and all(proposal.get(key) == val for key, val in identity(scope, workspace_id).items())):
            return False
        from app.workflow.omni import get_omni_bridge

        bridge = get_omni_bridge()
        return bool(bridge and all(
            (spec := bridge.registry.get(name)) is not None and spec.revision_digest() == expected
            for name, expected in proposal["evidence"]["tool_revisions"].items()
        ))

    def approve_s05(self, proposal_id, scope, *, expected_revision, restore_previous=False) -> dict:
        from app.library.learning_s05 import EvaluationCase, candidate_checksum, digest, eligible_evaluation
        from app.workflow.omni import get_omni_bridge
        from app.workflow.safety import ensure_human_approver

        ensure_human_approver(scope)
        with self._lock:
            proposal = self.get_scoped(proposal_id, scope)
            permitted_status = "RETIRED" if restore_previous else "APPROVAL_PENDING"
            if proposal.get("policy") != "s05" or proposal.get("status") != permitted_status:
                raise LearningError("learning_evaluation_required", status=409)
            if restore_previous and not proposal.get("promotion"):
                raise LearningError("learning_evaluation_required", status=409)
            kind, revision = proposal["kind"], proposal["revision"]
            if revision != expected_revision or revision != candidate_checksum(kind, proposal_id, proposal["text"]):
                raise LearningError("learning_revision_conflict", status=409)
            evidence = proposal.get("evaluation") or {}
            observed = evidence.get("cases", [])
            if (evidence.get("revision") != revision or evidence.get("digest") != digest(observed)
                    or not eligible_evaluation([EvaluationCase(**case) for case in observed])):
                raise LearningError("learning_evaluation_required", status=409)
            bridge = get_omni_bridge(create=True)
            for name, expected in proposal["evidence"]["tool_revisions"].items():
                spec = bridge.registry.get(name)
                if spec is None or spec.revision_digest() != expected:
                    raise LearningError("learning_tool_contract_stale", status=409)
            workspace_id = proposal["workspace_id"]
            project = self.project
            path = project.item_path(kind, proposal_id)
            existing = project.read(workspace_id, scope, path)
            saved = project.save_item(workspace_id, scope, kind, proposal_id, proposal["text"], draft=True,
                                      expected_content_hash=existing["content_hash"] if existing else None)
            project.set_item_enabled(workspace_id, scope, kind, proposal_id, enabled=True,
                                     expected_content_hash=saved["content_hash"], learning_promotion=True)
            storage = self._state(strict=True)
            record = storage["proposals"][proposal_id]
            for previous in storage["proposals"].values():
                if previous.get("family") == record["family"] and previous.get("status") == "ACTIVE":
                    previous["status"] = "RETIRED"
                    previous["retired_at"] = time.time()
            record["status"] = "ACTIVE"
            promotion = {"revision": revision, "evaluation": evidence["digest"],
                         "owner": scope.owner_id, "time": time.time(), "restored": restore_previous}
            record.setdefault("promotion_history", []).append(promotion)
            record["promotion"] = promotion
            self._save(storage)
            return record

    # -- decisions ----------------------------------------------------------------------
    def get(self, proposal_id: str, owner: str) -> Dict[str, Any]:
        proposal = self._state()["proposals"].get(proposal_id)
        if not proposal or proposal.get("owner") != owner:
            raise LearningError("proposal_not_found", proposal_id, status=404)
        return proposal

    def list(self, workspace_id: str, owner: str) -> List[Dict[str, Any]]:
        return [item for item in self._state()["proposals"].values()
                if item.get("workspace_id") == workspace_id and item.get("owner") == owner]

    def approve(self, proposal_id: str, scope: Any, *, text: Optional[str] = None, refresh: Any = None) -> Dict[str, Any]:
        owner = str(getattr(scope, "owner_id", "") or "")
        proposal = self.get_scoped(proposal_id, scope)
        if proposal.get("policy") == "s05":
            raise LearningError("learning_evaluation_required", status=409)
        if proposal["status"] != "proposed":
            raise LearningError("proposal_not_open", proposal["status"], status=409)
        final = text if text is not None else proposal["text"]
        report = validate_item("skills", proposal["name"], {"SKILL.md": final})
        if not report.ok:
            raise LearningError("validation_failed", "; ".join(report["errors"][:5]), status=422, report=dict(report))
        try:
            written = self.project.write(proposal["workspace_id"], scope, proposal["path"], final, create_only=True)
        except ProjectError as exc:
            raise LearningError(exc.code, str(exc), status=exc.status) from exc
        registered = refresh(proposal["workspace_id"], scope) if refresh else None
        with self._lock:
            state = self._state()
            record = state["proposals"][proposal_id]
            record.update(status="approved", approved_at=time.time(), edited=text is not None, written=written,
                          steps=[*record.get("steps", []), "approve", "persist", "refresh"])
            record["registered"] = registered
            self._save(state)
        return record

    def reject(self, proposal_id: str, scope: Any) -> Dict[str, Any]:
        owner = str(getattr(scope, "owner_id", "") or "")
        proposal = self.get_scoped(proposal_id, scope)
        if proposal.get("policy") == "s05":
            from app.workflow.safety import ApprovalError, ensure_human_approver

            try:
                ensure_human_approver(scope)
            except ApprovalError as exc:
                raise LearningError(exc.code, status=403) from exc
        with self._lock:
            state = self._state(strict=proposal.get("policy") == "s05")
            status = "RETIRED" if proposal["status"] == "ACTIVE" else "REJECTED" if proposal.get("policy") == "s05" else "rejected"
            state["proposals"][proposal_id].update(status=status, rejected_at=time.time())
            self._save(state)
            return state["proposals"][proposal_id]


def render_skill(name: str, description: str, outline: Mapping[str, Any], evidence: Mapping[str, Any], *,
                 request: str, run_id: str) -> str:
    tools = []
    for item in evidence.get("sequence", []):
        if item["tool"] not in tools:
            tools.append(item["tool"])
    steps = [str(step).strip() for step in (outline.get("steps") or []) if str(step).strip()][:8]
    checks = [str(check).strip() for check in (outline.get("checks") or []) if str(check).strip()][:4]
    when = str(outline.get("when_to_use") or "").strip()
    front = {
        "name": name, "version": "1.0.0", "description": description, "scope": "workspace",
        "required_capabilities": tools, "tags": ["learned"],
    }
    import yaml  # PyYAML is a pinned dependency

    lines = ["---", yaml.safe_dump(front, allow_unicode=True, sort_keys=False).strip(), "---",
             f"# {name}", ""]
    if when:
        lines += [f"언제 사용: {when}", ""]
    lines += ["## 절차", *[f"{index}. {step}" for index, step in enumerate(steps or ["요청을 확인합니다."], 1)], ""]
    if checks:
        lines += ["## 확인", *[f"- {check}" for check in checks], ""]
    lines += ["## 출처", f"- 학습한 실행: `{run_id}` (검증된 도구 호출 {evidence.get('successful_calls', 0)}회)",
              f"- 원래 요청(요약): {request[:160].replace(chr(10), ' ')}", ""]
    return "\n".join(lines)


def _parse_json(text: str) -> Optional[Dict[str, Any]]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned[cleaned.find("{"):]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _default_gateway(scope: Any) -> Any:
    from app.gateway.client import gateway_for_service

    return gateway_for_service(getattr(scope, "service_id", None))


_LEARNING: Optional[SkillLearning] = None


def get_skill_learning() -> SkillLearning:
    global _LEARNING
    if _LEARNING is None:
        from app.library.project import get_project_customizations

        _LEARNING = SkillLearning(get_project_customizations())
    return _LEARNING


def set_skill_learning(service: Optional[SkillLearning]) -> None:
    global _LEARNING
    _LEARNING = service
