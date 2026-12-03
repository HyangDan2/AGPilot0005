# WO-R34 — Engineering Handoff to Codex

Release status: **HOLD**. Not merged, not deployed. Development ownership moves from Claude to Codex on
confirmed handoff. This file is the entry point; it points to the other `docs/r34/` documents instead of
repeating them. It contains **no benchmark text, no credentials and no host addresses**. Those are in the
private handoff package (§11), which must never be pushed to this public repository.

`$WS` below = the PO's local workspace root that holds the checkouts (`AGPilot0005`, `AGPilot0006`, `AGPilot0010`,
`AGPilot0011`, `.bench/`, `.tools/`, `.handoff/`). Its absolute path is given in the private package `README`.

---

## 1. Purpose and upstream architecture

R3.4 makes the upstream engine (AGCore) keep long conversations, remember, retrieve and verify reliably,
without new engines:

```
HD2AI Beta (web)  ──SSE──>  AGCore (agent runtime, workspace RAG, memory, verification)
                               │  model + embedding calls only through
                               ▼
                           AI Gateway (routes, callers, service-model + embedding profiles)
                               │
                               ▼
                    Ollama on Jetson Orin Nano (chat: qwen3:4b-instruct, embedding: qwen3-embedding:0.6b)
AGTools (Office read/write/render, vision capture) is called by AGCore as a tool host.
```

Hard rule (PO D2): AGCore never calls Ollama directly; embeddings go through the Gateway profile.

## 2. Governing documents and contracts

| Document | Where |
|---|---|
| WO-R34-FINAL Rev 1.1 (full WP text), Rev 1.2 (Stage A GO, PO decisions D1–D6, targets), Interim Technical Review, WO-R34-HANDOFF | private package `wo/` (verbatim) |
| WO-R34-FINAL-CLOSURE | **not received in the Claude session** — ask the PO (see §12) |
| Context-sync / context-assembly contract | `docs/r34/CONTEXT_MANAGEMENT_CONTRACT.md` |
| Memory architecture | `docs/r34/MEMORY_ARCHITECTURE.md` |
| RAG benchmark design, hold-out freeze rule | `docs/r34/RAG_QUALITY_BENCHMARK.md` |
| Verification safety (WP-06) | `docs/r34/VERIFICATION_SAFETY_REPORT.md` |
| Streaming (ADD-01 / D3) | `docs/r34/STREAMING_LATENCY_REPORT.md` |
| Hardcoding audit (WP-01) | `docs/r34/HARDCODING_AUDIT.md` |
| Stage A checkpoint and baselines | `docs/r34/STAGE_A_CHECKPOINT.md` |
| **Stage B–E results (targets vs actual, skips, Jetson)** | `docs/r34/QUALIFICATION_RESULTS.md` |

PO decisions in force: D1 hold-out frozen (`holdout_sha256 ded8c32f36b1678355a9588c80ec77e8e66b7beceb40b5b3189f8b665e6990e8`,
168 items; never change answers or criteria); D2 LAN Ollama embedding via the Gateway only; D3 content-first
streaming → candidate → validated tool → verification → atomic commit; D4, D5 approved; D6 keep the corpus.

## 3. Repositories

Branch `feature/wo-r34` in every repo, stacked on `feature/wo-r33`.

| Repo | Role | Code HEAD (full SHA) | Remote |
|---|---|---|---|
| AGPilot0005 | AGCore | `3fba22b76b5bcfa5718a10321f141ac2069b9bd7` (+ this handoff doc commit, see the private `MANIFEST`) | **local only — do not push** (§10 CC-01) |
| AGPilot0010 | AI Gateway | `84b22a503de477465d40fe852137fdf27727e81f` | pushed, draft PR HyangDan2/AGPilot0010#7 |
| AGPilot0011 | HD2AI frontends | `ca2a530f746827ef87d9f787429155be599cfbd4` | pushed, draft PR HyangDan2/AGPilot0011#9 |
| AGPilot0006 | AGTools | unchanged in R3.4; pinned for qualification at `fd12642` | — |

AGCore commits (oldest first): `0f94282` Stage A tooling/baselines · `dd7f894` vector cache, evidence gate,
embedding profile client, embedding reuse, memory fast path · `2c974ee` conversation archive / sync / cited
summary / context report · `2934e9d` content-first streaming · `796638a` SSE contract, store-verified commit,
WP-06 staged verification · `82227a7` PK vector fetch, FTS-first ranking, parallel hybrid · `238dd9f` eval
embedder fix + calibration · `fd40a3d` latency docs · `2673070` Pi bench evidence · `7e43363` candidate
rollback, inflection-aware evidence gate, query template · `3fba22b` qualification results.
Evidence documents cite these SHAs — keep them resolvable (see CC-01).

## 4. Work package status

| WP | Status | Done | Not done |
|---|---|---|---|
| WP-01 Hardcoding / sync | **partial** | `agcore.conversation-sync/1` (one new turn + cursor, 409 backfill in ≤64 batches, idempotent ids, branch fork, restart-safe); HD2AI client stops sending full history (`features.conversationSync=false` rollback); fixed 16-message limits replaced by the archive | EMA calibration key `(provider, model)` (audit row `context.py:72-100`); Gateway model capability → budget not dynamic end-to-end |
| WP-02 Compacting | **partial** | server archive; extractive cited summary (decisions, values, constraints, open items) as data in the user turn, never system; 0 extra model calls; 500-turn assembly test | live long-horizon 50/100/200/500 evaluation **not run** (builder exists, data in private package); EMA isolation |
| WP-03 Memory | **partial** | parse once per file revision, inverted-index ranking (same scores as R3.3), no silent drop at 10K, cached snapshot | **session memory still in-process only and keyed without `service_id`** (`app/library/project.py:187`, audit rows "session memory", "session key"); memory not on semantic retrieval |
| WP-04 RAG | **performance done, quality HOLD** | int8 vector cache, PK lookup, FTS-first ranking, parallel hybrid legs, evidence gate (no-answer), Gateway embedding provider + query template, embedding reuse | Recall@10 / no-answer targets; index completeness **PARTIAL** status for the 5,000-chunks-per-file bound (audit `config.py:102`); agentic retrieval loop (refine / re-query); reranking |
| WP-05 Context | **partial** | `context_report` on `run.completed` (per-component tokens, archive/summary state, exclusions) | Gateway final payload vs AGCore estimate reconciliation; full stage-level latency breakdown |
| WP-06 Verification | **partial** | staged correction copy, structural integrity (md/html/docx/xlsx/pptx), atomic commit with expected hash, conflict → `human_review`, page-coverage truncation → `unverified` | **0-token applicability gate**; agent / workflow completion gate; live Office/HTML autonomous-correction evidence on R3.4 code |
| WP-07 Benchmark | **retrieval level done** | corpus + frozen split, dev calibration, hold-out runs 1 and 2 (semantic + local-hash) | answer level: citation, grounded answer, long-horizon, summary fidelity (live model) |
| ADD-01 Streaming | **done except proxy hop** | content-first draft streaming, candidate/commit/discard events, HD2AI draft view | nginx hop buffering measurement; HTML progressive-render safety and binary progress not separately verified |
| WP-08 Regression | **partial** | AGCore suite 1148 passed / 169 skipped / 0 failed (Mac); pinned WO-INT-02 suites on Pi 235/4/3 = R3.3 baseline | 4 platforms; Q1–Q12 / W1–W5 re-run; dot-navigation UI regression (UI not changed in R3.4) |
| WP-09 Final qualification | **open** | `QUALIFICATION_RESULTS.md` | `QUALIFICATION_REPORT.md`, `PLATFORM_MATRIX`, release manifest, R4 integration guide, CI trigger for `wo-r34` |

## 5. Targets vs actual (details: `QUALIFICATION_RESULTS.md` §1)

| Metric | Target | Actual | |
|---|---|---|---|
| 10K RAG hybrid p95 (Pi) | ≤ 250 ms | 162 uniform / 135 Zipf | met |
| 100K RAG hybrid p95 (Pi) | ≤ 500 ms | 573 uniform / 207 Zipf | **uniform miss** |
| 10K memory p95 | ≤ 300 ms | 70 ms | met |
| cached memory load | ≤ 20 ms | 14.5 ms | met |
| extra LLM calls / turn, full parses / turn, re-embedding unchanged | 0 | 0 / 0 / 0 | met |
| canvas first content p95 | ≤ 3 s | 944 ms (10/10 verified) | met |
| chat TTFT p50 | no regression | 606 ms (baseline 616) | met |
| Recall@10 (hold-out) | ≥ 90 % | 65.7 % semantic | **HOLD** |
| no-answer accuracy (hold-out, retrieval) | ≥ 95 % | 83.3 % | **HOLD** |
| citation / grounded / long-horizon / critical decision | 95 / 90 / 95 / 100 % | not measured | **open** |

## 6. Code map

| Area | Source | Tests |
|---|---|---|
| Content-first streaming | `app/runtime/content_first.py` (`detect`, `StreamSplitter`, `validate_candidate`, `markdown_blocks`, `tool_call`, `verify_commit`, `rollback_created`, `file_id_of`); `app/runtime/langgraph_r1.py` (`_content_first_commit`, `_read_back`); `app/schemas/events.py` | `tests/test_r34_content_first.py` |
| Conversation archive / sync / summary | `app/runtime/conversation_archive.py`; `app/api/agent.py`; `app/runtime/runner.py` (`_context_report`); `app/schemas/agent.py` | `tests/test_r34_conversation_archive.py` |
| Memory fast path | `app/library/project.py` | `tests/test_r34_memory_fast_path.py` |
| Vector cache | `app/workspace/vector_index.py`; `app/workspace/store.py` (`vector_rows_by_ids`, `search_keyword`) | bench + WO-INT-02 suites |
| Hybrid / evidence gate | `app/workspace/retrieval.py` (`_legs`, RRF); `app/workspace/textutil.py` (`evidence_terms`, `_EN_SUFFIXES`); `app/workspace/config.py` (`search_evidence_min_*`, `embedding_query_template`) | `tests/test_r34_evidence_terms.py` |
| Embedding via Gateway | `app/workspace/embedding.py` (`GatewayEmbeddingProvider`); `app/workspace/indexer.py` (reuse) | — |
| WP-06 transaction | `app/verification/service.py`; `app/verification/integrity.py` | `tests/test_r34_wp06_transaction.py`, `tests/test_r33_wp06_verification.py` |
| Gateway embedding profiles | AGPilot0010 `embedding_profiles.py`, `embeddings.py`, `gateway.py` | `tests/test_embedding_profiles.py` |
| HD2AI draft view / sync client | AGPilot0011 `hd2ai-shared/artifactDraft.ts`, `conversation.ts`, `agentClient.ts` | `hd2ai-beta/tests/r34-*.test.mjs` |
| Benchmarks | `tests/bench/r34_baseline_local.py`, `r34_rag_eval.py`, `r34_longhorizon_build.py`, `r34_benchmark_finalize.py`, `r34_tool_delta_probe.py`; `tests/uat_live/run_r34_latency_live.py` | — |

## 7. Commands

Mac (AGCore checkout, its `.venv`):

```bash
.venv/bin/python -m pytest -q                          # expect 1148 passed, 169 skipped
.venv/bin/python tests/bench/r34_baseline_local.py --out /tmp/r34-local.json --only memory,rag
```

Pi — always as the QA account, state only under the QA tree `/var/tmp/wo-int03-uat01` (never production paths).
Sync a checkout first: `$WS/.tools/pi-sync.sh AGPilot0005` (keeps the Pi `.venv`).

```bash
# local bench (memory + RAG, uniform + Zipf)
ssh rpi 'sudo systemd-run --quiet --wait --pipe --collect -p User=hd2ai-beta-qa -p WorkingDirectory=/var/tmp/wo-int03-uat01/AGPilot0005 \
  /bin/bash -c ".venv/bin/python tests/bench/r34_baseline_local.py --out /var/tmp/wo-int03-uat01/r34-evidence/<name>.json --only memory,rag"'

# live latency (production Gateway socket, hd2ai-beta route; the token is passed as a systemd credential, never printed)
ssh rpi 'sudo systemd-run --quiet --wait --pipe --collect -p User=hd2ai-beta-qa -p SupplementaryGroups=www-data \
  -p LoadCredential=gateway.token:/etc/hd2lab-ai-gateway/hd2ai-beta.token -p WorkingDirectory=/var/tmp/wo-int03-uat01/AGPilot0005 \
  /bin/bash -c ".venv/bin/python tests/uat_live/run_r34_latency_live.py --agtools /var/tmp/wo-int03-uat01/AGPilot0006 \
  --state /var/tmp/wo-int03-uat01/<fresh-state-dir> --gateway-socket /run/hd2lab-ai-gateway/api.sock --gateway-route hd2ai-beta \
  --gateway-token-file \$CREDENTIALS_DIRECTORY/gateway.token --vision-model nvidia/configured --repeat 5 --out /var/tmp/wo-int03-uat01/r34-evidence/<name>.json"'

# pinned WO-INT-02 qualification (the 160 normally-skipped tests)
ssh rpi 'sudo systemd-run --quiet --wait --pipe --collect -p User=hd2ai-beta-qa -p WorkingDirectory=/var/tmp/wo-int03-uat01/AGPilot0005 \
  --setenv=QUAL_AGTOOLS_ROOT=/var/tmp/wo-int03-uat01/qual/AGPilot0006 --setenv=QUAL_GATEWAY_ROOT=/var/tmp/wo-int03-uat01/qual/AGPilot0010 \
  --setenv=HOME=/var/tmp/wo-int03-uat01/qual /bin/bash -c ".venv/bin/python -m pytest -q -rs -p no:cacheprovider \
  tests/test_wo_int_02_wp02_04_qualification.py tests/test_wo_int_02_wp03_document_engines.py tests/test_wo_int_02_wp04_workflows.py \
  tests/test_wo_int_02_wp05_extensibility.py tests/test_wo_int_02_wp06_security_integrity.py tests/test_wo_int_02_wp07_stability.py \
  tests/test_r21_contract_conformance.py"'
```

QA Gateway with the embedding profile (only for semantic evaluation; uses the Jetson, see §9):

```bash
# start (transient unit, QA socket and QA caller token under r34-gw/, model checks disabled by r34gw_launch.py)
ssh rpi 'D=/var/tmp/wo-int03-uat01/r34-gw; sudo systemd-run --quiet --unit=r34-qa-gateway --collect -p User=hd2ai-beta-qa \
  -p WorkingDirectory=$D -p UMask=0077 --setenv=GATEWAY_POLICY=$D/gateway.json --setenv=GATEWAY_CALLERS=$D/callers.json \
  --setenv=GATEWAY_EMBEDDING_PROFILES=$D/embedding-profiles.json --setenv=GATEWAY_OLLAMA_URL=<jetson-ollama-url> \
  /var/tmp/wo-int03-uat01/AGPilot0010/.venv/bin/python -m uvicorn r34gw_launch:app --uds $D/api.sock --log-level warning'
# evaluate (dev only for tuning; hold-out only for the final, rule-selected thresholds)
ssh rpi 'sudo systemd-run --quiet --wait --pipe --collect -p User=hd2ai-beta-qa -p WorkingDirectory=/var/tmp/wo-int03-uat01/AGPilot0005 \
  /bin/bash -c "B=/var/tmp/wo-int03-uat01/r34-bench; G=/var/tmp/wo-int03-uat01/r34-gw; .venv/bin/python tests/bench/r34_rag_eval.py \
  --corpus \$B/corpus --set \$B/set --split dev --calibrate --embedding gateway --gateway-socket \$G/api.sock --gateway-route hd2ai-beta \
  --gateway-token-file \$G/caller.token --out /var/tmp/wo-int03-uat01/r34-evidence/<name>.json"'
# stop, then unload the embedding model so only the production chat model stays resident
ssh rpi 'sudo systemctl stop r34-qa-gateway'
ssh nano 'curl -s localhost:11434/api/embed -d "{\"model\":\"qwen3-embedding:0.6b\",\"input\":[],\"keep_alive\":0}"'
```

`<jetson-ollama-url>` and the SSH aliases `rpi` / `nano` are in the private package `README`.

## 8. Defect backlog

| Pri | Id | Defect | Where |
|---|---|---|---|
| P0 | CC-01 | Public-repo hygiene: `tests/bench/r34_benchmark_build.py` (commit `0f94282`) holds dev/hold-out questions verbatim → AGCore branch cannot be pushed; needs PO-approved history rewrite with an old→new SHA map | AGCore history |
| P0 | CC-02 | Hold-out Recall@10 65.7 % (≥ 90), no-answer 83.3 % (≥ 95); dev ungated hybrid only 81 %; no-answer similarities overlap answerable ones | `QUALIFICATION_RESULTS.md` §4 |
| P0 | CC-03 | Jetson: chat/embedding co-residency breaks whenever a chat request's `num_ctx` differs from the resident one (boot preload 8192 vs callers 4096) | §9 |
| P1 | CC-04 | WP-06 0-token applicability gate and agent/workflow completion gate not implemented | `app/verification/service.py`, runner |
| P1 | — | Session memory in-process only; key lacks `service_id` (cross-service collision risk) | `app/library/project.py:187` |
| P1 | — | Index bound 5,000 chunks/file still reports READY instead of PARTIAL + coverage | `app/workspace/config.py`, indexer |
| P1 | CC-05 | Answer-level metrics (citation, grounded, long-horizon, critical decision, summary fidelity) unmeasured | WP-07 |
| P1 | CC-07 | 160 WO-INT-02 tests run by no CI gate; the portable-qualification workflow does not trigger on `wo-r34` | AGPilot0010 `.github/workflows/portable-qualification.yml` |
| P2 | CC-06 | 100K uniform-stress hybrid p95 573 ms (FTS5 bm25 over ~94 % of rows) | `app/workspace/store.py` `search_keyword` |
| P2 | CC-06 | nginx hop streaming latency not measured | Server-HQ edge |
| P2 | — | 4 pinned failures pre-existing since R3.3: MCP stdio registration 201 vs 202 on sandbox host; capability-refusal error body; archive-bomb indexing never settles; `qp15` session attachment search | `raw-log-qualification-pi-failures.txt` |
| P2 | — | EMA calibration keyed by route; Gateway payload vs estimate not reconciled | `app/runtime/context.py` |
| P3 | — | `docs/r3/qualification/wp0507_metrics.json` is rewritten by the qualification run — restore with `git checkout` after each run | tests |

## 9. Environment state at handoff (2026-12-03)

* **Pi QA**: R3.4 QA Gateway `r34-qa-gateway` **stopped** (a stale `r34-gw/api.sock` file remains, harmless).
  The pre-existing `hd2ai-beta-qa-*` testbench units (WO-INT-03) are running and were not touched. QA venvs:
  `/var/tmp/wo-int03-uat01/AGPilot0005/.venv` (used for every R3.4 run, including the pinned run),
  `AGPilot0006/.venv`, `AGPilot0010/.venv`. Pinned checkouts: `/var/tmp/wo-int03-uat01/qual/{AGPilot0005@0f94282,
  AGPilot0006@fd12642, AGPilot0010@97e248b}`. Bench data copy: `/var/tmp/wo-int03-uat01/r34-bench`
  (`set.stale-pre-finalize/` was moved aside, never used). Evidence: `/var/tmp/wo-int03-uat01/r34-evidence`
  (read with `sudo cat`). Production services and paths were not changed by R3.4.
* **Jetson**: only `qwen3:4b-instruct` resident, context 4096 (≈ 2.5 GB RAM available); embedding model unloaded.
  The only R3.4 change: `OLLAMA_MAX_LOADED_MODELS=1 → 2` in the Ollama override (backup
  `override.conf.bak-r34-20261203` next to it) plus one Ollama restart, approved by the PO.
  Boot preload unit `ollama-preload.service` loads the chat model with `num_ctx 8192` — **unchanged, unresolved**.
* **Incident (11:44, 2026-12-03)**: after a QA step reloaded the chat model at ctx 8192 next to the embedding
  model, a production chat request at ctx 4096 forced a reload + eviction; that client cancelled after 20.6 s
  (HTTP 499). Root cause: the context-size mismatch above with both models resident. Prevention: never load the
  chat model with a context size other than the production callers'; always pass `num_ctx` in QA probes; keep the
  embedding model unloaded outside QA runs; do not run QA embedding load during production hours until the PO
  aligns the context size.

## 10. First tasks for Codex

1. Restore and verify the configuration (private package `README`: bundle verify, SHA check, hold-out hash check).
2. Get the PO's decision on CC-01 (history rewrite + SHA map) **before** any push of AGCore; until then commit
   only locally.
3. CC-02 on the **dev split only**: candidate-pool recall @10/20/50 per leg (keyword / vector / hybrid), per kind
   (answerable / paraphrase / cross-lingual) and per language, chunking and index coverage, before any change to
   ranking or the gate. A new blind set is needed for the final re-evaluation (the hold-out has been used twice).
4. CC-04 (0-token applicability gate, completion gate) reusing `app/verification/service.py`.
5. P1 session-memory persistence and `service_id` key; PARTIAL index status.
6. CC-05 live answer-level runs, then CC-07 (CI trigger, platform matrix, manifest, R4 guide).

## 11. Private handoff package

Path: `$WS/.handoff/r34-codex/` (mode 700, outside every repository). Contents and SHA-256 are listed in its
`MANIFEST.sha256`; restore steps in its `README.md`. Contains: git bundles of all three `feature/wo-r34` branches
(full history), the private benchmark archive (corpus, frozen set, long-horizon sets, raw logs), the WO texts
verbatim, and a copy of this file. **Do not upload it anywhere public.**

## 12. Abandoned designs — do not revisit

* Raising fixed history limits (16 → N, 24 KB → more) instead of the sync contract — rejected by the WO.
* LLM-written rolling summaries per turn — breaks the 0 extra-call target; the summary is extractive and cited.
* Showing artifact tool-call argument deltas as the document (R3.3 FIX-02 preview) — replaced by content-first; no fake streaming.
* Committing a candidate by overwriting an existing file — create-only; existing paths go to approval.
* AGCore → Ollama direct embedding — forbidden by D2.
* Tuning thresholds or query templates on the hold-out — dev only; a Qwen3 query instruction was tried on dev and did not help (left unset).
* Changing `find_file_by_name` (already index-backed) — reverted.
* A separate vector DB, memory engine, RAG engine or canvas engine — out of scope.
* Treating `OLLAMA_MAX_LOADED_MODELS=2` as proof of co-residency — residency must be shown by `/api/ps` and the scheduler log.

## Codex takeover · 2026-12-03

The PO authorized takeover; the final closure work order is in the private package `wo/WO-R34-FINAL-CLOSURE.md`. The provider realignment decision in that document supersedes the earlier coexistence/HOLD design above. Original source references in this handoff remain historical. [Current infrastructure and cutover gate](INFRASTRUCTURE_REALIGNMENT.md) · [Qualification](QUALIFICATION_REPORT.md) · [Manifest](RELEASE_MANIFEST.json)
