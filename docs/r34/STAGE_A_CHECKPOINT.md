# WO-R34 — Stage A Checkpoint (single PO Go/No-Go)

Date 2026-12-03. Branch `feature/wo-r34` (AGCore). Baseline code: AGCore `c9a3dd2`, AGTools `a47761c`,
Gateway `ec2e675`, HD2AI `0542225`. No production change, no deploy, no main merge.

## 1. Delivered in Stage A

| Item | Document / artifact |
|---|---|
| Hardcoding audit | `HARDCODING_AUDIT.md` |
| Stateful sync, archive schema, semantic summary, budget/EMA, assembly, observability, migration | `CONTEXT_MANAGEMENT_CONTRACT.md` |
| Memory types, lifecycle, fast/deep path, scope | `MEMORY_ARCHITECTURE.md` |
| Benchmark datasets, metrics, targets, hold-out hash | `RAG_QUALITY_BENCHMARK.md`, `evidence/benchmark_split.json`, `evidence/longhorizon.meta.json` |
| Verification gate, transaction, integrity, coverage | `VERIFICATION_SAFETY_REPORT.md` §1–2 |
| Streaming diagnosis, live baseline, targets | `STREAMING_LATENCY_REPORT.md` |
| Baselines (FIX-05) | `evidence/baseline-local-pi-*.json`, `latency-r33-live.json`, `eval-r33-dev-*.json`, `tool-delta-probe.json` |
| Tools | `tests/bench/r34_baseline_local.py`, `r34_benchmark_build.py`, `r34_benchmark_finalize.py`, `r34_longhorizon_build.py`, `r34_rag_eval.py`, `r34_tool_delta_probe.py`, `tests/uat_live/run_r34_latency_live.py` |

## 2. Key findings (R3.3)

| # | Severity | Finding | Evidence |
|---|---|---|---|
| F1 | P0 | Client keeps only the last 16 messages / 24 KB; the model forgets everything older | `HARDCODING_AUDIT` §1 |
| F2 | P0 | ~10K project-memory entries → `FILE_TOO_LARGE` → memory silently absent (fail-open) | `baseline-local-pi-mr.json` |
| F3 | P0 | Document requests: nothing visible for 10–22 s; production model returns tool arguments in one chunk | `latency-r33-live.json`, `tool-delta-probe.json` |
| F4 | P0 | No-answer accuracy 0 % (top-k always filled, `search_min_score=0.0`) | `eval-r33-dev-hybrid.json` |
| F5 | P1 | Recall@10 77.5 % (paraphrase 70 %, cross-lingual 60 %); "vector" is lexical hashing but status says not degraded | same |
| F6 | P1 | Hybrid search 1.1 s at 10K and 10.3 s / 859 MB RSS at 100K chunks on Pi (O(N) Python scan) | `baseline-local-pi-mr.json` |
| F7 | P1 | Rolling summary is a system message (dropped on override routes) built from 100–120-char prefixes | code |
| F8 | P1 | Verification correction writes the live file before integrity checks; 12-page cap; required-but-unavailable path | `VERIFICATION_SAFETY_REPORT` §1 |
| F9 | P2 | Session memory in-process, key without `service_id`; EMA per route not per model | code |

## 3. FIX-05 baseline → target summary (Pi ARM64, route `hd2ai-beta`, default model)

| Metric | Baseline | Target |
|---|---|---|
| Chat TTFT warm p50 | 616 ms | ≤ 700 ms |
| Artifact first visible p50 | 13,792 ms | ≤ 3,000 ms |
| Artifact E2E p50 | 15,280 ms | ≤ 16,800 ms (+10 %) |
| Context assembly 500 turns | 1,312–1,366 ms | ≤ 150 ms |
| Memory 10K entries | fails | ≤ 40 ms p95, 0 failures |
| Hybrid RAG 10K p95 | 1,195 ms | ≤ 250 ms |
| Hybrid RAG 100K p95 | 10,321 ms (RSS 859 MB) | ≤ 800 ms, RSS ≤ 300 MB |
| Extra LLM calls / ordinary turn | 0 | 0 |
| Recall@10 / No-answer / Grounded / Citation | 77.5 % / 0 % / live at E / live at E | ≥ 90 / 95 / 90 / 95 % |
| Long-horizon fact / critical decision recall | live at E | ≥ 95 % / 100 % |

## 4. Decisions requested from the PO (Go/No-Go)

| ID | Decision | Recommendation |
|---|---|---|
| D1 | Freeze the hold-out set: `holdout_sha256 = ded8c32f36b1678355a9588c80ec77e8e66b7beceb40b5b3189f8b665e6990e8` (168 items) and long-horizon seed 3404 | Approve |
| D2 | Semantic embedding source (WP-04): A) multilingual embedding model on the LAN Ollama host, registered as a Gateway embedding capability; B) NVIDIA embedding API (external cost); C) none → explicit degraded mode, Recall/paraphrase targets HOLD | A |
| D3 | Content-first document mode for streaming on routes that do not stream tool arguments (ADD-01) | Approve |
| D4 | Contracts as written: sync API `agcore.conversation-sync/1`, archive schema 1, memory index, verification transaction states | Approve |
| D5 | Latency/quality targets in §3 | Approve |
| D6 | Optional: replace part of the Korean internal corpus with a public Korean corpus for an externally shareable benchmark | Not needed for R3.4 |

On **Go**, Stages B–E proceed without further stops; any unmet target is reported as HOLD in the final report.
