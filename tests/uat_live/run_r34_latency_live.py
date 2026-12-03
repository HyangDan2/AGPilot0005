"""WO-R34 Stage A (FIX-05 / ADD-01): end-to-end latency baseline on a real model route.

Same isolated QA stack as run_pi_uat.py. Streams real agent runs and timestamps the SSE events as
the browser would receive them from AGCore (proxy hops are measured separately):

* chat: request → first byte, run.started, first answer.delta (TTFT), run.completed
* artifact: a workspace document request (the path PO UAT reported as a long silent wait):
  first answer.delta, tool.started (the moment the model's tool call closed), artifact.file
  (the first moment anything of the artifact is visible), run.completed

Each prompt runs once cold (fresh conversation, first call of the stack) and N times warm.

    python tests/uat_live/run_r34_latency_live.py --agtools <AGTools> --state <dir> --gateway-socket <sock> \
        --gateway-route <route> --gateway-token-file <file> --out <json> [--repeat 3]
"""

from __future__ import annotations

import json
import statistics
import sys
import time
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_pi_uat as base  # noqa: E402

CHAT = ["안녕하세요. 한 문장으로 자기소개 해 줘.", "HTTP와 HTTPS의 차이를 두 줄로 설명해 줘."]
ARTIFACT = ("팀 주간 회의록을 workspace_create_document 도구로 reports/minutes-{n}.md 파일로 작성해 줘. "
            "참석자 4명, 안건 3개, 결정 사항, 담당·기한이 있는 실행 항목 표를 넣어 줘.")
# R3.4: the same document request without naming a tool (what a user types)
ARTIFACT_PLAIN = ("팀 주간 회의록을 reports/minutes-p{n}.md 파일로 작성해 줘. "
                  "참석자 4명, 안건 3개, 결정 사항, 담당·기한이 있는 실행 항목 표를 넣어 줘.")


def stream_run(stack, body):
    events, marks = [], {}
    t0 = time.perf_counter()
    url = f"http://127.0.0.1:{stack.ports['agcore']}/api/v1/agent/runs"
    with httpx.stream("POST", url, json={**body, "stream": True}, headers=stack.headers(), timeout=600, trust_env=False) as response:
        marks["status"] = response.status_code
        event = None
        for line in response.iter_lines():
            now = round((time.perf_counter() - t0) * 1000, 1)
            marks.setdefault("first_byte_ms", now)
            if line.startswith("event:"):
                event = line[6:].strip()
                events.append((event, now))
                marks.setdefault(f"{event}_ms", now)
            elif line.startswith("data:") and event == "artifact.delta":
                try:
                    text = json.loads(line[5:]).get("text") or ""
                except ValueError:
                    text = ""
                # first *content*: the first delta that carries visible body text (not a status frame)
                if text.strip():
                    marks.setdefault("canvas_first_content_ms", now)
                marks["artifact_delta_chars"] = marks.get("artifact_delta_chars", 0) + len(text)
            elif line.startswith("data:") and event in ("artifact.discarded", "artifact.committed"):
                try:
                    data = json.loads(line[5:])
                except ValueError:
                    data = {}
                payload = data.get("data") if isinstance(data.get("data"), dict) else data
                marks["artifact_outcome"] = {k: payload.get(k) for k in ("reason", "verified", "facts", "path") if k in payload}
            elif line.startswith("data:") and event in ("run.completed", "run.failed", "run.cancelled"):
                # the terminal frame's data line carries the reason: keep it, then stop
                try:
                    data = json.loads(line[5:])
                except ValueError:
                    data = {}
                if event != "run.completed":
                    marks["failure"] = {k: data.get(k) for k in ("error", "code", "stop_reason", "message") if data.get(k)}
                break
    delta_times = [t for name, t in events if name == "artifact.delta"]
    if len(delta_times) > 1:
        gaps = [b - a for a, b in zip(delta_times, delta_times[1:])]
        marks["artifact_delta_count"] = len(delta_times)
        marks["artifact_delta_gap_p95_ms"] = round(sorted(gaps)[max(0, int(len(gaps) * 0.95) - 1)], 1)
    marks["event_sequence"] = [name for name, _ in events if not name.endswith(".delta")][:40]
    marks["events"] = len(events)
    marks["tool_names"] = []
    return marks


def body_for(conversation, message, workspace_id=None):
    body = {"agent_id": "general-agent", "message": message, "conversation_id": conversation, "session_id": conversation,
            "history": [], "context_refs": [], "options": {"reasoning_effort": "off"}}
    if workspace_id:
        body.update({"workspace_id": workspace_id, "bind_workspace": True, "execution_mode": "workspace"})
    return body


def summary(rows, key):
    values = [row[key] for row in rows if isinstance(row.get(key), (int, float))]
    if not values:
        return None
    ordered = sorted(values)
    p95 = ordered[max(0, -(-len(ordered) * 95 // 100) - 1)]  # nearest rank
    return {"n": len(values), "p50": round(statistics.median(values), 1), "p95": round(p95, 1), "max": round(max(values), 1)}


def main():
    parser = base.argparse.ArgumentParser()
    for flag in ("--agtools", "--state", "--gateway-socket", "--gateway-route", "--gateway-token-file", "--out"):
        parser.add_argument(flag, required=True)
    parser.add_argument("--vision-model", default="qa-route-model")
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    args.agtools = Path(args.agtools)
    for forbidden in ("/var/lib/hd2lab", "/run/hd2lab-ai-gateway/"):
        assert not args.state.startswith(forbidden), "state must not be a production path"
    out = {"route": args.gateway_route, "started_at": time.time(), "chat": [], "artifact": []}
    stack = base.Stack(args).start()
    try:
        _, ws = stack.call("POST", "/api/v1/workspaces", {"name": "R34 latency"})
        workspace_id = ws["workspace_id"]
        for i in range(args.repeat + 1):
            for prompt in CHAT:
                row = stream_run(stack, body_for(f"lat-chat-{uuid.uuid4().hex[:8]}", prompt))
                row.update({"prompt": prompt[:20], "cold": i == 0})
                out["chat"].append(row)
                print("chat", json.dumps({k: row.get(k) for k in ("cold", "first_byte_ms", "answer.delta_ms", "run.completed_ms")}), flush=True)
        for prompt_kind, template in (("tool_named", ARTIFACT), ("plain", ARTIFACT_PLAIN)):
            for i in range(args.repeat):
                row = stream_run(stack, body_for(f"lat-art-{uuid.uuid4().hex[:8]}", template.format(n=i), workspace_id))
                row.update({"cold": i == 0, "prompt_kind": prompt_kind})
                out["artifact"].append(row)
                print("artifact", prompt_kind, json.dumps({k: row.get(k) for k in (
                    "answer.delta_ms", "artifact.draft.started_ms", "canvas_first_content_ms", "artifact.candidate_ms",
                    "artifact.committed_ms", "artifact.discarded_ms", "tool.started_ms", "artifact.file_ms",
                    "run.completed_ms", "artifact_delta_count", "artifact_delta_gap_p95_ms")}), flush=True)
    finally:
        stack.stop()
    warm_chat = [row for row in out["chat"] if not row["cold"]]
    out["summary"] = {
        "chat_ttft_ms_warm": summary(warm_chat, "answer.delta_ms"),
        "chat_completion_ms_warm": summary(warm_chat, "run.completed_ms"),
        "chat_ttft_ms_cold": summary([row for row in out["chat"] if row["cold"]], "answer.delta_ms"),
        "artifact_first_visible_ms": summary(out["artifact"], "artifact.file_ms"),
        # R3.4 (D3): recorded separately — chat TTFT, canvas first content delta, verification completion
        "canvas_first_content_ms": summary(out["artifact"], "canvas_first_content_ms"),
        "canvas_first_content_ms_plain": summary([r for r in out["artifact"] if r.get("prompt_kind") == "plain"], "canvas_first_content_ms"),
        "canvas_first_content_ms_tool_named": summary([r for r in out["artifact"] if r.get("prompt_kind") == "tool_named"], "canvas_first_content_ms"),
        "artifact_verified_commit_ms": summary(out["artifact"], "artifact.committed_ms"),
        "artifact_delta_gap_p95_ms": summary(out["artifact"], "artifact_delta_gap_p95_ms"),
        "artifact_committed": sum(1 for r in out["artifact"] if r.get("artifact.committed_ms")),
        "artifact_discarded": sum(1 for r in out["artifact"] if r.get("artifact.discarded_ms")),
        "artifact_tool_closed_ms": summary(out["artifact"], "tool.started_ms"),
        "artifact_completion_ms": summary(out["artifact"], "run.completed_ms"),
    }
    out["finished_at"] = time.time()
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(json.dumps(out["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
