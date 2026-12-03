"""WO-R34 (WP-07): retrieval-quality evaluation on the frozen query set.

Indexes the corpus into a temporary workspace through the production ingestor/indexer and runs every
selected query through ``WorkspaceRetriever.search``. Metrics (denominators reported):

* Recall@10         — a gold document is among the top-10 results (answerable/paraphrase/cross_lingual)
* MRR@10            — reciprocal rank of the first gold document
* No-answer accuracy— the retriever returns *no* evidence (or an explicit no_answer) for no_answer items
* latency p50/p95   — per query, warm

Answer-level metrics (grounded answer, citation accuracy) are measured by the live runner, not here.

    python tests/bench/r34_rag_eval.py --corpus <dir> --set <dir> --split dev --out <json> [--mode hybrid]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from r34_baseline_local import pct, workspace_env  # noqa: E402

RETRIEVAL_KINDS = ("answerable", "paraphrase", "cross_lingual")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", required=True)
    parser.add_argument("--set", required=True)
    parser.add_argument("--split", choices=("dev", "holdout", "all"), default="dev")
    parser.add_argument("--mode", default="hybrid")
    parser.add_argument("--embedding", default="local")
    parser.add_argument("--out", required=True)
    parser.add_argument("--min-coverage", type=float, default=None)
    parser.add_argument("--min-similarity", type=float, default=None)
    args = parser.parse_args()
    from app.workspace.contracts import SearchMode, WorkspaceWriteRequest

    corpus, qset = Path(args.corpus), Path(args.set)
    meta = json.loads((qset / "split.json").read_text(encoding="utf-8"))
    wanted = set(meta["split"]["dev"] + meta["split"]["holdout"]) if args.split == "all" else set(meta["split"][args.split])
    items = [json.loads(line) for line in (qset / "queries.jsonl").read_text(encoding="utf-8").splitlines() if line]
    items = [i for i in items if i["id"] in wanted and i["kind"] in (*RETRIEVAL_KINDS, "no_answer")]
    with tempfile.TemporaryDirectory() as tmp:
        env = workspace_env(Path(tmp))
        env.settings.embedding_provider = args.embedding
        if args.min_coverage is not None:
            env.settings.search_evidence_min_coverage = args.min_coverage
        if args.min_similarity is not None:
            env.settings.search_evidence_min_similarity = args.min_similarity
        ws = env.manager.create_workspace(env.scope, "r34-eval").workspace_id
        path_of = {}
        started = time.perf_counter()
        for doc in sorted(corpus.rglob("*.md")):
            rel = str(doc.relative_to(corpus))
            written = env.manager.write_file(ws, env.scope, WorkspaceWriteRequest(path=rel, content=doc.read_text(encoding="utf-8")))
            path_of[written.file.file_id] = rel
        while env.indexer.run_pending(limit=50, workspace_id=ws):
            pass
        index_s = round(time.perf_counter() - started, 1)
        mode = SearchMode(args.mode)
        rows, timings = [], []
        for item in items:
            t = time.perf_counter()
            response = env.retriever.search(ws, item["query"], mode=mode, top_k=10)
            timings.append((time.perf_counter() - t) * 1000)
            results = list(getattr(response, "results", response) or [])
            ranked = [path_of.get(r.file_id) for r in results]
            row = {"id": item["id"], "kind": item["kind"], "n_results": len(ranked)}
            if item["kind"] == "no_answer":
                row["correct"] = len(ranked) == 0 or bool(getattr(response, "no_answer", False))
            else:
                gold = set(item["gold"]["docs"])
                rank = next((i + 1 for i, p in enumerate(ranked) if p in gold), None)
                row.update({"hit10": rank is not None, "rank": rank})
            rows.append(row)
        degraded = getattr(response, "degraded", None)
    out = {"split": args.split, "mode": args.mode, "min_coverage": env.settings.search_evidence_min_coverage,
           "min_similarity": env.settings.search_evidence_min_similarity, "embedding": args.embedding, "embedder_key": getattr(env.embedder, "index_key", None),
           "degraded": degraded, "index_s": index_s, "corpus_files": len(path_of), "by_kind": {}}
    for kind in (*RETRIEVAL_KINDS, "no_answer"):
        sel = [r for r in rows if r["kind"] == kind]
        if not sel:
            continue
        if kind == "no_answer":
            out["by_kind"][kind] = {"n": len(sel), "accuracy": round(sum(r["correct"] for r in sel) / len(sel), 4)}
        else:
            out["by_kind"][kind] = {"n": len(sel), "recall@10": round(sum(r["hit10"] for r in sel) / len(sel), 4),
                                    "mrr@10": round(sum(1 / r["rank"] for r in sel if r["rank"]) / len(sel), 4)}
    retr = [r for r in rows if r["kind"] in RETRIEVAL_KINDS]
    out["recall@10"] = {"n": len(retr), "value": round(sum(r["hit10"] for r in retr) / max(1, len(retr)), 4)}
    out["latency_ms"] = {"p50": pct(timings, 0.5), "p95": pct(timings, 0.95), "mean": round(statistics.mean(timings), 1)}
    out["rows"] = rows
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(json.dumps({k: v for k, v in out.items() if k != "rows"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
