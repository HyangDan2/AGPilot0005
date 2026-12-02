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
                 "argument_names": sorted(str(key) for key in (row.get("arguments") or {}).keys())[:12]}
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
        self._lock = threading.Lock()

    # -- state --------------------------------------------------------------------------
    def _state(self) -> Dict[str, Any]:
        if not self.path.is_file():
            return {"proposals": {}, "seen": {}}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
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
        proposal = self.get(proposal_id, owner)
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
        self.get(proposal_id, owner)
        with self._lock:
            state = self._state()
            state["proposals"][proposal_id].update(status="rejected", rejected_at=time.time())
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
