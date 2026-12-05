"""WO-R33 WP-06: vision-grounded autonomous verification (closed loop, no Computer Use).

    criteria (frozen) → resolve artifact revision → deterministic checks → render & capture
      → vision judge → verdict (GO / NO_GO / UNVERIFIED / NOT_APPLICABLE)
      → [NO_GO and correction allowed] correct (new revision) → re-verify      (≤ max_iterations)

Rules this module enforces
--------------------------
* **Vision alone never yields GO**: every required deterministic criterion must pass too, and a
  visual criterion only passes on page images whose fidelity is real (layout / export / viewport).
* **No renderer or no vision model → UNVERIFIED**, never a guess and never a structured preview.
* **Original revisions are preserved**: a correction writes a *new* revision of the same file
  through the workspace (history keeps the original); the run records both revision numbers.
* **No blind side effects**: the correction is the only step allowed to write, and a correction
  that changed any other file or did not change the artifact stops the loop.
* **Bounded**: max iterations (Library rule, ≤3), total timeout, page and pixel limits, and
  no-progress detection (same failures or same content hash twice).
* Evidence is stored per iteration: artifact id, revision, content hash, render mode, renderer and
  version, fidelity, page numbers, image hashes and files, model id and capability source.
"""
from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import io
import json
import os
import threading
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional

from app.verification.criteria import freeze_criteria

__all__ = ["VerificationService", "VerificationError", "get_verification_service", "VERDICTS"]

VERDICTS = ("GO", "NO_GO", "UNVERIFIED", "NOT_APPLICABLE")
_FIDELITY_OK = {"layout", "export", "viewport"}
_KINDS = {".pdf": "pdf", ".docx": "docx", ".xlsx": "xlsx", ".pptx": "pptx", ".md": "markdown", ".markdown": "markdown",
          ".html": "html", ".htm": "html", ".txt": "text", ".png": "image", ".jpg": "image", ".jpeg": "image",
          ".webp": "image", ".gif": "image", ".csv": "csv", ".json": "json"}

Capture = Callable[[bytes, str, Dict[str, Any], Any], Awaitable[Dict[str, Any]]]
Judge = Callable[[List[Dict[str, Any]], List[Dict[str, Any]], int, Any], Awaitable[Dict[str, Any]]]
Corrector = Callable[[Dict[str, Any], Any], Awaitable[Dict[str, Any]]]


class VerificationError(RuntimeError):
    def __init__(self, code: str, detail: str = "", *, status: int = 400) -> None:
        self.code = code
        self.status = status
        super().__init__(f"{code}: {detail}" if detail else code)


def artifact_verification_applies(path: str) -> bool:
    """Applicability is determined by the staged artifact, independently of renderer availability."""
    return kind_of(path) != "unknown"


def kind_of(name: str) -> str:
    return _KINDS.get(PurePosixPath(name or "").suffix.lower(), "unknown")


# --------------------------------------------------------------------------------------
# AGTools bindings (replaced in tests)
# --------------------------------------------------------------------------------------
async def agtools_capture(data: bytes, name: str, limits: Dict[str, Any], scope: Any) -> Dict[str, Any]:
    from app.api.render import _call

    response = await asyncio.to_thread(
        _call, "POST", "/verification/capture", scope,
        files={"file": (name, data, "application/octet-stream")},
        data={"max_pages": str(limits["max_pages"]), "max_px": str(limits["max_px"])},
    )
    return response.json()


async def agtools_judge(pages: List[Dict[str, Any]], criteria: List[Dict[str, Any]], total: int, scope: Any) -> Dict[str, Any]:
    from app.api.render import _call

    response = await asyncio.to_thread(
        _call, "POST", "/verification/judge", scope,
        json={"pages": pages, "criteria": [{"id": c["id"], "description": c["description"]} for c in criteria],
              "total_pages": total},
        timeout=900,
    )
    return response.json()


class VerificationService:
    def __init__(self, *, root: Optional[str] = None, manager_factory: Any = None, capture: Optional[Capture] = None,
                 judge: Optional[Judge] = None, corrector: Optional[Corrector] = None,
                 rules: Optional[Callable[[str, Any], Any]] = None) -> None:
        if root is None:
            from app.config import STATE_DIR

            root = str(Path(STATE_DIR) / "verification")
        self.root = Path(root)
        self._manager_factory = manager_factory
        self._capture = capture or agtools_capture
        self._judge = judge or agtools_judge
        self._corrector = corrector
        self._rules = rules
        self._lock = threading.Lock()
        self._tasks: Dict[str, asyncio.Task] = {}
        self._active_runs: set[str] = set()

    # -- infrastructure -----------------------------------------------------------------
    def manager(self) -> Any:
        if self._manager_factory is not None:
            return self._manager_factory()
        from app.workspace.runtime import get_runtime

        return get_runtime().manager

    def rule(self, key: str, default: Any) -> Any:
        if self._rules is not None:
            return self._rules(key, default)
        try:
            from app.api.workflow import peek_workflow_service

            service = peek_workflow_service()
            library = getattr(service, "library", None) if service is not None else None
            if library is not None:
                return library.rule_value(key, default)
        except Exception:  # noqa: BLE001
            pass
        return default

    def _path(self, run_id: str) -> Path:
        return self.root / run_id / "run.json"

    def _save(self, record: Mapping[str, Any]) -> None:
        path = self._path(record["run_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _same_scope(record: Mapping[str, Any], scope: Any) -> bool:
        saved = record.get("scope") or {}
        return all(saved.get(key) == str(getattr(scope, key, "") or "")
                   for key in ("tenant_id", "owner_id", "service_id"))

    def load(self, run_id: str, scope: Any) -> Dict[str, Any]:
        if not run_id.startswith("vrf_") or "/" in run_id or ".." in run_id:
            raise VerificationError("verification_not_found", run_id, status=404)
        path = self._path(run_id)
        if not path.is_file():
            raise VerificationError("verification_not_found", run_id, status=404)
        record = json.loads(path.read_text(encoding="utf-8"))
        if not self._same_scope(record, scope):
            raise VerificationError("verification_not_found", run_id, status=404)
        if record['status'] == 'running' and run_id not in self._active_runs and run_id not in self._tasks:
            interrupted = record.get('transaction', {}).get('state') == 'committing'
            record.update(status='finished', verdict='UNVERIFIED',
                          stop_reason='commit_outcome_unknown' if interrupted else 'verification_interrupted')
            if interrupted:
                record['transaction'].update(state='human_review', reason='commit_outcome_unknown')
        return record

    def evidence_file(self, run_id: str, name: str, scope: Any) -> Path:
        self.load(run_id, scope)
        if not name.endswith(".png") or "/" in name or ".." in name:
            raise VerificationError("evidence_not_found", name, status=404)
        path = self.root / run_id / name
        if not path.is_file():
            raise VerificationError("evidence_not_found", name, status=404)
        return path

    def list(self, scope: Any, *, workspace_id: Optional[str] = None, limit: int = 20) -> List[Dict[str, Any]]:
        out = []
        if not self.root.is_dir():
            return out
        for path in sorted(self.root.glob("vrf_*/run.json"), key=lambda item: item.stat().st_mtime, reverse=True):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not self._same_scope(record, scope):
                continue
            if workspace_id and record.get("artifact", {}).get("workspace_id") != workspace_id:
                continue
            out.append({key: record.get(key) for key in ("run_id", "status", "verdict", "artifact", "created_at",
                                                          "finished_at", "iterations_used")})
            if len(out) >= limit:
                break
        return out

    # -- start --------------------------------------------------------------------------
    def create(self, scope: Any, *, workspace_id: str, file_id: str, requirements: str = "",
               definition: Optional[Mapping[str, Any]] = None, auto_correct: bool = False,
               max_iterations: Optional[int] = None, conversation_id: Optional[str] = None) -> Dict[str, Any]:
        manager = self.manager()
        metadata = manager.get_file_metadata(workspace_id, file_id, scope)
        name = metadata.name
        kind = kind_of(name)
        frozen = freeze_criteria(kind, requirements=requirements, definition=definition)
        cap = int(self.rule("verification.max_iterations", 3) or 3)
        iterations = max(1, min(int(max_iterations or cap), cap))
        record = {
            "run_id": f"vrf_{uuid.uuid4().hex[:16]}", "status": "running", "verdict": None,
            "created_at": time.time(), "finished_at": None,
            "scope": {"tenant_id": str(getattr(scope, "tenant_id", "") or ""), "owner_id": str(getattr(scope, "owner_id", "") or ""),
                      "service_id": str(getattr(scope, "service_id", "") or "")},
            "artifact": {"workspace_id": workspace_id, "file_id": file_id, "name": name,
                         "path": (metadata.relative_path or metadata.path or "").lstrip("/"), "kind": kind,
                         "original_revision": metadata.revision, "original_hash": metadata.content_hash},
            "criteria": frozen["criteria"], "criteria_checksum": frozen["checksum"], "requirements": requirements[:2000],
            "limits": {"max_iterations": iterations,
                       "max_pages": int(self.rule("verification.max_render_pages", 12) or 12),
                       "max_px": int(self.rule("verification.max_image_px", 1600) or 1600),
                       "timeout_seconds": int(self.rule("verification.timeout_seconds", 300) or 300)},
            "auto_correct": bool(auto_correct), "conversation_id": conversation_id,
            "iterations": [], "timeline": [], "iterations_used": 0, "stop_reason": None,
            # WO-R34 WP-06: corrections go to a staged copy; the live file changes only on commit
            "working": {"file_id": file_id, "staged": False},
            "transaction": {"state": "none", "live_hash_before": metadata.content_hash},
        }
        self._event(record, "criteria_frozen", f"{len(frozen['criteria'])}개 기준 고정", checksum=frozen["checksum"])
        self._save(record)
        return record

    async def run(self, record: Dict[str, Any], scope: Any) -> Dict[str, Any]:
        deadline = time.monotonic() + record["limits"]["timeout_seconds"]
        self._active_runs.add(record['run_id'])
        try:
            await asyncio.wait_for(self._loop(record, scope, deadline), timeout=record["limits"]["timeout_seconds"] + 5)
        except asyncio.TimeoutError:
            if record['transaction']['state'] != 'committed':
                record['verdict'] = 'UNVERIFIED'
            record.update(status='finished', stop_reason='timeout')
            self._event(record, "stopped", "시간 제한에 도달했습니다")
        except asyncio.CancelledError:
            if record['transaction']['state'] != 'committed':
                record['verdict'] = 'UNVERIFIED'
            record.update(status='finished', stop_reason='cancelled')
            self._event(record, 'stopped', '검증이 취소되었습니다')
            raise
        except Exception as exc:  # noqa: BLE001 - a broken run is reported, never a silent GO
            record.update(status="finished", verdict="UNVERIFIED", stop_reason=f"error:{type(exc).__name__}")
            self._event(record, "error", str(exc)[:300])
        finally:
            record["finished_at"] = time.time()
            self._save(record)
            self._active_runs.discard(record['run_id'])
        return record

    def start_background(self, record: Dict[str, Any], scope: Any) -> None:
        task = asyncio.get_event_loop().create_task(self.run(record, scope))
        self._tasks[record["run_id"]] = task
        task.add_done_callback(lambda _t, rid=record["run_id"]: self._tasks.pop(rid, None))

    # -- loop ---------------------------------------------------------------------------
    def _event(self, record: Dict[str, Any], step: str, message: str, **data: Any) -> None:
        record["timeline"].append({"at": time.time(), "step": step, "message": message, **data})

    async def _loop(self, record: Dict[str, Any], scope: Any, deadline: float) -> None:
        artifact = record["artifact"]
        previous_failures: Optional[List[str]] = None
        previous_hash: Optional[str] = None
        for index in range(1, record["limits"]["max_iterations"] + 1):
            if time.monotonic() > deadline:
                record["stop_reason"] = "timeout"
                break
            iteration = await self._verify_once(record, scope, index)
            record["iterations"].append(iteration)
            record["iterations_used"] = index
            record["verdict"] = iteration["verdict"]
            self._save(record)
            if iteration["verdict"] != "NO_GO":
                record["stop_reason"] = "verdict_" + iteration["verdict"].lower()
                break
            failures = sorted(c["id"] for c in iteration["criteria"] if c["status"] == "fail")
            if previous_failures is not None and failures == previous_failures:
                record["stop_reason"] = "no_progress_same_failures"
                self._event(record, "stopped", "같은 실패가 반복되어 중단합니다", failures=failures)
                break
            if previous_hash is not None and iteration["artifact"]["content_hash"] == previous_hash:
                record["stop_reason"] = "no_progress_unchanged_artifact"
                self._event(record, "stopped", "결과물이 바뀌지 않아 중단합니다")
                break
            previous_failures, previous_hash = failures, iteration["artifact"]["content_hash"]
            if not record["auto_correct"] or self._corrector is None:
                record["stop_reason"] = "correction_not_requested" if not record["auto_correct"] else "no_corrector"
                break
            if index >= record["limits"]["max_iterations"]:
                record["stop_reason"] = "max_iterations"
                break
            correction = await self._correct(record, scope, iteration)
            iteration["correction"] = correction
            self._save(record)
            if not correction.get("ok"):
                record["stop_reason"] = f"correction_{correction.get('reason', 'failed')}"
                break
        await self._resolve_transaction(record, scope)
        record["status"] = "finished"
        self._event(record, "verdict", f"최종 판정 {record['verdict']}", verdict=record["verdict"],
                    stop_reason=record.get("stop_reason"))
        if artifact.get("original_revision") is not None:
            record['artifact']['final_revision'] = record['transaction'].get('committed_revision', artifact['original_revision'])

    async def _verify_once(self, record: Dict[str, Any], scope: Any, index: int) -> Dict[str, Any]:
        artifact = record["artifact"]
        manager = self.manager()
        working = record.get("working") or {"file_id": artifact["file_id"], "staged": False}
        content = await asyncio.to_thread(manager.read_file, artifact["workspace_id"], working["file_id"], scope,
                                          max_bytes=20 * 1024 * 1024)
        evidence_artifact = {"file_id": working["file_id"], "revision": content.revision,
                             "content_hash": 'sha256:' + hashlib.sha256(content.bytes).hexdigest(), "name": artifact["name"],
                             "staged": bool(working.get("staged"))}
        return await self._inspect_bytes(record, scope, index, evidence_artifact, content.bytes, keep_images=True)

    async def check_candidate(self, scope: Any, path: str, data: bytes) -> Dict[str, Any]:
        """Verify staged bytes without writing the candidate or making a revision visible."""
        kind = kind_of(path)
        if kind == "unknown":
            return {"verdict": "NOT_APPLICABLE"}
        frozen = freeze_criteria(kind)
        required = [item for item in frozen["criteria"] if item.get("required", True)]
        sha256 = "sha256:" + hashlib.sha256(data).hexdigest()
        if kind in ("markdown", "text", "csv", "json"):
            try:
                text = data.decode("utf-8")
                if kind == "json":
                    json.loads(text)
                elif kind == "csv":
                    for _ in csv.reader(io.StringIO(text), strict=True):
                        pass
                ok = bool(text.strip())
            except (UnicodeError, ValueError, csv.Error):
                ok = False
            return {"verdict": "GO" if ok else "NO_GO", "method": "structure", "content_hash": sha256}
        if not getattr(scope, "authenticated", False):
            return {"verdict": "UNVERIFIED", "reason": "scope_unavailable"}
        if any(item["method"] == "vision" for item in required):
            # Use the existing Library policy to bind automatic outbound Vision to approved services.
            granted = self.rule("verification.autonomous_vision_services", [])
            if not isinstance(granted, (list, tuple)) or scope.service_id not in granted:
                return {"verdict": "UNVERIFIED", "reason": "vision_grant_unavailable"}
        limits = {
            "max_pages": int(self.rule("verification.max_render_pages", 12) or 12),
            "max_px": int(self.rule("verification.max_image_px", 1600) or 1600),
        }
        record = {"run_id": f"vrf_{uuid.uuid4().hex[:16]}", "artifact": {"name": PurePosixPath(path).name},
                  "criteria": required, "timeline": [], "limits": limits}
        try:
            async with asyncio.timeout(float(self.rule("verification.timeout_seconds", 300) or 300)):
                outcome = await self._inspect_bytes(
                    record, scope, 1, {"revision": 0, "content_hash": sha256}, data, keep_images=False,
                )
        except Exception as exc:  # cancelled runs still propagate asyncio.CancelledError
            return {"verdict": "UNVERIFIED", "reason": type(exc).__name__}
        return {"verdict": outcome["verdict"], "coverage": outcome["coverage"],
                "content_hash": sha256, "vision": outcome["vision"], "criteria_checksum": frozen["checksum"]}

    async def _inspect_bytes(self, record, scope, index, evidence_artifact, data, *, keep_images):
        artifact = record["artifact"]
        self._event(record, "artifact_resolved", f"{artifact['name']} r{evidence_artifact['revision']}", iteration=index,
                    revision=evidence_artifact["revision"], content_hash=evidence_artifact["content_hash"])
        captured = await self._capture(data, artifact["name"], record["limits"], scope)
        checks = {item["id"]: item for item in captured.get("checks") or []}
        self._event(record, "deterministic_checks", f"파일 검사 {len(checks)}개", iteration=index,
                    failed=[k for k, v in checks.items() if v.get("status") == "fail"])
        pages = []
        for page in captured.get("pages") or []:
            image = page.get("png_base64")
            file_name = f"i{index}-p{page['page']}.png"
            if image and keep_images:
                (self.root / record["run_id"]).mkdir(parents=True, exist_ok=True)
                (self.root / record["run_id"] / file_name).write_bytes(base64.b64decode(image))
            pages.append({"page": page["page"], "width": page.get("width"), "height": page.get("height"),
                          "sha256": page.get("sha256"), "image": file_name if image and keep_images else None})
        render = {key: captured.get(key) for key in ("render_mode", "fidelity", "renderer", "page_count",
                                                       "captured_pages", "truncated", "limitation", "source_sha256")}
        self._event(record, "rendered", f"{render.get('render_mode')} · {len(pages)}쪽 캡처", iteration=index,
                    fidelity=render.get("fidelity"))
        if render.get("source_sha256") and render["source_sha256"] != evidence_artifact["content_hash"]:
            render["hash_mismatch"] = True  # capture must be of exactly this revision
        vision_criteria = [c for c in record["criteria"] if c.get("method") == "vision"]
        vision: Dict[str, Any] = {"used": False}
        if vision_criteria and pages and render.get("fidelity") in _FIDELITY_OK and not render.get("hash_mismatch"):
            payload_pages = [{"page": page["page"], "sha256": page["sha256"], "png_base64": raw["png_base64"]}
                             for page, raw in zip(pages, captured.get("pages") or []) if raw.get("png_base64")]
            judged = await self._judge(payload_pages, vision_criteria, int(render.get("page_count") or len(pages)), scope)
            if judged.get("available"):
                await self._confirm_fails(judged, payload_pages, vision_criteria, int(render.get("page_count") or len(pages)),
                                          scope, record, index)
            vision = {"used": bool(judged.get("available")), "available": bool(judged.get("available")),
                      "model": judged.get("model"), "capability_source": judged.get("capability_source"),
                      "reason": judged.get("reason"), "pages": judged.get("pages") or []}
            self._event(record, "vision", "시각 판정 완료" if vision["available"] else f"시각 판정 불가 ({judged.get('reason')})",
                        iteration=index, model=judged.get("model"))
        elif vision_criteria:
            reason = "no_layout_render" if render.get("fidelity") not in _FIDELITY_OK else "no_pages"
            vision = {"used": False, "available": False, "reason": render.get("limitation") or reason, "pages": []}
            self._event(record, "vision", f"시각 판정 생략 ({vision['reason']})", iteration=index)
        results = [self._decide(criterion, checks, vision, render) for criterion in record["criteria"]]
        total_pages = int(render.get("page_count") or len(pages) or 0)
        coverage = {"mode": "all_pages" if not render.get("truncated") and len(pages) >= total_pages else "selected_pages",
                    "pages_total": total_pages, "pages_checked": len(pages),
                    "page_budget": record["limits"]["max_pages"]}
        if coverage["mode"] == "selected_pages" and vision.get("available"):
            # WO-R34 WP-06: pages beyond the budget were not seen — a visual pass cannot stand for them
            for item in results:
                if item.get("method") == "vision" and item["status"] == "pass":
                    item.update(status="unverified", evidence=f"{len(pages)}/{total_pages}쪽만 확인: " + str(item.get("evidence", ""))[:300])
        for item in results:
            if item.get("method") == "vision" and item.get("required") and item["status"] == "not_applicable":
                item.update(status="unverified", evidence="필수 시각 기준의 판정이 없습니다")
        verdict = "UNVERIFIED" if render.get("hash_mismatch") else aggregate(results)
        self._event(record, "iteration_verdict", f"{index}차 판정 {verdict}", iteration=index, verdict=verdict)
        return {"iteration": index, "artifact": evidence_artifact, "render": render, "coverage": coverage, "pages": pages,
                "checks": list(checks.values()), "vision": {k: v for k, v in vision.items() if k != "pages"},
                "vision_pages": vision.get("pages", []), "criteria": results, "verdict": verdict}

    async def _confirm_fails(self, judged: Dict[str, Any], pages: List[Dict[str, Any]], criteria: List[Dict[str, Any]],
                             total: int, scope: Any, record: Dict[str, Any], index: int) -> None:
        """A visual ``fail`` must be reproduced once: a single noisy model sample never makes a NO-GO.

        Each page with a failing criterion is judged again for those criteria only; a fail that is not
        repeated becomes ``unclear`` (the run then reports UNVERIFIED for it, never GO)."""
        by_page = {page["page"]: page for page in judged.get("pages") or []}
        for number, page in by_page.items():
            failing = [item["id"] for item in page.get("verdicts") or [] if item.get("verdict") == "fail"]
            if not failing:
                continue
            image = next((item for item in pages if item["page"] == number), None)
            if image is None:
                continue
            again = await self._judge([image], [c for c in criteria if c["id"] in failing], total, scope)
            second = {item.get("id"): item for p in again.get("pages") or [] for item in p.get("verdicts") or []}
            confirmed = []
            for item in page["verdicts"]:
                if item.get("verdict") != "fail":
                    continue
                if (second.get(item["id"]) or {}).get("verdict") == "fail":
                    confirmed.append(item["id"])
                else:
                    item["verdict"] = "unclear"
                    item["evidence"] = f"판정이 엇갈림(1차 fail: {item.get('evidence', '')[:120]} / 2차 {(second.get(item['id']) or {}).get('verdict', '응답 없음')})"
            page["confirmation"] = {"checked": failing, "confirmed": confirmed}
            self._event(record, "vision_confirmed", f"p{number}: 실패 {len(failing)}건 재확인, {len(confirmed)}건 확정", iteration=index)

    @staticmethod
    def _decide(criterion: Mapping[str, Any], checks: Mapping[str, Any], vision: Mapping[str, Any],
                render: Mapping[str, Any]) -> Dict[str, Any]:
        base = {"id": criterion["id"], "required": criterion.get("required", True), "method": criterion.get("method"),
                "type": criterion.get("type"), "description": criterion.get("description")}
        if criterion.get("method") == "deterministic":
            wanted = list(criterion.get("checks") or [])
            found = [checks.get(check_id) for check_id in wanted]
            if not wanted or any(item is None for item in found):
                return {**base, "status": "unverified", "evidence": "파일 검사 결과가 없습니다", "source": "deterministic"}
            if any(item.get("status") == "fail" for item in found):
                failed = [item for item in found if item.get("status") == "fail"]
                return {**base, "status": "fail", "evidence": "; ".join(str(item.get("detail")) for item in failed)[:400],
                        "source": "deterministic", "checks": wanted}
            if all(item.get("status") == "not_applicable" for item in found):
                return {**base, "status": "not_applicable", "evidence": "해당 없음", "source": "deterministic"}
            return {**base, "status": "pass", "evidence": "; ".join(str(item.get("detail")) for item in found)[:400],
                    "source": "deterministic", "checks": wanted}
        if not vision.get("available"):
            return {**base, "status": "unverified", "source": "vision",
                    "evidence": f"시각 판정을 할 수 없습니다: {vision.get('reason') or render.get('limitation') or 'vision_unavailable'}"}
        verdicts = []
        for page in vision.get("pages") or []:
            for item in page.get("verdicts") or []:
                if item.get("id") == criterion["id"]:
                    verdicts.append({"page": page["page"], "verdict": item.get("verdict"), "evidence": item.get("evidence", "")})
        fails = [item for item in verdicts if item["verdict"] == "fail"]
        passes = [item for item in verdicts if item["verdict"] == "pass"]
        if criterion.get("type") == "content" and passes:
            # a content requirement is about the document: one page that shows it satisfies it (other
            # pages answering "not on this page" are not a failure of the document)
            return {**base, "status": "pass", "source": "vision", "pages": [item["page"] for item in passes],
                    "evidence": "; ".join(f"p{item['page']}: {item['evidence']}" for item in passes[:3])[:500]}
        if fails:
            return {**base, "status": "fail", "source": "vision", "pages": [item["page"] for item in fails],
                    "evidence": "; ".join(f"p{item['page']}: {item['evidence']}" for item in fails)[:500]}
        if passes:
            total_pages = int(render.get("page_count") or 0)
            seen = {item["page"] for item in verdicts if item["verdict"] in ("pass", "not_applicable")}
            if total_pages and not set(range(1, total_pages + 1)).issubset(seen):
                return {**base, "status": "unverified", "source": "vision", "evidence": "일부 페이지의 판정이 없습니다"}
            return {**base, "status": "pass", "source": "vision", "pages": [item["page"] for item in passes],
                    "evidence": "; ".join(f"p{item['page']}: {item['evidence']}" for item in passes[:3])[:500]}
        if verdicts and all(item["verdict"] == "not_applicable" for item in verdicts):
            if criterion.get("type") == "content" and len(verdicts) >= int(render.get("page_count") or len(verdicts)):
                # content the user asked for and no page shows it: that is a failure, not "N/A"
                return {**base, "status": "fail", "source": "vision", "pages": [item["page"] for item in verdicts],
                        "evidence": "요구한 내용을 어느 페이지에서도 찾지 못했습니다: "
                                    + "; ".join(f"p{item['page']}: {item['evidence']}" for item in verdicts)[:400]}
            return {**base, "status": "not_applicable", "source": "vision", "evidence": "모든 페이지에서 해당 없음"}
        return {**base, "status": "unverified", "source": "vision", "evidence": "모델이 판단하지 못했습니다(unclear)"}

    def _transition(self, record: Dict[str, Any], state: str, message: str, **data: Any) -> None:
        record["transaction"].update(state=state, **data)
        self._event(record, "verification.state", message, state=state, **data)

    async def _correct(self, record: Dict[str, Any], scope: Any, iteration: Mapping[str, Any]) -> Dict[str, Any]:
        """WO-R34 WP-06: the corrector edits a staged copy; integrity is checked before it may be verified.

        streaming → staged → committed | discarded | human_review. The live file is never written here.
        """
        from app.verification import integrity
        from app.workspace.contracts import WorkspaceWriteRequest

        artifact = record["artifact"]
        manager = self.manager()
        working = record["working"]
        failed = [c for c in iteration["criteria"] if c["status"] == "fail"]
        self._event(record, "correction_started", f"{len(failed)}개 실패 기준 수정 시도", iteration=iteration["iteration"])
        current = await asyncio.to_thread(manager.read_file, artifact["workspace_id"], working["file_id"], scope,
                                          max_bytes=20 * 1024 * 1024)
        staged_path = f".agcore/staging/{record['run_id']}/{artifact['name']}"
        staged = await asyncio.to_thread(manager.write_file, artifact["workspace_id"], scope, WorkspaceWriteRequest(
            path=staged_path, content_base64=base64.b64encode(current.bytes).decode("ascii"), overwrite=True))
        staged_id = staged.file.file_id if staged.file is not None else None
        if staged_id is None:
            return {"ok": False, "reason": "staging_unavailable"}
        self._transition(record, "streaming", "수정본을 별도 사본에서 작성합니다(원본 그대로)",
                         staged_path=staged_path, staged_file_id=staged_id)
        before = {item.file_id: item.content_hash for item in manager.list_files(artifact["workspace_id"], scope, recursive=True)
                  if getattr(item.kind, "value", item.kind) == "file"}
        text_kind = artifact["kind"] in ("markdown", "text", "html")
        current_text = current.bytes.decode("utf-8", errors="replace") if text_kind else ""
        task = {"workspace_id": artifact["workspace_id"], "file_id": staged_id, "path": staged_path,
                "current_text": current_text if len(current_text) <= 20_000 else "",
                "name": artifact["name"], "kind": artifact["kind"], "revision": staged.revision,
                "failures": [{"id": c["id"], "description": c["description"], "evidence": c.get("evidence", "")} for c in failed],
                "conversation_id": record.get("conversation_id") or f"verify-{record['run_id']}"}
        try:
            result = await self._corrector(task, scope)
        except Exception as exc:  # noqa: BLE001
            self._event(record, "correction_failed", f"{type(exc).__name__}: {str(exc)[:200]}")
            await self._discard(record, scope, "corrector_error")
            return {"ok": False, "reason": "error"}
        after = {item.file_id: item.content_hash for item in manager.list_files(artifact["workspace_id"], scope, recursive=True)
                 if getattr(item.kind, "value", item.kind) == "file"}
        others = sorted(fid for fid in set(before) | set(after) if fid != staged_id and before.get(fid) != after.get(fid))
        if others:
            self._event(record, "correction_rejected", "대상 외 파일이 바뀌어 중단합니다", files=others[:10])
            await self._discard(record, scope, "unexpected_side_effects")
            return {"ok": False, "reason": "unexpected_side_effects", "files": others[:10], "run_id": result.get("run_id")}
        if after.get(staged_id) == before.get(staged_id):
            self._event(record, "correction_no_change", "수정 실행이 결과물을 바꾸지 않았습니다")
            await self._discard(record, scope, "no_change")
            return {"ok": False, "reason": "no_change", "run_id": result.get("run_id")}
        original = await asyncio.to_thread(manager.read_file, artifact["workspace_id"], artifact["file_id"], scope,
                                           revision=artifact["original_revision"], max_bytes=20 * 1024 * 1024)
        fixed = await asyncio.to_thread(manager.read_file, artifact["workspace_id"], staged_id, scope, max_bytes=20 * 1024 * 1024)
        verdict = await asyncio.to_thread(integrity.check, artifact["kind"], original.bytes, fixed.bytes)
        record["transaction"]["integrity"] = verdict
        if not verdict["ok"]:
            self._event(record, "correction_rejected", f"구조 검사 실패: {', '.join(verdict['failed'])} — 원본 유지",
                        failed=verdict["failed"])
            await self._discard(record, scope, "integrity_failed")
            # R3.3 contract name kept: stop_reason "correction_removed_content"
            return {"ok": False, "reason": "removed_content", "failed": verdict["failed"], "run_id": result.get("run_id")}
        record["working"] = {"file_id": staged_id, "staged": True, "path": staged_path}
        self._transition(record, "staged", "수정본이 구조 검사를 통과했습니다 — 재검증합니다", staged_hash=fixed.content_hash)
        return {"ok": True, "run_id": result.get("run_id"), "status": result.get("status"), "staged": True}

    async def _discard(self, record: Dict[str, Any], scope: Any, reason: str) -> None:
        tx = record["transaction"]
        staged_id = tx.get("staged_file_id")
        if staged_id:
            try:
                await asyncio.to_thread(self.manager().delete_file, record["artifact"]["workspace_id"], staged_id, scope)
            except Exception:  # noqa: BLE001 - a leftover staging copy is reported, never promoted
                tx["cleanup"] = "failed"
        record["working"] = {"file_id": record["artifact"]["file_id"], "staged": False}
        live = await asyncio.to_thread(self.manager().get_file_metadata, record["artifact"]["workspace_id"],
                                       record["artifact"]["file_id"], scope)
        self._transition(record, "discarded", "수정본을 폐기했습니다 — 원본은 바뀌지 않았습니다", reason=reason,
                         live_hash_after=live.content_hash,
                         live_unchanged=live.content_hash == tx.get("live_hash_before"))

    async def _resolve_transaction(self, record: Dict[str, Any], scope: Any) -> None:
        """GO on the staged copy → atomic commit (expected hash = original); otherwise keep the original."""
        if not record.get("working", {}).get("staged"):
            return
        artifact = record["artifact"]
        manager = self.manager()
        tx = record["transaction"]
        first = record["iterations"][0]["verdict"] if record["iterations"] else None
        if record.get("verdict") == "GO":
            interrupted = False
            try:
                verified = record['iterations'][-1]
                candidate = verified['artifact']
                candidate_id = record['working']['file_id']
                if verified['verdict'] != 'GO' or not candidate.get('staged') or candidate['file_id'] != candidate_id:
                    raise VerificationError('candidate_verification_mismatch')
                staged = await asyncio.to_thread(manager.read_file, artifact['workspace_id'], candidate_id, scope,
                                                 max_bytes=20 * 1024 * 1024)
                digest = 'sha256:' + hashlib.sha256(staged.bytes).hexdigest()
                if staged.revision != candidate['revision'] or staged.content_hash != digest or candidate['content_hash'] != digest:
                    raise VerificationError('candidate_verification_mismatch')
                self._transition(record, 'committing', '검증된 바이트 반영을 시작합니다', verified_candidate=candidate)
                self._save(record)
                commit = asyncio.create_task(asyncio.to_thread(
                    manager.commit_verified_bytes, artifact['workspace_id'], artifact['file_id'], scope, staged.bytes,
                    expected_revision=artifact['original_revision'], expected_hash=artifact['original_hash'],
                    expected_path=artifact['path'],
                ))
                try:
                    written = await asyncio.shield(commit)
                except asyncio.CancelledError:
                    # A dispatched storage operation has a terminal outcome even if its caller disconnects.
                    written = await commit
                    interrupted = True
                if written.content_hash != digest or written.revision != artifact['original_revision'] + 1:
                    raise VerificationError('commit_outcome_unknown')
            except Exception as exc:  # noqa: BLE001 - e.g. the user edited the file meanwhile
                self._transition(record, "human_review", "원본이 그사이 바뀌어 자동 반영하지 않았습니다 — 검토가 필요합니다",
                                 reason=f"commit_conflict:{getattr(exc, 'code', type(exc).__name__)}")
                record["verdict"] = "UNVERIFIED"
                record["stop_reason"] = "commit_conflict"
                return
            record["working"] = {"file_id": artifact["file_id"], "staged": False}
            self._transition(record, "committed", "검증된 수정본을 새 리비전으로 반영했습니다",
                             committed_revision=written.revision, live_hash_after=written.content_hash,
                             staged_hash=digest)
            self._save(record)
            if interrupted:
                raise asyncio.CancelledError
            await self._delete_staged(record, scope)
            return
        improved = first == "NO_GO" and record.get("verdict") == "UNVERIFIED"
        if improved:
            self._transition(record, "human_review", "수정본이 나아졌지만 확인되지 않은 기준이 있어 반영하지 않았습니다 — 검토가 필요합니다",
                             reason="required_check_unverified")
            return
        await self._discard(record, scope, f"verdict_{str(record.get('verdict')).lower()}")

    async def _delete_staged(self, record: Dict[str, Any], scope: Any) -> None:
        staged_id = record["transaction"].get("staged_file_id")
        if staged_id:
            try:
                await asyncio.to_thread(self.manager().delete_file, record["artifact"]["workspace_id"], staged_id, scope)
            except Exception:  # noqa: BLE001
                record["transaction"]["cleanup"] = "failed"


def preserved_ratio(original: str, fixed: str) -> float:
    """Share of the original's non-empty lines still present in the corrected text."""
    lines = [line.strip() for line in original.splitlines() if line.strip()]
    if not lines:
        return 1.0
    remaining = set(line.strip() for line in fixed.splitlines() if line.strip())
    return sum(1 for line in lines if line in remaining) / len(lines)


def aggregate(results: List[Mapping[str, Any]]) -> str:
    required = [item for item in results if item.get("required")]
    applicable = [item for item in results if item.get("status") != "not_applicable"]
    if not applicable:
        return "NOT_APPLICABLE"
    if any(item["status"] == "fail" for item in required):
        return "NO_GO"
    if any(item["status"] == "unverified" for item in required):
        return "UNVERIFIED"
    deterministic_ok = any(item.get("method") == "deterministic" and item["status"] == "pass" for item in required)
    if not deterministic_ok:
        return "UNVERIFIED"  # vision success alone never yields GO
    return "GO"


# --------------------------------------------------------------------------------------
# Correction through the ordinary agent runtime
# --------------------------------------------------------------------------------------
async def agent_corrector(task: Mapping[str, Any], scope: Any) -> Dict[str, Any]:
    """Ask the Omni agent to rewrite exactly one file (new revision) to fix the listed failures."""
    from app.runtime.runner import runner
    from app.schemas.agent import AgentRunRequest

    failures = "\n".join(f"- {item['description']} (근거: {item['evidence'][:200]})" for item in task["failures"])
    current = task.get("current_text") or ""
    body = (f"\n\n현재 파일 전체 내용:\n```\n{current}\n```\n" if current else "")
    message = (f"검증에서 `{task['path']}` 파일({task['kind']})이 아래 기준을 통과하지 못했습니다.\n{failures}{body}\n"
               f"이 파일(검증용 작업 사본)만 고쳐서 같은 경로 `{task['path']}`에 **파일 전체**를 다시 저장하세요. "
               "기존의 제목·문단·표·목록은 한 줄도 지우지 말고 그대로 둔 채, 기준을 만족하는 데 필요한 부분만 추가하거나 고치세요. "
               "다른 파일은 만들거나 바꾸지 마세요. 사실을 지어내지 마세요.")
    request = AgentRunRequest(agent_id="general-agent", message=message, stream=False,
                              conversation_id=task["conversation_id"], session_id=task["conversation_id"],
                              workspace_id=task["workspace_id"], bind_workspace=True, execution_mode="workspace",
                              options={"reasoning_effort": "off"})
    session = await runner.create_run(request, service_id=getattr(scope, "service_id", None),
                                      owner_id=getattr(scope, "owner_id", None), caller_scope=scope)
    await runner.start_run(session)
    for _ in range(600):
        status = session.state.status
        if status in ("completed", "failed", "cancelled", "partial", "needs_input"):
            break
        await asyncio.sleep(1)
    return {"run_id": session.state.run_id, "status": session.state.status}


_SERVICE: Optional[VerificationService] = None


def get_verification_service() -> VerificationService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = VerificationService(corrector=agent_corrector)
    return _SERVICE


def set_verification_service(service: Optional[VerificationService]) -> None:
    global _SERVICE
    _SERVICE = service
