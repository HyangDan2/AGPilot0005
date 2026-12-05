"""WO-R34 Stage A (FIX-05): deterministic baselines of the R3.3 engine, no model calls.

Measures, on the machine it runs on, with the code as it is:

* Memory retrieval — ``memory_context`` latency (cold/warm) and peak allocation with 100 / 1,000 /
  10,000 project memory entries (R3.3 parses every memory file and ranks every entry per turn).
* RAG — index time and search latency p50/p95 (keyword / vector / hybrid) at 1K / 10K / 100K chunks
  with the embedder the deployment would use without a Gateway embedding model (local-hash-v1).
  1K and 10K go through the real indexer; 100K is bulk-loaded through the store (stated in the output).
* Context assembly — ``ContextManager.compact_with_report`` on 50 / 100 / 200 / 500-turn histories.

Synthetic text is used for *latency and resource* figures only; retrieval *quality* is the frozen
benchmark's job (RAG_QUALITY_BENCHMARK.md).

    python tests/bench/r34_baseline_local.py --out <json> [--max-chunks 100000] [--max-memory 10000]
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import random
try:
    import resource
except ImportError:  # Windows has no POSIX resource module.
    resource = None
import statistics
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

WORDS_KO = ("처리량", "지연", "배포", "검증", "캐시", "인덱스", "토큰", "예산", "요약", "결정", "장애", "복구", "권한",
            "워크스페이스", "모델", "게이트웨이", "임베딩", "청크", "문서", "버전", "정책", "범위", "메모리", "세션")
WORDS_EN = ("throughput", "latency", "deploy", "verify", "cache", "index", "token", "budget", "summary", "decision",
            "incident", "recovery", "permission", "workspace", "model", "gateway", "embedding", "chunk", "revision")


def sentence(rng: random.Random, n: int = 18) -> str:
    return " ".join(rng.choice(WORDS_KO + WORDS_EN) for _ in range(n)) + "."


_ZIPF = None


def sentence_zipf(rng: random.Random, n: int = 18) -> str:
    """Zipf(1.0) over a 20 000-term vocabulary; the query words sit at ranks 25..1100.

    The uniform 43-word corpus makes every query term appear in ~75 % of chunks (a stopword-only
    stress case); natural text is Zipf-distributed, so a query term matches a small share of chunks.
    """
    global _ZIPF
    if _ZIPF is None:
        import itertools

        vocab = [f"w{i:05d}" for i in range(20_000)]
        for slot, word in enumerate(WORDS_KO + WORDS_EN):
            vocab[25 + slot * 25] = word
        _ZIPF = (vocab, list(itertools.accumulate(1.0 / (rank + 1) for rank in range(len(vocab)))))
    vocab, cum = _ZIPF
    return " ".join(rng.choices(vocab, cum_weights=cum, k=n)) + "."


CORPUS = {"uniform": sentence, "zipf": sentence_zipf}


def pct(values, q):
    values = sorted(values)
    return round(values[min(len(values) - 1, int(round(q * (len(values) - 1))))], 2)


def rss_mb() -> float:
    if resource is None:
        import ctypes
        from ctypes import wintypes
        class Counters(ctypes.Structure):
            _fields_ = [('cb',wintypes.DWORD),('PageFaultCount',wintypes.DWORD)] + [
                (name,ctypes.c_size_t) for name in ('PeakWorkingSetSize','WorkingSetSize',
                'QuotaPeakPagedPoolUsage','QuotaPagedPoolUsage','QuotaPeakNonPagedPoolUsage',
                'QuotaNonPagedPoolUsage','PagefileUsage','PeakPagefileUsage')]
        counters=Counters();counters.cb=ctypes.sizeof(counters)
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.GetCurrentProcess.restype=wintypes.HANDLE
        psapi=ctypes.WinDLL('psapi',use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes=[wintypes.HANDLE,ctypes.POINTER(Counters),wintypes.DWORD]
        if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(),ctypes.byref(counters),counters.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return round(counters.PeakWorkingSetSize / (1024*1024),1)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024, 1)


class Scope:
    tenant_id, owner_id, service_id = "tenant_b", "owner_b", "bench"


def workspace_env(tmp: Path, overrides=None):
    from app.workspace.config import WorkspaceSettings
    from app.workspace.embedding import build_embedder
    from app.workspace.indexer import WorkspaceIndexer
    from app.workspace.ingest import CompositeIngestor  # the production ingestor
    from app.workspace.manager import WorkspaceManager
    from app.workspace.retrieval import WorkspaceRetriever
    from app.workspace.storage import WorkspaceStorage
    from app.workspace.store import WorkspaceStore

    settings = WorkspaceSettings.for_testing(tmp)
    settings.embedding_provider = "local"
    # benchmark scale: lift the test settings' small quotas (security limits are not under test here);
    # per-file size uses the production default (20 MiB)
    settings.max_files_per_workspace = 1_000_000
    settings.max_workspace_bytes = 10 ** 12
    settings.max_file_bytes = 20 * 1024 * 1024
    for key, value in (overrides or {}).items():  # applied before the embedder is built
        setattr(settings, key, value)
    store = WorkspaceStore(settings.resolved_db_path())
    storage = WorkspaceStorage(settings.resolved_storage_root(), max_file_bytes=settings.max_file_bytes)
    manager = WorkspaceManager(store, storage, settings)
    embedder = build_embedder(settings)
    indexer = WorkspaceIndexer(manager, settings, CompositeIngestor(settings), embedder=embedder)
    retriever = WorkspaceRetriever(store, settings, embedder)
    return SimpleNamespace(settings=settings, store=store, manager=manager, indexer=indexer, retriever=retriever,
                           embedder=embedder, scope=Scope())


# --------------------------------------------------------------------------------- memory
def bench_memory(sizes, out):
    from app.library.project import MEMORY_CATEGORIES, ProductMemory, ProjectCustomizations
    from app.workspace.contracts import WorkspaceWriteRequest

    results = []
    for size in sizes:
        with tempfile.TemporaryDirectory() as tmp:
            env = workspace_env(Path(tmp))
            ws = env.manager.create_workspace(env.scope, f"mem-{size}").workspace_id
            rng = random.Random(size)
            per = size // len(MEMORY_CATEGORIES)
            for category in MEMORY_CATEGORIES:
                parts = [f"# {category}\n"]
                for i in range(per):
                    parts.append(f"## {category} 항목 {i} {sentence(rng, 4)}\n"
                                 f"<!-- agcore:memory id=mem-{category[:3]}{i:05d} source=\"user\" created=2026-12-01 updated=2026-12-01 verified=true -->\n"
                                 f"{sentence(rng)} {sentence(rng)}\n")
                env.manager.write_file(ws, env.scope, WorkspaceWriteRequest(path=f".agcore/memory/{category}.md", content="\n".join(parts)))
            queries = ["배포 지연 처리량 결정", "token budget summary", "임베딩 인덱스 버전", "workspace permission",
                       "캐시 처리량 결정", "gateway latency", "요약 정책", "decision revision"]

            def fresh():
                return ProjectCustomizations(lambda: env.manager, product_memory=ProductMemory(str(Path(tmp) / "p.json")))

            # timing runs WITHOUT tracemalloc (it slows Python several-fold); allocation is measured apart
            project = fresh()
            failure = None
            try:
                start = time.perf_counter()
                first = project.memory_context(ws, env.scope, queries[0])
                cold_ms = (time.perf_counter() - start) * 1000
            except Exception as exc:  # noqa: BLE001 - a failure at scale is the finding
                failure = f"{type(exc).__name__}: {str(exc)[:160]}"
            if failure:
                results.append({"entries": per * len(MEMORY_CATEGORIES), "failed": failure})
                print("memory", results[-1], flush=True)
                continue
            builds_after_cold = project.snapshot_stats["builds"]
            parses_after_cold = project.snapshot_stats["parse_files"]
            warm, loads = [], []
            for i in range(40):
                start = time.perf_counter()
                project.memory_context(ws, env.scope, queries[i % len(queries)])
                warm.append((time.perf_counter() - start) * 1000)
                start = time.perf_counter()
                project._memory_snapshot(ws, env.scope)
                loads.append((time.perf_counter() - start) * 1000)
            stats = dict(project.snapshot_stats)
            tracemalloc.start()
            fresh().memory_context(ws, env.scope, queries[0])
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            results.append({
                "entries": per * len(MEMORY_CATEGORIES), "cold_build_ms": round(cold_ms, 1),
                "cold_status": first.get("status"),
                "warm_p50_ms": pct(warm, 0.5), "warm_p95_ms": pct(warm, 0.95), "warm_max_ms": round(max(warm), 1),
                "cached_snapshot_load_p50_ms": pct(loads, 0.5), "cached_snapshot_load_p95_ms": pct(loads, 0.95),
                "warm_turns": len(warm), "rebuilds_during_warm": stats["builds"] - builds_after_cold,
                "full_parses_per_warm_turn": (stats["parse_files"] - parses_after_cold) / len(warm),
                "extra_llm_calls": 0, "build_peak_alloc_mb": round(peak / 1e6, 1), "rss_peak_mb": rss_mb(),
                "path": "R3.4 snapshot cache (revision-keyed) + inverted index + top-N heap"})
            print("memory", results[-1], flush=True)
    out["memory_context"] = results


# --------------------------------------------------------------------------------- RAG
def bench_rag(sizes, out, via_indexer_max=10_000, corpus="uniform"):
    from app.workspace.contracts import WorkspaceWriteRequest
    from app.workspace.contracts import SearchMode

    results = []
    queries = ["배포 지연 원인", "token budget summary", "임베딩 인덱스 버전", "workspace permission recovery",
               "캐시 처리량 결정", "gateway model latency", "청크 요약 정책", "incident decision revision"] * 4
    for size in sizes:
        with tempfile.TemporaryDirectory() as tmp:
            env = workspace_env(Path(tmp))
            ws = env.manager.create_workspace(env.scope, f"rag-{size}").workspace_id
            rng = random.Random(size)
            started = time.perf_counter()
            method = "indexer"
            if size <= via_indexer_max:
                f = 0
                while env.store.count_chunks(ws) < size:  # add files until the real chunker reached the target
                    for _ in range(10):
                        body = "\n\n".join(CORPUS[corpus](rng, 60) for _ in range(50))
                        env.manager.write_file(ws, env.scope, WorkspaceWriteRequest(path=f"docs/d{f:05d}.md", content=body))
                        f += 1
                    while env.indexer.run_pending(limit=50, workspace_id=ws):
                        pass
            else:
                method = "bulk store load (chunks + FTS + local-hash vectors)"
                from array import array

                from app.workspace.textutil import fts_body  # the indexer's FTS text (R34: was missing → empty FTS)

                written = env.manager.write_file(ws, env.scope, WorkspaceWriteRequest(path="docs/bulk.md", content="bulk"))
                file_id, revision = written.file.file_id, written.revision
                batch, vectors = [], []
                for i in range(size):
                    text = CORPUS[corpus](rng, 60)
                    batch.append({"chunk_id": f"c{i:07d}", "citation_id": f"cit{i:07d}", "chunk_index": i, "content": text,
                                  "content_hash": f"h{i}", "token_count": 80, "offset_start": 0, "offset_end": len(text),
                                  "workspace_id": ws, "file_id": file_id, "file_revision": revision, "page_number": None,
                                  "section": None, "parser_version": "bench", "chunking_version": "bench",
                                  "created_at": "2026-12-03T00:00:00Z", "fts_body": fts_body(text)})
                    vec = array("f", env.embedder.embed_documents([text])[0])
                    vectors.append((f"c{i:07d}", ws, env.embedder.index_key, len(vec), vec.tobytes()))
                env.store.replace_chunks(file_id, revision, batch)
                env.store.upsert_vectors(vectors)
            index_s = round(time.perf_counter() - started, 1)
            chunks = env.store.count_chunks(ws)
            row = {"target_chunks": size, "chunks": chunks, "corpus": corpus, "load": method, "index_s": index_s}
            try:
                from app.workspace import vector_index
                vector_index.default_cache().invalidate()
            except Exception:  # R3.3 code has no cache
                pass
            for mode in (SearchMode.KEYWORD, SearchMode.VECTOR, SearchMode.HYBRID):
                t = time.perf_counter()
                env.retriever.search(ws, "cold " + queries[0], mode=mode, top_k=8)
                cold_ms = round((time.perf_counter() - t) * 1000, 1)
                timings, hits = [], []
                for q in (queries if size <= via_indexer_max else queries[:8]):  # 100K: 8 queries (O(N) scan)
                    t = time.perf_counter()
                    response = env.retriever.search(ws, q, mode=mode, top_k=8)
                    timings.append((time.perf_counter() - t) * 1000)
                    hits.append(len(response.results))
                # result counts make a "fast because empty" number visible (e.g. a gated or empty FTS)
                row[mode.value] = {"cold_ms": cold_ms, "p50_ms": pct(timings, 0.5), "p95_ms": pct(timings, 0.95),
                                   "max_ms": round(max(timings), 2), "warm_sample_count": len(timings),
                                   "warm_ms": [round(timing, 2) for timing in timings],
                                   "mean_results": round(sum(hits) / len(hits), 2)}
            row["rss_peak_mb"] = rss_mb()
            results.append(row)
            print("rag", row, flush=True)
    out["rag"] = results


# --------------------------------------------------------------------------------- context
def bench_context(turns_list, out):
    from app.runtime.context import ContextManager
    from app.schemas.gateway import GatewayMessage

    rng = random.Random(7)
    manager = ContextManager()
    results = []
    for turns in turns_list:
        messages = [GatewayMessage(role="system", content="system " + sentence(rng, 40))]
        for i in range(turns):
            messages.append(GatewayMessage(role="user", content=f"질문 {i}: " + sentence(rng, 30)))
            messages.append(GatewayMessage(role="assistant", content=f"답변 {i}: " + " ".join(sentence(rng, 40) for _ in range(4))))
        timings = []
        report = None
        for _ in range(3):
            t = time.perf_counter()
            compacted, report = manager.compact_with_report(messages, budget_tokens=12000)
            timings.append((time.perf_counter() - t) * 1000)
        results.append({"turns": turns, "p50_ms": pct(timings, 0.5), "stage": getattr(report, "stage_reached", None),
                        "before_tokens": getattr(report, "before_tokens", None), "after_tokens": getattr(report, "after_tokens", None)})
        print("context", results[-1], flush=True)
    out["context_assembly"] = results


def bench_longhorizon(out):
    import hashlib
    from collections import Counter
    from r34_longhorizon_build import build
    from app.runtime.context import ContextManager
    from app.schemas.gateway import GatewayMessage

    budget = 12000
    seed = 3404
    manager = ContextManager()
    results = []
    for turns in (50, 100, 200, 500):
        fixture = build(turns, random.Random(seed * 1000 + turns), include_witnesses=True)
        messages = [GatewayMessage(**message) for message in fixture["messages"]]
        input_tokens = manager.estimate_messages_tokens(messages)
        started = time.perf_counter()
        compacted, report = manager.compact_with_report(messages, budget_tokens=budget)
        compaction_ms = round((time.perf_counter() - started) * 1000, 2)
        # Keep complete consecutive turns for the recent-only baseline.
        recent = []
        for offset in range(len(messages) - 2, -1, -2):
            candidate = messages[offset:offset + 2] + recent
            if manager.estimate_messages_tokens(candidate) > budget:
                break
            recent = candidate
        modes = {}
        for name, retained in (("recent_history", recent), ("product_compactor", compacted)):
            content = "\n".join(message.content or "" for message in retained)
            total = Counter(probe["kind"] for probe in fixture["probes"])
            hit = Counter(probe["kind"] for probe in fixture["probes"] if probe["current_witness"] in content)
            revised = [probe for probe in fixture["probes"] if "historical_witness" in probe]
            modes[name] = {"estimated_tokens": manager.estimate_messages_tokens(retained),
                           "current_witness_hits": {kind: hit[kind] for kind in total}, "probes": dict(total),
                           "historical_witness_hits": sum(probe["historical_witness"] in content for probe in revised),
                           "stale_only_hits": sum(probe["historical_witness"] in content and probe["current_witness"] not in content
                                                  for probe in revised)}
        modes.update(bench_memory_projection(manager, fixture, messages, compacted, budget))
        results.append({"turns": turns, "dataset_sha256": hashlib.sha256(json.dumps(fixture, ensure_ascii=False).encode()).hexdigest(),
                        "before_tokens": input_tokens, "compaction_stage": report.stage_reached,
                        "compaction_ms": compaction_ms, "modes": modes})
    out["longhorizon_projection"] = {"dataset": "r34-longhorizon-witness-v1", "seed": seed,
                                    "estimated_budget_tokens": budget, "memory_fixture": "seeded current facts and historical versions",
                                    "results": results}


def bench_memory_projection(manager, fixture, messages, compacted, budget):
    from collections import Counter
    from app.library.project import ProductMemory, ProjectCustomizations
    from app.schemas.gateway import GatewayMessage
    from app.workspace.contracts import WorkspaceWriteRequest

    names = ("summary_only", "memory_only", "summary_and_memory", "history_summary_and_memory")
    metrics = {name: Counter() for name in names}
    summary = [message for message in compacted if message.role == "system"]
    latencies = []
    probes = fixture["probes"]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env = workspace_env(root)
        workspace = env.manager.create_workspace(env.scope, "longhorizon-memory").workspace_id
        entries = []
        for index, probe in enumerate(probes):
            for key in ("current_witness", "historical_witness"):
                if witness := probe.get(key):
                    version = "Current" if key == "current_witness" else "Historical"
                    entries.append(f"## {version} record {index}\n{witness}\n")
        env.manager.write_file(workspace, env.scope, WorkspaceWriteRequest(
            path=".agcore/memory/decisions.md", content="# Decision and fact records\n\n" + "\n".join(entries)))
        project = ProjectCustomizations(lambda: env.manager, product_memory=ProductMemory(str(root / "product.json")))
        for probe in probes:
            started = time.perf_counter()
            selected = project.memory_context(workspace, env.scope, probe["question"], budget_tokens=1500)
            latencies.append((time.perf_counter() - started) * 1000)
            memory = [GatewayMessage(role="system", content=selected["text"])] if selected["text"] else []
            # Keep the same cap while giving the combined condition room for retrieved memory.
            combined, _ = manager.compact_with_report(memory + messages, budget_tokens=budget)
            candidates = (summary, memory, summary + memory, combined)
            for name, retained in zip(names, candidates):
                content = "\n".join(message.content or "" for message in retained)
                current = probe["current_witness"] in content
                historical = bool(probe.get("historical_witness") and probe["historical_witness"] in content)
                metric = metrics[name]
                metric[f"current_{probe['kind']}"] += current
                metric["historical_witness_hits"] += historical
                metric["stale_only_hits"] += historical and not current
                metric["max_estimated_tokens"] = max(metric["max_estimated_tokens"], manager.estimate_messages_tokens(retained))
    total = Counter(probe["kind"] for probe in probes)
    return {name: {"probes": dict(total),
                   "current_witness_hits": {kind: metric[f"current_{kind}"] for kind in total},
                   "historical_witness_hits": metric["historical_witness_hits"], "stale_only_hits": metric["stale_only_hits"],
                   "max_estimated_tokens": metric["max_estimated_tokens"],
                   **({"memory_retrieval_p95_ms": pct(latencies, 0.95)} if name != "summary_only" else {})}
            for name, metric in metrics.items()}


def bench_natural_memory(out):
    from app.runtime.conversation_archive import update_intelligence_state

    specimens = [
        ('en', 'The shift entrance is Birch Door.', 'The shift entrance moved from Birch Door to Ash Door.', 'Ash Door'),
        ('ko', '배송 장소는 동쪽 창고입니다.', '배송 장소는 동쪽 창고에서 서쪽 창고로 변경했습니다.', '서쪽 창고'),
    ]
    configurations = []
    env_key = 'AGCORE_NATURAL_MEMORY_ENABLED'
    original = os.environ.get(env_key)
    try:
        for flag in ('false', 'true'):
            os.environ[env_key] = flag
            projection = []
            for language, initial, revision, expected in specimens:
                first = {'role':'user','message_id':'first','server_seq':1,'content':initial}
                changed = {'role':'user','message_id':'changed','server_seq':2,'content':revision}
                previous = update_intelligence_state([], [first])
                timings = []
                for _ in range(40):
                    started = time.perf_counter()
                    records = update_intelligence_state(previous, [changed])
                    timings.append((time.perf_counter() - started) * 1000)
                current = [item for item in records if item['status'] == 'active']
                projection.append({'language':language,'correct_revision':len(current) == 1 and expected in current[0]['value'],
                                   'superseded':sum(item['status'] == 'superseded' for item in records),
                                   'p50_ms':pct(timings, .5),'p95_ms':pct(timings, .95),'samples':len(timings)})
            configurations.append({'natural_memory_enabled':flag == 'true','projection':projection})
    finally:
        if original is None:
            os.environ.pop(env_key, None)
        else:
            os.environ[env_key] = original
    out['natural_memory'] = {'dataset':'r34-explicit-transitions-en-ko-v1','rows':configurations,'extra_model_calls':0}


def main():
    # Never let a standalone desktop benchmark initialize server-default state paths.
    runtime_state = tempfile.TemporaryDirectory(prefix='r34-benchmark-runtime-')
    os.environ.setdefault('AGCORE_STATE_DIR', runtime_state.name)
    os.environ.setdefault('AGCORE_RUNTIME_CONFIG_PATH', str(Path(runtime_state.name) / 'runtime_config.json'))
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--max-chunks", type=int, default=100_000)
    parser.add_argument("--max-memory", type=int, default=10_000)
    parser.add_argument("--only", default="context,memory,rag")
    parser.add_argument("--corpus", default="uniform,zipf", help="RAG corpora: uniform (stress), zipf (natural)")
    args = parser.parse_args()
    out = {"platform": {"system": platform.system(), "machine": platform.machine(), "python": platform.python_version()},
           "started_at": time.time()}
    only = set(args.only.split(","))
    if "natural-memory" in only:
        bench_natural_memory(out)
    if "context" in only:
        bench_context([50, 100, 200, 500], out)
    if "memory" in only:
        bench_memory([s for s in (100, 1_000, 10_000) if s <= args.max_memory], out)
    if "longhorizon" in only:
        bench_longhorizon(out)
    if "rag" in only:
        out["rag"] = []
        for corpus in args.corpus.split(","):
            part = {}
            bench_rag([s for s in (1_000, 10_000, 100_000) if s <= args.max_chunks], part, corpus=corpus)
            out["rag"].extend(part["rag"])
    out["finished_at"] = time.time()
    out["rss_peak_mb"] = rss_mb()
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
