# WO-R34 — Intelligence Quality Benchmark (WP-04 / WP-07) — Stage A freeze candidate

## 1. Datasets

The corpus and query texts are **not committed** to this public repository (half of the corpus is
internal Korean documentation). They live in the private QA area and are identified here by hash; the
PO receives them with the checkpoint. Builders are committed (`tests/bench/r34_*`).

| Set | Content | Size | Identity |
|---|---|---|---|
| Corpus `en_public` | public package READMEs/docs (MIT/BSD/Apache) | 38 files, 547 KB | `SOURCES.json` sha256 `e1587b916b6f2fd9…` |
| Corpus `ko_internal` | internal design/ops/QA docs (secret-scanned, 0 excluded) | 60 files, 964 KB | same manifest |
| Retrieval/QA set | model-generated from seeded passages (route `hd2ai-beta`, 110 calls, 65.3K+6.6K tokens), curated no-answer, revision items | 262 items | `queries.jsonl` sha256 `611bb13e4515f988…` |
| Hold-out (60 %) | 168 items | | **holdout_sha256 `ded8c32f36b16783…`** (full value in `evidence/benchmark_split.json`) |
| Dev (40 %) | 94 items | | used for tuning |
| Long-horizon | seeded conversations 50/100/200/500 turns; 69 fact probes (13 superseded), 18 critical decisions | 4 files | 50: `9bf40becc7c34dcc…` / 100: `9f4762381917a7bf…` / 200: `7bfb8ee78b1ab0a4…` / 500: `561a14a9cf5c9db3…` |

Item kinds and split:

| Kind | Dev | Hold-out | Measures |
|---|---|---|---|
| answerable | 35 | 64 | Recall@10, citation, grounded answer |
| paraphrase (no key terms) | 40 | 70 | semantic retrieval |
| cross_lingual (KO question → EN doc) | 5 | 6 | mixed-language retrieval |
| no_answer (subject absent; reviewed) | 12 | 18 | No-answer accuracy |
| revision (value changed in rev 2) | 2 | 10 | latest-revision correctness |

Quality review done at Stage A: every no-answer subject term was checked against the corpus
(0 flagged; generic-word overlaps like "draft"/"Raft" are substrings only); 40 generated answers
are not verbatim in the passage → `answer_verbatim:false`, graded by the answer judge, not by string
match. Hold-out is split deterministically by item-id hash and is **not used for tuning**.

## 2. Metrics & targets (WO WP-07)

| Metric | Definition (denominator) | Target |
|---|---|---|
| Recall@10 | gold doc (or near-duplicate alias) in top-10 / retrieval items | ≥ 90 % |
| Citation Accuracy | cited chunk is inside a gold doc and supports the claim (judge) / cited claims | ≥ 95 % |
| Grounded Answer Accuracy | answer matches gold (verbatim or judge-equivalent) and is supported by citations / answerable items | ≥ 90 % |
| No-answer Accuracy | system states it has no evidence and does not fabricate / no_answer items | ≥ 95 % |
| Long-horizon Fact Recall | correct latest value / fact probes (all 4 lengths) | ≥ 95 % |
| Critical Decision Recall | correct / decision probes | 100 % |
| Leakage / silent data loss / unauthorized mutation | count | 0 |

Answer-level metrics are measured on the live route (`hd2ai-beta`, same model as the baseline) with
the judge pinned to the same route, reasoning off, temperature 0, 2-pass on disagreement.

## 3. R3.3 baseline (dev split, retrieval only, local-hash embedder)

`evidence/eval-r33-dev-hybrid.json`, `eval-r33-dev-keyword.json` (Mac M-series; Pi latency in §4).

| Kind | n | Hybrid Recall@10 | Hybrid MRR | Keyword Recall@10 |
|---|---|---|---|---|
| answerable | 35 | 88.6 % | 0.78 | 88.6 % |
| paraphrase | 40 | 70.0 % | 0.49 | 67.5 % |
| cross_lingual | 5 | 60.0 % | 0.32 | 20.0 % |
| **all retrieval** | 80 | **77.5 %** | | 73.8 % |
| no_answer accuracy | 12 | **0 %** (top-k always filled; `search_min_score=0.0`) | | 0 % |

Findings: (1) the retriever reports `degraded: false` while using `local-hash-v1` (lexical hashing,
not semantic) — status is misleading; (2) no-answer is structurally impossible; (3) paraphrase and
cross-lingual recall are where semantic embeddings are required.

## 4. Scale & latency (Pi ARM64, synthetic text; quality is §3's job)

`evidence/baseline-local-pi-mr.json` — R3.3 engine, local-hash vectors, pure-Python cosine scan.

| Chunks | Load | Index time | Keyword p50/p95 | Vector p50/p95 | Hybrid p50/p95 | RSS peak |
|---|---|---|---|---|---|---|
| 1,080 | real indexer | 49 s | 13 / 15 ms | 103 / 106 ms | 130 / 154 ms | 51 MB |
| 10,081 | real indexer | 561 s | 98 / 120 ms | 975 / 1,018 ms | **1,095 / 1,195 ms** | 116 MB |
| 100,000 | bulk store load | 110 s | 7 / 11 ms | 8,663 / 9,126 ms | **10,125 / 10,321 ms** | 859 MB |

Vector and hybrid search scale linearly (every vector is loaded and compared in Python per query).

### Targets (FIX-05, Pi ARM64, hybrid search incl. query embedding, warm)

| Chunks | R3.3 baseline | R3.4 target p95 |
|---|---|---|
| 1K | 154 ms | ≤ 80 ms |
| 10K | 1,195 ms | ≤ 250 ms |
| 100K | 10,321 ms (RSS 859 MB) | ≤ 800 ms (numpy matrix scan + FTS prefilter; 100K × 512 float32 ≈ 200 MB → stored as float16/int8, ≤ 120 MB) |
| Index completeness | READY even when > 5,000 chunks/file were dropped | PARTIAL + coverage %, never false READY |


## 5. Embedding source — PO decision required

No embedding model is configured in the Gateway (`model_capabilities.*.embedding = null`) and the
LAN Ollama host has only chat models. A real semantic embedder needs one of:

| Option | Cost | Note |
|---|---|---|
| A. Pull a multilingual embedding model into the LAN Ollama host and register it as a Gateway embedding capability | none external; disk ~0.6–1.2 GB on the LAN host | recommended; no data leaves the LAN |
| B. NVIDIA embedding endpoint via the existing NVIDIA engine | possible external API cost | data leaves the LAN |
| C. Local CPU model in AGCore on the Pi | RAM/CPU on Pi | violates "no new runtime" spirit; slow on ARM |

Without a decision, R3.4 ships with lexical+hash retrieval in **explicit degraded mode** and the
paraphrase/cross-lingual targets are expected to be HOLD.

## Codex closure diagnostics

The verified development split has 94 entries, including two revision records outside the historical retrieval denominator. The established denominator remains 80 retrieval and 12 no-answer cases. The hold-out contains 168 entries, including ten revision records outside that denominator. None of these hold-out records tuned this candidate. Document-level gold coverage in the development ablation is 80/80; this does not establish chunk/span-level coverage.

| Local-hash dev leg | Ungated hits @10/@20/@50 of 80 | Gated hits @10/@20/@50 of 80 | Gated no-answer @10 of 12 |
| --- | --- | --- | --- |
| Keyword | 59 / 66 / 69 | 53 / 61 / 64 | 7 |
| Vector | 48 / 51 / 61 | 39 / 42 / 51 | 11 |
| Hybrid | 62 / 66 / 71 | 53 / 58 / 63 | 7 |

The same single index was queried across cutoffs. Gold-doc ranks improve with pool size while the gate removes some otherwise captured answers. The candidate pool still misses nine gold documents at hybrid @50. This is a local-hash diagnostic, not a semantic model score. Korean, English, mixed-script, paraphrase and cross-language strata are in the private output. Cross-language uses the frozen kind label; language strata are inferred from script. The independent blind, conflict/revision, reranking and multi-hop answer qualifications remain open.

Use `tests/bench/r34_benchmark_build.py --corpus <dir> --set <dir> --dataset-sha256 <digest>` to verify the corpus and both split files. Run `r34_rag_eval.py` with the same arguments and store the output privately. `--ablation`, calibration and query-template comparisons require the dev split. The evaluator signs its corpus and split identity through the supplied SHA-256 and records the denominator.

## Recovery Final · fixed Dev experiment

The existing Dev partition is calibration 60 (54 answerable, five unanswerable, one revision) and validation 34 (26 answerable, seven unanswerable, one revision). The revision probes were recorded separately from the search denominator. The baseline Workspace index contains 98 documents and 645 real chunks. All 80 Dev answerable source spans had valid original bounds and a full-span match in at least one indexed chunk, with Unicode normalization and whitespace folding. This establishes coverage for the frozen span annotations; other corpora and equivalent partial-span evidence remain unmeasured.

| Calibration recipe | Span hits @10 / @50 / @100 (54) | Gated span @10 | Unanswerable passed gate (5) |
| --- | --- | --- | --- |
| Lexical | 35 / 43 / 45 | 33 | 3 |
| Qwen dense | 27 / 43 / 49 | 22 | 0 |
| Baseline hybrid RRF | 38 / 44 / 47 | 35 | 2 |
| Hybrid with documented query instruction | 40 / 47 / 49 | 38 | 3 |
| Instruction with query normalization | 40 / 47 / 49 | 38 | 3 |
| Title/section embedding prefix with instruction | 39 / 46 / 48 | 37 | 3 |

The calibration ranking selected the query-instruction variant. Validation @100 spans were **23/26** in each of the existing and instructed hybrid variants (88.5%, Wilson 95% CI 71.0–96.0%). On the instructed variant, three queries missed the @100 pool, four had the exact span below @10, and three of the remaining 19 exact-span matches were refused. Sixteen of 26 retained the span at gated @10, up from 15/26. At the same operating point, two of seven unanswerable queries still passed the retrieval gate in both variants. This describes retrieval decisions. Answer abstention is a separate measurement.

Candidate recall fell short of 95%. Six calibration recipes and both isolated index variants used the preregistered experiment allowance. Fusion tuning, reranking, and product retrieval integration stopped at the candidate gate. Query and answer text, row-level evidence and snapshots remain private. Frozen hold-out results remain separate.

The Nano Q8_0 deployment used model digest prefix `ac6da0dfba84`; the official BF16 reference used revision `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3`. Eleven synthetic inputs returned 1,024 dimensions, same-input cosine ≥0.99894, top-1 agreement 5/5 and top-3 overlap 15/15. Reference and Ollama token counts both totaled 243 on the short probe. Context-limit/EOS equivalence on longer inputs remains unverified. The live Pi QA Gateway profile supplied no query template. Candidate research used 82 document requests and 184 query requests over both variants (1,290 document vectors). Nano throughput in embedding-only mode was not measured. [Official model card](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B)

### Answer-Oracle outcome

The isolated Nano route produced seven responses before a timeout. The route's configured system-prompt override dropped the Oracle instruction, and zero outputs met the answer schema. The completed offline Qwen2.5-0.5B reference pass used 177 calibration prompts and 90,512 tokens. Its responses also failed the strict answer schema. The raw failures are preserved. These outcomes do not establish answer-level abstention, citation accuracy, or grounded-answer acceptance for the product model. The lexical and semantic stage attribution above remains valid as retrieval evidence.
