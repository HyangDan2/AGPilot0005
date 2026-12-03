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
                if event in ("run.completed", "run.failed", "run.cancelled"):
                    break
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
    return {"n": len(values), "p50": round(statistics.median(values), 1), "max": round(max(values), 1)}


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
        for i in range(args.repeat):
            row = stream_run(stack, body_for(f"lat-art-{uuid.uuid4().hex[:8]}", ARTIFACT.format(n=i), workspace_id))
            row.update({"cold": i == 0})
            out["artifact"].append(row)
            print("artifact", json.dumps({k: row.get(k) for k in ("answer.delta_ms", "tool.started_ms", "artifact.file_ms", "run.completed_ms")}), flush=True)
    finally:
        stack.stop()
    warm_chat = [row for row in out["chat"] if not row["cold"]]
    out["summary"] = {
        "chat_ttft_ms_warm": summary(warm_chat, "answer.delta_ms"),
        "chat_completion_ms_warm": summary(warm_chat, "run.completed_ms"),
        "chat_ttft_ms_cold": summary([row for row in out["chat"] if row["cold"]], "answer.delta_ms"),
        "artifact_first_visible_ms": summary(out["artifact"], "artifact.file_ms"),
        "artifact_tool_closed_ms": summary(out["artifact"], "tool.started_ms"),
        "artifact_completion_ms": summary(out["artifact"], "run.completed_ms"),
    }
    out["finished_at"] = time.time()
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(json.dumps(out["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
