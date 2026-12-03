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
    parser.add_argument("--gateway-socket", default="")
    parser.add_argument("--gateway-route", default="")
    parser.add_argument("--gateway-token-file", default="")
    parser.add_argument("--query-templates", default="",
                        help="'||'-separated query templates containing {query} to compare on one index (dev only)")
    parser.add_argument("--variant-modes", default="hybrid,vector", help="modes evaluated per query template")
    parser.add_argument("--calibrate", action="store_true",
                        help="index once with no evidence gate; report recall/no-answer over a threshold grid")
    args = parser.parse_args()
    from app.workspace.contracts import SearchMode, WorkspaceWriteRequest

    corpus, qset = Path(args.corpus), Path(args.set)
    meta = json.loads((qset / "split.json").read_text(encoding="utf-8"))
    wanted = set(meta["split"]["dev"] + meta["split"]["holdout"]) if args.split == "all" else set(meta["split"][args.split])
    items = [json.loads(line) for line in (qset / "queries.jsonl").read_text(encoding="utf-8").splitlines() if line]
    items = [i for i in items if i["id"] in wanted and i["kind"] in (*RETRIEVAL_KINDS, "no_answer")]
    with tempfile.TemporaryDirectory() as tmp:
        overrides = {"embedding_provider": args.embedding}
        if args.embedding == "gateway":
            overrides.update(embedding_gateway_socket=args.gateway_socket, embedding_gateway_route=args.gateway_route,
                             embedding_gateway_token_file=args.gateway_token_file)
        # (R34 fix: the provider used to be set after the embedder was built, so "gateway" silently
        # stayed on local hashing; it is now applied before construction and the key is reported.)
        env = workspace_env(Path(tmp), overrides)
        if args.embedding != "local" and not getattr(env.embedder, "semantic", False):
            raise SystemExit(f"embedder is not semantic: {getattr(env.embedder, 'index_key', None)} "
                             f"({getattr(env.embedder, 'unavailable_reason', '')})")
        if args.calibrate:
            args.min_coverage, args.min_similarity = 0.0, -1.0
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
        embed_first = dict(getattr(env.indexer, "embedding_stats", {}))
        # unchanged chunks must not be re-embedded: edit one file (append a paragraph) and re-index
        first_doc = sorted(corpus.rglob("*.md"))[0]
        env.manager.write_file(ws, env.scope, WorkspaceWriteRequest(
            path=str(first_doc.relative_to(corpus)), content=first_doc.read_text(encoding="utf-8") + "\n\n추가 문단: 재색인 확인.\n",
            overwrite=True))
        while env.indexer.run_pending(limit=50, workspace_id=ws):
            pass
        embed_after = dict(getattr(env.indexer, "embedding_stats", {}))
        reembed = {"initial": embed_first, "after_one_file_edit": {k: embed_after.get(k, 0) - embed_first.get(k, 0) for k in embed_after}}
        def run_queries(mode):
            rows, timings, response = [], [], None
            for item in items:
                t = time.perf_counter()
                response = env.retriever.search(ws, item["query"], mode=mode, top_k=10)
                timings.append((time.perf_counter() - t) * 1000)
                results = list(getattr(response, "results", response) or [])
                ranked = [path_of.get(r.file_id) for r in results]
                ev = getattr(response, "evidence", None) or {}
                row = {"id": item["id"], "kind": item["kind"], "n_results": len(ranked),
                       "best_term_coverage": ev.get("best_term_coverage"), "best_similarity": ev.get("best_similarity")}
                if item["kind"] == "no_answer":
                    row["correct"] = len(ranked) == 0 or bool(getattr(response, "no_answer", False))
                else:
                    gold = set(item["gold"]["docs"])
                    rank = next((i + 1 for i, p in enumerate(ranked) if p in gold), None)
                    row.update({"hit10": rank is not None, "rank": rank})
                rows.append(row)
            return rows, timings, response

        variants = []
        args.query_templates = args.query_templates.replace("\\n", "\n")  # CLI-friendly newline
        for template in [t for t in args.query_templates.split("||") if t.strip()]:
            env.embedder.query_template = template
            for mode_name in args.variant_modes.split(","):
                vrows, vtimes, _ = run_queries(SearchMode(mode_name))
                retr = [r for r in vrows if r["kind"] in RETRIEVAL_KINDS]
                variants.append({"query_template": template, "mode": mode_name,
                                 "recall@10": round(sum(r["hit10"] for r in retr) / max(1, len(retr)), 4),
                                 "by_kind": {k: round(sum(r["hit10"] for r in vrows if r["kind"] == k) /
                                                      max(1, sum(1 for r in vrows if r["kind"] == k)), 4) for k in RETRIEVAL_KINDS},
                                 "latency_p95_ms": pct(vtimes, 0.95),
                                 "calibration": calibrate(vrows, semantic=True) if args.calibrate else None})
                print("variant", json.dumps({k: v for k, v in variants[-1].items() if k != "calibration"}, ensure_ascii=False), flush=True)
        env.embedder.query_template = args.query_templates.split("||")[0] if args.query_templates.strip() else getattr(env.embedder, "query_template", "")
        mode = SearchMode(args.mode)
        rows, timings, response = run_queries(mode)
        degraded = getattr(response, "degraded", None)
    out = {"split": args.split, "mode": args.mode, "min_coverage": env.settings.search_evidence_min_coverage,
           "min_similarity": env.settings.search_evidence_min_similarity, "embedding": args.embedding, "embedder_key": getattr(env.embedder, "index_key", None),
           "semantic": bool(getattr(env.embedder, "semantic", False)), "reembedding": reembed,
           "query_template": getattr(env.embedder, "query_template", None), "variants": variants,
           "degraded": degraded, "index_s": index_s, "corpus_files": len(path_of), "by_kind": {}}
    if args.calibrate:
        out["calibration"] = calibrate(rows, semantic=out["semantic"])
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


def calibrate(rows, *, semantic):
    """Offline evidence-gate grid from one ungated run: an item is "found" when its best term
    coverage ≥ c, or (semantic) its best similarity ≥ s. Recall counts a gold hit only if found."""

    grid = []
    for c in (0.34, 0.5, 0.6, 0.67, 0.75, 0.8, 1.01):
        for sim in ((0.3, 0.4, 0.45, 0.5, 0.55, 0.6, 0.65, 0.7, 2.0) if semantic else (2.0,)):
            def found(r):
                return ((r.get("best_term_coverage") or 0) >= c) or (semantic and (r.get("best_similarity") is not None)
                                                                      and r["best_similarity"] >= sim)
            retr = [r for r in rows if r["kind"] in RETRIEVAL_KINDS]
            noans = [r for r in rows if r["kind"] == "no_answer"]
            recall = sum(1 for r in retr if r.get("hit10") and found(r)) / max(1, len(retr))
            accuracy = sum(1 for r in noans if not found(r)) / max(1, len(noans))
            grid.append({"min_coverage": c, "min_similarity": sim, "recall@10": round(recall, 4),
                         "no_answer_accuracy": round(accuracy, 4), "n_retrieval": len(retr), "n_no_answer": len(noans)})
    return grid


if __name__ == "__main__":
    main()
