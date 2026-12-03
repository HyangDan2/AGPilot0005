# WO-R34 — Qualification Results (Stage B–E)

Branch `feature/wo-r34` (AGCore `AGPilot0005`, Gateway `AGPilot0010`, HD2AI `AGPilot0011`). Not merged,
not deployed. All device numbers are from the same Pi ARM64 QA stack as the Stage A baselines, run as
`hd2ai-beta-qa`, state outside production paths. Raw logs and JSON are in `evidence/`; nothing here is
reconstructed unless marked.

## 1. Results against the Work Order targets

| # | Target | Result | Evidence |
|---|---|---|---|
| T1 | 10K RAG hybrid p95 ≤ 250 ms (Pi) | **met** — 162 ms uniform-stress corpus, 135 ms Zipf corpus | `r34-pi-local-82227a7.json` |
| T2 | 100K RAG hybrid p95 ≤ 500 ms (Pi) | **met on Zipf (207 ms); missed on uniform stress (573 ms)** — see §3 | same |
| T3 | 10K memory p95 ≤ 300 ms (Pi) | **met** — 70 ms warm p95 (cold first build 723 ms) | same |
| T4 | cached memory load ≤ 20 ms (Pi) | **met** — 14.5 ms p95 at 10K (17.9 ms at 100 entries) | same |
| T5 | 0 extra LLM calls / ordinary turn | **met** — archive assembly and memory are deterministic; content-first runs make exactly 1 model call | tests + `latency-r34-live.json` |
| T6 | 0 full memory parses / turn | **met** — 0 rebuilds and 0 parses over 40 warm turns at every size | `r34-pi-local-82227a7.json` |
| T7 | 0 re-embeddings of unchanged content | **met** — editing one file re-embeds 1 chunk, reuses 1 (initial index 645/613 embedded) | `eval-r34-*` `reembedding` |
| T8 | canvas first *content* delta p95 ≤ 3 s | **met** — 944 ms p95 (764 ms p50), 10/10 verified commits | `latency-r34-live.json` |
| T9 | chat TTFT no regression | **met** — 606 ms p50 warm (baseline 616 ms) | same |
| Q1 | Recall@10 ≥ 90 % (frozen hold-out) | **HOLD** — see §4 | `eval-r34-holdout-*` |
| Q2 | No-answer accuracy ≥ 95 % (hold-out, retrieval level) | **HOLD** — see §4 | same |
| Q3 | Citation / grounded-answer / long-horizon (answer level, live) | **not measured** in this stage | — |

## 2. Canvas streaming transaction safety (D3)

Two separate guarantees, both tested against the real workspace tool and store
(`tests/test_r34_content_first.py`):

1. **Pre-commit transaction safety** — before anything is written the candidate is validated
   (complete block, non-empty, ≤ 512 KiB, safe relative path, supported format), and the commit goes
   through the ordinary policy-validated *create-only* tool. A candidate whose path exists gets
   `approval_required`; the existing file's revision and content hash are unchanged
   (`test_pre_commit_a_candidate_never_changes_an_existing_revision`).
2. **Post-write hash verification** — after the write, the store's own metadata (read-back, not the
   tool's echo) must hold the candidate's sha256. On mismatch the candidate is reported
   `artifact.discarded` and the file *this candidate created* (revision 1, `created: true`) is removed;
   nothing else is touched (`test_post_write_a_hash_mismatch_rolls_back_only_the_file_the_candidate_created`).

Disconnect / cancel: nothing is written while streaming; an unclosed block is `artifact_incomplete`
and executes no tool (`test_incomplete_block_executes_nothing`).

## 3. Scale benchmark corpora (Pi, both kept)

The Stage A synthetic corpus draws every word uniformly from 43 terms, so each query term occurs in
≈ 75 % of chunks — a stopword-only **stress** case. A **Zipf(1.0)** corpus over 20 000 terms (query
words at ranks 25–1100) was added; both run on every bench and are labelled per row. Earlier results
are kept (`baseline-local-pi-*.json`, Stage A).

| Pi, p95 ms | 10K uniform | 10K Zipf | 100K uniform | 100K Zipf |
|---|---|---|---|---|
| keyword | 78 | 81 | 489 | 138 |
| vector (int8 cache, warm) | 73 | 52 | 109 | 128 |
| hybrid (parallel legs) | **162** | **135** | **573** | **207** |
| vector cold (cache build) | 345 | 273 | 2,512 | 2,466 |

The uniform 100K miss is the FTS5 `bm25` cost of ranking ~94 % of rows; it is reported, not hidden.

## 4. Retrieval quality (frozen hold-out)

Hold-out: 168 items, `holdout_sha256 = ded8c32f…e6990e8`, verified on the device at run time
(a stale pre-finalize copy on the Pi was found and moved aside before any evaluation). Thresholds
were chosen on the dev split only, by a rule fixed before the hold-out run: maximise
(Recall@10 + no-answer accuracy) / 2, ties → higher recall.

### 4.1 Hold-out, retrieval level, evidence gate on (min_coverage 0.6, min_similarity 0.55)

Run 1 = code `2673070`; run 2 = `7e43363` (adds Latin-script inflection matching in the evidence gate,
made to fix a WO-INT-02 qualification regression — not informed by hold-out results). Both kept.
Dev selection was re-done for run 2 by the same rule and chose the same point.

| Hold-out | n | Semantic run 1 | Semantic run 2 | Local-hash run 1 | Local-hash run 2 | Target |
|---|---|---|---|---|---|---|
| Recall@10, all retrieval | 140 | 64.3 % | **65.7 %** | 47.9 % | 49.3 % | ≥ 90 % |
| answerable | 64 | 79.7 % | 79.7 % | 71.9 % | 71.9 % | |
| paraphrase | 70 | 51.4 % | 54.3 % | 30.0 % | 32.9 % | |
| cross-lingual | 6 | 50.0 % | 50.0 % | 0 % | 0 % | |
| no-answer accuracy (retrieval) | 18 | 83.3 % | **83.3 %** | 83.3 % | 83.3 % | ≥ 95 % |
| search latency p95 (Pi) | | 225 ms | 222 ms | 22 ms | 28 ms | |

Semantic embedding: +16 pt recall over local hashing, paraphrase +22 pt, cross-lingual 0 → 50 %.
**Both quality targets are HOLD.** Dev findings explaining it: ungated hybrid Recall@10 is only 81 %
on dev; vector-only 61 %; no-answer similarities (0.41–0.53) overlap answerable hits, so no
similarity threshold separates them; a Qwen3 query instruction did not help (80 %, dev,
`eval-r34-dev-semantic-variants-run1.json`) and is left unset. The 10 hold-out items that are not
retrieval kinds belong to the answer-level / long-horizon sets (§1 Q3).

## 5. LAN embedding on the shared Jetson (D2)

Path: AGCore → **QA Gateway instance** (own socket under the QA tree, own caller token, embedding
profile `emb-qwen3-0-6b` granted to route `hd2ai-beta`) → Jetson Ollama `qwen3-embedding:0.6b`
(1024 d). AGCore never calls Ollama. The QA launcher disables the Gateway's automatic model-check
loop (it would run probe generations on every catalogued model on the shared host).
Approved change on the Jetson: `OLLAMA_MAX_LOADED_MODELS=1 → 2` + restart (backup
`override.conf.bak-r34-20261203`). Nothing else changed.

**Residency is verified by `/api/ps` and the scheduler log, not by the setting**:

| Observation | Result |
|---|---|
| chat (3.6 GB, ctx 8192, all GPU) + embedding (1.4 GB, 14/29 layers GPU) | both resident; ≈ 250 MB RAM left |
| contention run 3, chat requests with the resident context size | **no eviction**; `/api/ps` identical before/after |
| chat TTFT idle / under continuous embedding load (n=10 each) | p50 135 / 176 ms, p95 497 / 209 ms |
| embedding batch of 32 (≈ 700 chars) under chat load | p50 10.1 s, p95 20.9 s (≈ 2.6 texts/s) |
| embedding cold load / warm small request | 23.4 s / 0.42–0.62 s |
| RAM peak / GPU (tegrastats) | 7,027 / 7,486 MB; GR3D 99 % while embedding |
| corpus index (645 chunks) through the Gateway | 207–295 s |

**Evictions observed (scheduler log, `raw-log-jetson-ollama-scheduler.txt`)** — residency is fragile:

1. 11:35:08 — caused by this QA harness: the TTFT probe omitted `num_ctx`, forcing a chat-model
   reload at 4096 while the embedding model was resident → eviction; ~70 s chat stall
   (`jetson-contention-run1-harness-numctx-mismatch.json`, labelled).
2. 11:38:08 — the restore of the chat model at ctx 8192 (the state seen right after the approved
   restart) evicted the embedding model.
3. 11:44:13 — a production chat caller (`…219.102`) requested ctx 4096 while the chat model was at
   8192 → reload + eviction of the embedding model; that production request was cancelled by its
   client after 20.6 s (HTTP 499), and one QA embedding call failed (499).

Root cause of 2–3: the Jetson's own boot-time pin loads the chat model at **ctx 8192** (11:28,
`127.0.0.1 /api/generate`), while production chat callers use **ctx 4096** (all loads before today
were 4096). Any context-size flip reloads the 3–3.6 GB chat model; with the embedding model resident,
the predicted size exceeds free memory and Ollama evicts. This mismatch predates R3.4; it was not
changed (outside the approved scope). The production state was left at the callers' ctx 4096
(chat 3.0 GB + embedding 1.2 GB, both all-GPU).

Conclusion: concurrent residency works **only while every chat caller uses the resident context
size**. Before enabling semantic embedding in production the PO must decide: align the pin with the
callers' context size (or vice versa), and schedule bulk indexing off-peak (2.6 texts/s; a 100K-chunk
corpus would take ≈ 10 h on this device).

## 6. Mandatory qualification and skipped tests

Full AGCore suite (Mac, `7e43363` + docs): **1148 passed, 169 skipped, 0 failed**. The 169 skips by reason:

| Count | Reason | Status |
|---|---|---|
| 83 | WO-INT-02 suites need an AGTools checkout pinned at `fd12642` | **run explicitly** (below) |
| 77 | WO-INT-02 suites need a Gateway checkout pinned at `97e248b` | **run explicitly** (below) |
| 5 | host has a read-confining sandbox (bwrap) — covered by the sandbox-host variants | environment |
| 2 | `AGTOOLS_LIVE_URL` not set (live engine) | live-only |
| 1 | AI Gateway not on `sys.path` | covered by the pinned run |
| 1 | AGTools source not present | covered by the pinned run |

The 160 WO-INT-02 tests are **not executed by any CI gate** (the portable-qualification workflow runs
each repo without the pinned checkouts and triggers only on `wo-r32`/`wo-r33`). They were run on the
Pi (Linux) with the pinned checkouts, for HEAD and for the Stage A baseline `0f94282` (= R3.3 code):

| Tree | passed | failed | skipped |
|---|---|---|---|
| Stage A `0f94282` (R3.3 code) | 235 | 4 | 3 |
| `2673070` | 234 | 5 | 3 |
| `7e43363` (HEAD) | **235** | **4** | 3 |

The extra failure at `2673070` was an R3.4 regression (`test_hybrid_search_ranks_with_rrf`, introduced
by the evidence gate) and is fixed in `7e43363`. The 4 remaining failures are **pre-existing in R3.3**
and identical at both trees: MCP stdio registration returns 201 `connected` on a sandbox host where the
suite expects fail-closed 202; a capability-refusal error body shape; archive-bomb indexing never
settles; a session attachment not found by hybrid search. They are reported, not fixed here.

## 7. Not done / open

* WP-06 zero-token applicability gate (contract §2.1): **not implemented** — verification still runs
  when requested; no automatic applicability decision.
* nginx `/admin/agcore/` hop latency: not measured (QA stack has no nginx).
* Answer-level quality (citation, grounded answer, long-horizon recall) on the live route: not run.
