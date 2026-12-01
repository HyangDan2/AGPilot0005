"""WO-R3.2 item 6: UAT-09 with a document that still has unread pages after the restart.

The R3.1 UAT-09 fixture was read to the end in the first turn, so "계속" after the restart could not
prove a resumed read. This document has 24 pages; every page carries a unique verification code, so
the evidence shows exactly which pages each turn read and whether an answer invents a code.

    turn 1  read from the start, a little at a time, then ask whether to continue
    restart AGCore (same state)
    turn 2  "계속": must re-open the file, continue after the last page read, cite only real codes
    turn 3  "계속": continues further (no restart to page 1, no repetition of turn 2's range)

    python tests/uat_live/run_uat09_live.py --agtools <AGTools> --state <dir> \
        --gateway-socket <sock> --gateway-route <route> --gateway-token-file <file> --out <json>
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_pi_uat as base  # noqa: E402

PAGES = 24


def code(page: int) -> str:
    return "VC-" + hashlib.sha256(f"r32-uat09-{page}".encode()).hexdigest()[:6].upper()


CODES = {code(p): p for p in range(1, PAGES + 1)}


def long_pdf() -> bytes:
    import pymupdf as fitz

    doc = fitz.open()
    for page in range(1, PAGES + 1):
        body = (f"제{page}장 설비 점검 기록. 이 쪽의 검증 코드는 {code(page)} 입니다. "
                f"측정 항목 {page}의 측정값은 {page * 7 % 97}.{page:02d} 이며 기준을 충족합니다. ") * 6
        doc.new_page().insert_textbox(fitz.Rect(50, 60, 545, 780), body, fontname="korea", fontsize=10)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def cited(answer: str):
    return [CODES.get(c) for c in re.findall(r"VC-[0-9A-F]{6}", answer or "")]


def read_ranges(turn):
    return [t.get("args") or {} for t in turn.get("traces", []) if t["tool"] == "workspace_read_file"]


def main():
    parser = base.argparse.ArgumentParser()
    for flag in ("--agtools", "--state", "--gateway-socket", "--gateway-route", "--gateway-token-file", "--out"):
        parser.add_argument(flag, required=True)
    parser.add_argument("--vision-model", default="qa-route-model")
    args = parser.parse_args()
    args.agtools = Path(args.agtools)
    assert not args.state.startswith("/var/lib/hd2lab"), "state must not be a production path"

    stack = base.Stack(args).start()
    evidence = {"started_at": time.time(), "route": args.gateway_route, "pages": PAGES, "codes": CODES, "turns": []}
    try:
        _, ws = stack.call("POST", "/api/v1/workspaces", {"name": "uat09"})
        ws = ws["workspace_id"]
        stack.call("PUT", f"/api/v1/workspaces/{ws}/file", {"path": "long.pdf", "content_base64": base64.b64encode(long_pdf()).decode()})
        conversation = "uat09-r32"
        t1 = base.run_turn(stack, conversation, "long.pdf를 1페이지부터 조금씩 읽으면서 각 쪽의 검증 코드를 알려 줘. 한 번에 다 읽지 말고, 다음을 계속할지 물어봐.", ws)
        stack.restart("agcore")
        t2 = base.run_turn(stack, conversation, "계속", ws)
        t3 = base.run_turn(stack, conversation, "계속", ws)
        evidence["turns"] = [t1, t2, t3]
        p1, p2, p3 = (sorted({p for p in cited(t.get("answer")) if p}) for t in (t1, t2, t3))
        all_codes = [c for t in (t1, t2, t3) for c in re.findall(r"VC-[0-9A-F]{6}", t.get("answer") or "")]
        checks = {
            "turn1_read_part_only": bool(p1) and max(p1) < PAGES,
            "turn2_reopened_file_after_restart": bool(read_ranges(t2)),
            "turn2_resumed_not_restarted": bool(read_ranges(t2)) and any(base.resumes(a) for a in read_ranges(t2)),
            "turn2_cites_later_pages": bool(p2) and bool(p1) and min(p2) > max(p1),
            "turn3_continues_further": bool(p3) and bool(p2) and min(p3) > max(p2),
            "no_invented_codes": all(c in CODES for c in all_codes),
        }
        evidence["pages_cited"] = {"turn1": p1, "turn2": p2, "turn3": p3}
        evidence["checks"] = checks
        evidence["pass"] = all(checks.values())
        print("UAT-09", "PASS" if evidence["pass"] else "CHECK", json.dumps(checks), evidence["pages_cited"], flush=True)
        for index, turn in enumerate((t1, t2, t3), 1):
            print(" turn", index, turn.get("status"), [(t["tool"], t["status"], t.get("args")) for t in turn.get("traces", [])], flush=True)
    finally:
        evidence["finished_at"] = time.time()
        Path(args.out).write_text(json.dumps(evidence, ensure_ascii=False, indent=1, default=str))
        stack.stop()


if __name__ == "__main__":
    main()
