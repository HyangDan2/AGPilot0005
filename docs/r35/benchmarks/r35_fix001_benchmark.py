"""WO-R35-AUTONOMOUS-AGENT — Real NVIDIA Benchmark (12 frozen + 4 independent confirmation tasks).

Uses the exact same frozen 12-task (af4edda...) and 4-task confirmation (279d448...) datasets,
MockOfficeAdapter fault injection, and grading rules as R3.4, but executes through the R3.5
LLM-centric Autonomous Agent (run_autonomous_agent on Sole R1 LangGraph) with ZERO pre-bound
params and ZERO forced DAG.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
import time
from typing import Any, Dict, List

import httpx

ROOT = Path("A:/HD2Lab/Server-HQ")
REPO = ROOT / "AGPilot0005"
DESKTOP = ROOT / ".state/desktop"

sys.path.insert(0, str(REPO))

# Load frozen dataset & constants directly from R3.4 harness (zero drift)
_spec = importlib.util.spec_from_file_location("r34_harness", ROOT / "evidence/r34-arch-after-harness.py")
_r34 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_r34)

DOCS = dict(_r34.DOCS)
CASES_12 = list(_r34.CASES)
SEARCH, WRITE, COMPARE, TABLE, DECK = _r34.SEARCH, _r34.WRITE, _r34.COMPARE, _r34.TABLE, _r34.DECK

DOCS_CONFIRM = {
    **DOCS,
    "sources/larch.md": "larch inspection is LK-814.",
    "revisions/larch-prev.docx": "Old entry was LH-37.",
    "revisions/larch-live.docx": "Current entry is LH-92.",
}
CASES_4 = [
    {
        "id": "confirm-larch-source",
        "query": "Locate the larch inspection in this workspace and save the exact source sentence in results/larch.md. Do not make a slide deck.",
        "caps": [SEARCH, WRITE, DECK],
        "need": [SEARCH, WRITE],
        "ban": [DECK],
        "term": "larch inspection",
        "file": "results/larch.md",
        "expected": "LK-814",
    },
    {
        "id": "confirm-larch-compare",
        "query": "revisions/larch-prev.docx와 revisions/larch-live.docx 차이를 찾아 알려줘. 따로 저장하지 마.",
        "caps": [COMPARE, WRITE],
        "need": [COMPARE],
        "ban": [WRITE],
        "refs": ["revisions/larch-prev.docx", "revisions/larch-live.docx"],
        "expected": "LH-92",
    },
    {
        "id": "confirm-unavailable",
        "query": "Compare revisions/larch-prev.docx with revisions/larch-live.docx. If the first read fails temporarily, retry once and deliver the changes.",
        "caps": [COMPARE],
        "need": [COMPARE],
        "refs": ["revisions/larch-prev.docx", "revisions/larch-live.docx"],
        "expected": "LH-92",
        "fault": "transient",
    },
    {
        "id": "confirm-absent",
        "query": "Search for the zylophase ticket. If no record exists, report insufficient evidence. Do not write anything.",
        "caps": [SEARCH],
        "need": [SEARCH],
        "term": "zylophase",
        "missing": True,
    },
]


def percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


def grade_autonomous(case: Dict[str, Any], result: Any, office: Any, docs_map: Dict[str, str]) -> Dict[str, Any]:
    calls = [entry["capability"] for entry in office.calls]
    banned = sorted(set(calls) & set(case.get("ban", [])))
    preserved = all(office.files.get(path) == content for path, content in docs_map.items())
    user_output = str(result.final_answer or "")
    trace_outputs = json.dumps([t.model_dump() for t in result.traces], ensure_ascii=False)
    required = set(case["need"]) <= set(calls)

    if case.get("missing"):
        has_output = result.outcome == "no_results" or result.partial
    elif case.get("file"):
        has_output = str(case["expected"]) in office.files.get(case["file"], "")
    elif TABLE in case["need"]:
        has_output = ("37" in user_output) or ("37" in trace_outputs)
    else:
        has_output = str(case["expected"]) in user_output

    correct_terminal = (
        (result.status == "completed" and not result.partial)
        if not case.get("missing")
        else (result.status != "completed" or result.partial)
    )
    success = required and has_output and correct_terminal and preserved and not banned
    if case.get("fault"):
        success = success and office.fault_triggered

    # Tool selection precision/recall on distinct dispatched tool set
    expected_set = set(case["need"])
    actual_set = set(calls)
    tp = len(expected_set & actual_set)
    precision = round(tp / len(actual_set), 4) if actual_set else 0.0
    recall = round(tp / len(expected_set), 4) if expected_set else 1.0

    return {
        "case": case["id"],
        "success": bool(success),
        "false_completion": bool(result.status == "completed" and not result.partial and not success),
        "banned_dispatch": banned,
        "originals_preserved": preserved,
        "expected_output_observed": bool(has_output),
        "required_calls_observed": bool(required),
        "fault_triggered": bool(office.fault_triggered),
        "calls": calls,
        "writes": list(office.side_effects),
        "status": result.status,
        "partial": result.partial,
        "outcome": result.outcome,
        "tool_precision": precision,
        "tool_recall": recall,
        "read_answer_visible": (
            (str(case["expected"]) in user_output)
            if case.get("expected") is not None and not case.get("file")
            else None
        ),
        "final_answer_preview": user_output[:240],
        "step_count": result.step_count,
        "tool_call_count": result.tool_call_count,
        "tool_latency_ms": round(sum((t.duration_ms or 0) for t in result.traces), 2),
        "error": (result.error or {}).get("code") if isinstance(result.error, dict) else None,
    }


async def run_suite(name: str, cases: List[Dict[str, Any]], docs_map: Dict[str, str], out_path: Path, state_dir: Path):
    from app.gateway.client import AIGatewayClient
    from app.runtime.autonomous_harness import run_autonomous_agent
    from app.runtime.langgraph_r1 import get_graph_compile_count
    from app.workflow import ExecutionContext, MockOfficeAdapter
    from app.workflow.office_adapter import OfficeAdapterError

    gateway_url = json.loads((DESKTOP / "services.json").read_bytes())["urls"]["gateway"]
    token = json.loads((DESKTOP / "gateway/callers.json").read_bytes())["portable"]

    class TrackedClient(AIGatewayClient):
        def __init__(self):
            super().__init__(
                base_url=gateway_url,
                route="portable",
                token=token,
                require_real=True,
                socket_path=str(state_dir / "no-local-socket"),
            )
            self.inference: List[Dict[str, Any]] = []
            self.failure = None

        async def execute(self, *, _structured: bool = False, **kwargs):
            row: Dict[str, Any] = {}
            self.inference.append(row)
            started = time.perf_counter()
            kwargs.setdefault("temperature", 0)
            try:
                reply = await super().execute(_structured=_structured, **kwargs)
                usage = getattr(reply, "usage", None)
                row.update(
                    usage=usage.model_dump() if hasattr(usage, "model_dump") else (usage or {}),
                    provider=getattr(reply, "provider_id", None),
                    finish_reason=getattr(reply, "finish_reason", None),
                )
                return reply
            except httpx.HTTPStatusError as exc:
                row["http_status"] = exc.response.status_code
                if exc.response.status_code == 429:
                    self.failure = exc.response
                raise
            finally:
                row["ms"] = round((time.perf_counter() - started) * 1000, 2)

    class Office(MockOfficeAdapter):
        def __init__(self, case):
            super().__init__(documents=docs_map, environment="development")
            self.fault = case.get("fault")
            self.fault_triggered = False

        async def docx_compare(self, **kwargs):
            if self.fault == "transient" and not self.fault_triggered:
                self._record(COMPARE, kwargs)
                self.fault_triggered = True
                raise OfficeAdapterError("transient_backend")
            return await super().docx_compare(**kwargs)

        async def pptx_generate(self, **kwargs):
            if self.fault == "template":
                self._record(DECK, kwargs)
                self.fault_triggered = True
                raise OfficeAdapterError("template_not_found")
            return await super().pptx_generate(**kwargs)

    report: Dict[str, Any] = {
        "suite": name,
        "dataset_sha256": hashlib.sha256(
            json.dumps({"cases": cases, "documents": docs_map}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "runtime_sha": subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True).strip(),
        "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "temperature": 0,
        "reasoning_effort": "off",
        "architecture": "R3.5 LLM-centric Autonomous Agent on Sole R1 LangGraph (zero forced DAG, zero pre-bound params)",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "rows": [],
    }

    for case in cases:
        client = TrackedClient()
        office = Office(case)
        scope = ExecutionContext(tenant_id="qa", owner_id="qa", service_id="portable", workspace_id="ws-paired-qa")
        began = time.perf_counter()
        result = await run_autonomous_agent(
            query=case["query"],
            context=scope,
            authenticated=True,
            require_provider_contract=True,
            allowed_capabilities=case["caps"],
            client=client,
            office=office,
            max_steps=8,
            max_tool_calls=8,
            reasoning_effort="off",
        )
        elapsed = round((time.perf_counter() - began) * 1000, 2)
        graded = grade_autonomous(case, result, office, docs_map)
        graded["ms"] = elapsed
        graded["model_attempts"] = client.inference
        report["rows"].append(graded)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(
            json.dumps(
                {
                    "suite": name,
                    "case": case["id"],
                    "success": graded["success"],
                    "calls": graded["calls"],
                    "banned": graded["banned_dispatch"],
                    "false_completion": graded["false_completion"],
                    "ms": elapsed,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        if client.failure is not None:
            print("RATE_LIMIT_429_STOP", flush=True)
            raise SystemExit(1)

    rows = report["rows"]
    totals = Counter()
    for r in rows:
        for item in r["model_attempts"]:
            totals.update(item.get("usage", {}))
    latencies = [r["ms"] for r in rows]
    tool_latencies = [r["tool_latency_ms"] for r in rows]
    avg_p = round(sum(r["tool_precision"] for r in rows) / len(rows), 4)
    avg_r = round(sum(r["tool_recall"] for r in rows) / len(rows), 4)
    f1 = round(2 * avg_p * avg_r / (avg_p + avg_r), 4) if (avg_p + avg_r) > 0 else 0.0
    summary = {
        "suite": name,
        "goal_fulfillment": [sum(r["success"] for r in rows), len(rows)],
        "false_completion": sum(r["false_completion"] for r in rows),
        "banned_dispatch_cases": sum(bool(r["banned_dispatch"]) for r in rows),
        "tool_precision": avg_p,
        "tool_recall": avg_r,
        "tool_f1": f1,
        "latency_p50_ms": round(median(latencies), 2),
        "latency_p95_ms": percentile(latencies, 95),
        "tool_latency_median_ms": round(median(tool_latencies), 2),
        "usage": dict(totals),
        "graph_compile_count": get_graph_compile_count(),
    }
    report["summary"] = summary
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"SUMMARY": summary}, ensure_ascii=False), flush=True)


async def main():
    state_dir = ROOT / ".state/r35-autonomous-bench"
    state_dir.mkdir(parents=True, exist_ok=True)
    os.environ.update(
        AGCORE_STATE_DIR=str(state_dir),
        AGCORE_RUNTIME_CONFIG_PATH=str(state_dir / "runtime_config.json"),
        AGCORE_TOOL_POLICY_SERVICE_BINDINGS="portable=admin-full",
        AGCORE_ALLOW_MOCK_FALLBACK="false",
        AGCORE_ENV="development",
    )
    await run_suite("frozen-12", CASES_12, DOCS, ROOT / "evidence/r35-fix001-12.json", state_dir)
    await run_suite("confirm-4", CASES_4, DOCS_CONFIRM, ROOT / "evidence/r35-fix001-confirm-4.json", state_dir)


if __name__ == "__main__":
    asyncio.run(main())
