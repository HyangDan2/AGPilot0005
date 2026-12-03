"""WO-R34 Stage A (WP-07): deterministic review annotations for the built query set.

* ``gold.answer_verbatim`` — whether the model-written short answer occurs verbatim in the gold
  passage (non-verbatim answers are graded by the answer judge, not by string match).
* ``subject_check`` for no-answer items — distinctive subject terms (not generic words) and the
  corpus files that contain them; an item whose subject occurs is flagged for PO review.
* Recomputes ``holdout_sha256`` over the annotated hold-out items.

    python tests/bench/r34_benchmark_finalize.py --corpus <dir> --set <dir>
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

SUBJECTS = {
    "n-000": ["select_related"], "n-001": ["HorizontalPodAutoscaler"], "n-002": ["Redis Sentinel"],
    "n-003": ["borrow checker"], "n-004": ["@Transactional"], "n-005": ["isolation level"],
    "n-006": ["terraform"], "n-007": ["Express.js"], "n-008": ["Elasticsearch"], "n-009": ["'defer'"],
    "n-010": ["Kafka"], "n-011": ["bcrypt"], "n-012": ["useEffect"], "n-013": ["DynamoDB"],
    "n-014": ["upstream keepalive"], "n-015": ["WiredTiger"], "n-016": ["G1 가비지", "G1 garbage"],
    "n-017": ["Cassandra"], "n-018": ["Composition API"], "n-019": ["HashiCorp Vault", "KV v2"],
    "n-020": ["옵셔널 체이닝"], "n-021": ["constexpr"], "n-022": ["Airflow"], "n-023": ["gRPC"],
    "n-024": ["quorum queue", "RabbitMQ"], "n-025": ["Docker container"], "n-026": ["Incremental Static Regeneration"],
    "n-027": ["git submodule"], "n-028": ["cgroup v2"], "n-029": [" Raft "],
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", required=True)
    parser.add_argument("--set", required=True)
    args = parser.parse_args()
    corpus, out = Path(args.corpus), Path(args.set)
    texts = {str(p.relative_to(corpus)): p.read_text(encoding="utf-8") for p in sorted(corpus.rglob("*.md"))}
    items = [json.loads(line) for line in (out / "queries.jsonl").read_text(encoding="utf-8").splitlines() if line]
    flagged = []
    for item in items:
        gold = item.get("gold") or {}
        if item["kind"] in ("answerable", "paraphrase", "cross_lingual"):
            passage = texts[gold["docs"][0]][gold["start"]:gold["end"]].lower()
            gold["answer_verbatim"] = gold["answer"].strip("\"'` .").lower() in passage
        if item["kind"] == "no_answer":
            terms = SUBJECTS[item["id"]]
            hits = sorted({name for name, text in texts.items() for t in terms if t.lower() in text.lower()})
            item["subject_check"] = {"terms": terms, "files_containing": hits}
            if hits:
                flagged.append(item["id"])
    meta = json.loads((out / "split.json").read_text(encoding="utf-8"))
    holdout = set(meta["split"]["holdout"])
    (out / "queries.jsonl").write_text("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items), encoding="utf-8")
    blob = "".join(json.dumps(i, ensure_ascii=False, sort_keys=True) + "\n" for i in items if i["id"] in holdout)
    meta.update({"holdout_sha256": hashlib.sha256(blob.encode()).hexdigest(),
                 "queries_sha256": hashlib.sha256((out / "queries.jsonl").read_bytes()).hexdigest(),
                 "review": {"no_answer_flagged": flagged,
                            "answer_non_verbatim": sum(1 for i in items if (i.get("gold") or {}).get("answer_verbatim") is False)}})
    (out / "split.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    print(json.dumps({k: meta[k] for k in ("counts", "dev", "holdout", "holdout_sha256", "queries_sha256", "review")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
