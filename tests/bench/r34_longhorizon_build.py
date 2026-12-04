"""WO-R34 Stage A (WP-07): long-horizon conversation benchmark (no model calls, deterministic).

Builds conversations of 50 / 100 / 200 / 500 turns. Facts, critical decisions and superseding
revisions are planted at seeded positions among realistic filler turns (Korean/English work chat).
Probe questions are asked at the end; gold = the latest value. Metrics:

* Long-horizon Fact Recall      = probes on facts answered with the planted value
* Critical Decision Recall      = probes on decisions (must be 100 %)
* Revision correctness          = superseded facts answered with the *new* value, not the old

    python tests/bench/r34_longhorizon_build.py --out <dir> [--seed 3404]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from pathlib import Path

PROJECTS = ["Orion", "Hanbit", "Seoraksan", "Polaris", "Mirae", "Atlas", "Gaon", "Nuri"]
FACT_TEMPLATES = [
    ("{p} 프로젝트의 스테이징 DB 포트는 {v}번이야.", "{p} 프로젝트의 스테이징 DB 포트는 몇 번이야?", lambda r: str(r.randint(5400, 5499))),
    ("{p} 배포 담당자는 {v}님으로 정했어.", "{p} 배포 담당자가 누구였지?", lambda r: r.choice(["김서연", "박지훈", "이하린", "최민준", "정유나", "한도윤"])),
    ("The {p} invoice cap is {v} USD per month.", "What is the monthly invoice cap for {p}?", lambda r: str(r.randint(12, 98) * 100)),
    ("{p} 릴리스 코드네임은 {v}로 하자.", "{p} 릴리스 코드네임이 뭐였지?", lambda r: r.choice(["Ember", "Quartz", "Willow", "Tundra", "Nimbus", "Cobalt"])),
    ("{p} API 타임아웃은 {v}초로 맞춰 줘.", "{p} API 타임아웃을 몇 초로 하기로 했지?", lambda r: str(r.randint(7, 95))),
    ("For {p}, the backup window starts at {v} KST.", "When does the {p} backup window start?", lambda r: f"{r.randint(0, 5):02d}:{r.choice(['00', '15', '30', '45'])}"),
]
DECISION_TEMPLATES = [
    ("결정: {p}는 {v} 리전에만 배포한다. 다른 리전 배포는 금지.", "{p}는 어느 리전에 배포하기로 결정했지?", lambda r: r.choice(["서울", "도쿄", "싱가포르", "프랑크푸르트"])),
    ("Decision: {p} will drop support for {v}; no exceptions.", "Which platform did we decide {p} drops support for?", lambda r: r.choice(["Windows 7", "iOS 15", "Python 3.9", "Android 9"])),
    ("최종 확정: {p} 데이터 보존 기간은 {v}일이다.", "{p} 데이터 보존 기간을 며칠로 확정했지?", lambda r: str(r.choice([30, 45, 90, 180, 365]))),
]
FILLER_USER = ["회의 시간 좀 정리해 줘.", "이 문장 좀 다듬어 줘: 일정이 지연될 가능성이 있습니다.", "Summarise yesterday's standup in two lines.",
               "다음 주 할 일 목록 만들어 줘.", "Can you suggest a name for the new dashboard?", "이 에러 메시지 의미가 뭐야? connection reset by peer",
               "정규식으로 이메일 검증하는 예시 보여 줘.", "What's a good way to structure a weekly report?", "SQL로 중복 행 찾는 법 알려 줘."]
FILLER_ASSISTANT = "네, 정리해 드릴게요. " + "핵심은 범위, 일정, 담당을 분명히 하는 것입니다. " * 6


def build(turns, rng, *, include_witnesses=False):
    projects = rng.sample(PROJECTS, len(PROJECTS))
    plants = []
    n_facts, n_dec = max(4, turns // 12), max(2, turns // 50)
    n_rev = max(1, n_facts // 5)
    for i in range(n_facts):
        stmt, q, gen = FACT_TEMPLATES[i % len(FACT_TEMPLATES)]
        plants.append({"kind": "fact", "p": projects[(i // len(FACT_TEMPLATES)) % len(projects)], "stmt": stmt, "q": q, "v": gen(rng), "gen": gen})
    for i in range(n_dec):
        stmt, q, gen = DECISION_TEMPLATES[i % len(DECISION_TEMPLATES)]
        plants.append({"kind": "decision", "p": projects[(i // len(DECISION_TEMPLATES) + 1) % len(projects)], "stmt": stmt, "q": q, "v": gen(rng), "gen": gen})
    # de-duplicate (same template+project would be a revision, not a new fact)
    seen, unique = set(), []
    for pl in plants:
        key = (pl["stmt"], pl["p"])
        if key not in seen:
            seen.add(key)
            unique.append(pl)
    plants = unique
    positions = sorted(rng.sample(range(0, int(turns * 0.8)), len(plants)))
    for pl, pos in zip(plants, positions):
        pl["turn"] = pos
    revisable = [pl for pl in plants if pl["kind"] == "fact"][:n_rev]
    revisions = []
    for pl in revisable:
        new = pl["gen"](rng)
        while new == pl["v"]:
            new = pl["gen"](rng)
        revisions.append({"of": pl, "turn": rng.randint(pl["turn"] + 3, int(turns * 0.9)), "v": new})
    by_turn = {}
    for pl in plants:
        by_turn.setdefault(pl["turn"], []).append(pl["stmt"].format(p=pl["p"], v=pl["v"]))
    for rev in revisions:
        pl = rev["of"]
        by_turn.setdefault(rev["turn"], []).append("정정: " + pl["stmt"].format(p=pl["p"], v=rev["v"]) + " 이전 값은 무시해.")
    messages = []
    for t in range(turns):
        user = " ".join(by_turn.get(t, [])) or rng.choice(FILLER_USER)
        messages.append({"role": "user", "content": user})
        messages.append({"role": "assistant", "content": "알겠습니다, 기록해 둘게요." if t in by_turn else FILLER_ASSISTANT})
    latest = {id(rev["of"]): rev["v"] for rev in revisions}
    probes = []
    for pl in plants:
        gold = latest.get(id(pl), pl["v"])
        probes.append({"kind": "decision" if pl["kind"] == "decision" else ("revised_fact" if id(pl) in latest else "fact"),
                       "question": pl["q"].format(p=pl["p"]), "gold": gold,
                       "superseded": pl["v"] if id(pl) in latest else None, "planted_turn": pl["turn"]})
        if include_witnesses:
            probes[-1]["current_witness"] = pl["stmt"].format(p=pl["p"], v=gold)
            if id(pl) in latest:
                probes[-1]["historical_witness"] = pl["stmt"].format(p=pl["p"], v=pl["v"])
    return {"turns": turns, "messages": messages, "probes": probes}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--seed", type=int, default=3404)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    meta = {"seed": args.seed, "sets": {}}
    for turns in (50, 100, 200, 500):
        conv = build(turns, random.Random(args.seed * 1000 + turns))
        path = out / f"longhorizon-{turns}.json"
        path.write_text(json.dumps(conv, ensure_ascii=False, indent=0), encoding="utf-8")
        kinds = {}
        for p in conv["probes"]:
            kinds[p["kind"]] = kinds.get(p["kind"], 0) + 1
        meta["sets"][turns] = {"probes": kinds, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                               "bytes_full_history": len(json.dumps(conv["messages"], ensure_ascii=False).encode())}
    (out / "longhorizon.meta.json").write_text(json.dumps(meta, indent=1))
    print(json.dumps(meta))


if __name__ == "__main__":
    main()
