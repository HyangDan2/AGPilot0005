# Desktop recovery checkpoint · 2026-12-04

WO-R34-DESKTOP-EXECUTION Rev.2.0. R3.4 release **HOLD**. No main merge, production configuration change or deployment.

All four prescribed source HEADs matched the work order and were checked out into `recovery/r34-desktop`. The existing sanitized AGCore history and previous branches/PRs are retained. No private dev/hold-out, raw evidence, index snapshot or blind dataset was recovered or inspected. `docs/ai-harness.md` and `docs/todo.md` referenced by AGENTS.md were absent from the checkout; architecture and current R3.4 documents were used. Historical manifest code, documentation and QA pins remain historical identities rather than being relabeled as this candidate.

## Portable environment

Windows 10 x86_64, i7-7700, approximately 16 GB RAM, GTX 1070 8 GB, NVIDIA driver 560.94. Isolated CPython 3.12.16, Node 26.13.0, Git 2.49.0. Docker, a working WSL distribution, LibreOffice and Tesseract were unavailable in the initial preflight. Edge is installed. Windows native dependencies installed successfully. Exact measured dependencies are preserved by CDXPilot0007's Windows lock.

Existing portable launcher reused for independent Gateway, AGTools and AGCore processes. CDXPilot0007 adds a memory-only BYOK configuration adapter and launcher; HD2AI uses an opt-in loopback Vite proxy. Test storage, archive, workspace index and authentication are under an external `.state/desktop` directory. All five services returned HTTP 200. No operating server credentials/data were used.

Ollama portable 0.40.21 and `qwen3-embedding:0.6b` Q8_0 were installed outside Git. Digest `ac6da0dfba84a81fdbfbaf330198c33cd77c4cdfc53e8bc50eb581914a15621d`, 1,024 dimensions. CUDA failed because the bundled PTX is incompatible with driver 560.94; [Ollama requires 570+ for CC 5.0–6.2](https://github.com/ollama/ollama/blob/main/docs/gpu.mdx). Vulkan GPU inference succeeded: model VRAM 1,212,080,455 bytes; cold two-text request 5,622.99 ms and two warm samples 74.75/75.04 ms. This is a small smoke sample, not p95 qualification. Authenticated Gateway embedding returned two 1,024-dimensional vectors.

## Implemented changes

- Gateway passthrough and explicit budget rejection; provider payload regression coverage and upstream HTTP-status diagnostics. Existing service defaults preserved.
- Typed AGCore pre-dispatch context rejection, at most two retries inside the same model step, no retry after consumed content or ambiguous typed dispatch, and preservation of current request/system instructions. The agent run and tool execution state are not restarted.
- Direct BYOK `ProviderAdapterClient` reuses the existing Gateway wire codec/SSE parser and runtime, without holding the upstream provider key.
- Context compaction avoids quadratic suffix token rescans; atomic group selection and output remain identical on four recorded synthetic histories.
- Project-memory metadata uses one SQLite read snapshot after workspace scope authorization, reducing repeated connection overhead while retaining revision invalidation.
- The existing baseline benchmark runs on Windows and isolates standalone runtime state. An earlier context probe created an empty local Windows drive directory resembling the POSIX default state path; it was retained. Tests subsequently used a C-drive working directory with explicit test isolation, without changing the production isolation guard.

## Measured development results

Same desktop and synthetic generators, before/after; concurrent desktop activity can affect timings.

| Metric | Before | Candidate |
| --- | ---: | ---: |
| 500-turn context compaction p50 | 1,091.46 ms | 8.53 ms |
| 10K project-memory retrieval p95 | 104.20 ms | 76.83 ms |
| 10K cached memory metadata loading p95 | 39.79 ms | 10.08 ms |
| Warm full memory parses per turn | 0 | 0 |
| Mandatory extra LLM calls | 0 | 0 |

All 50/100/200/500-turn context output hashes and reports matched the pre-change baseline. These are deterministic context/latency results; they do not establish semantic summarization quality or actual model memory recall.

New dataset `desktop-synthetic-rag-smoke-v1`, SHA-256 `7ed383ab77ee0540261c2588cefd3e6c9522a28c4aea1d0f22ca34eb697746f0`: 108 documents/chunks, 24 English/Korean queries, exact gold-span coverage 24/24. Real GPU semantic embeddings through Gateway; existing Workspace indexer/retriever. Lexical Recall@10 11/24, dense/hybrid 23/24; @50 24/24. INT8 and float32 had equal recall in this small sample although 23 query top-10 orderings changed. No retrieval algorithm was selected for product integration from this smoke. Alternative embedding capacity, high-performance reference reranking, evidence sufficiency/no-answer and independent validation remain unverified. The original candidate-recall gate and frozen benchmark are unchanged.

## Qualification status

| Check | Result |
| --- | --- |
| DQ-01 local service health | PASS for five isolated services; provider generation separate |
| DQ-02 real chat | BLOCKED: configured NVIDIA calls failed; no successful model reply recorded |
| DQ-03 real tool calling / streaming | UNVERIFIED; deterministic transport tests passed |
| DQ-04 semantic embedding / RAG | Real embedding and small synthetic retrieval smoke PASS; release-quality targets UNVERIFIED |
| DQ-05 memory persistence / revision | Deterministic coverage passed; actual model recall UNVERIFIED |
| DQ-06 workspace read/write | Portable deterministic qualification PASS |
| DQ-07 DOCX / PPTX | Portable P5 FAIL: vision_grant_unavailable; documents were not promoted |
| DQ-08 vision / safe commit | Required-unavailable path preserved; real Vision UNVERIFIED |
| DQ-09 HD2AI Canvas streaming | Frontend built and five R3.4 scripts passed; real-model UI E2E UNVERIFIED |
| DQ-10 provider switching / capability | Contract scaffolding only; real capability UNVERIFIED |
| DQ-11 runtime regression | Partial; full-suite failures retained |

AGCore initial Windows full suite: 1,134 passed / 179 skipped / 13 failed. Twelve failures involved Windows symlink privileges; one transaction test returned UNVERIFIED in the full run but passed in the focused run. Do not erase or relabel these failures. Later context/retry/archive/memory/transaction focused set: 38 passed, plus the linear-compaction regression and memory set: 11 passed. AGTools: 188 passed / 3 skipped. Gateway: 103 passed / 5 skipped. Adapter: 7 passed. HD2AI TypeScript/Vite build passed, five R3.4 scripts passed. Existing npm audit reports three high-severity findings; dependency remediation remains separate.

The scripted portable qualification passed P1–P4 and P6. P5 DOCX/PPTX remained partial because the required Vision grant was unavailable. No verification policy was bypassed to make this pass. Scripted provider success is not real-model success.

## Provider and remaining work

The user entered `https://integrate.api.nvidia.com/v1`, model `nvidia/nemotron-3-super-120b-a12b`, and declared 524,288 context / 16,384 output tokens. These limits were not independently established by provider metadata. Calls returned sanitized provider errors; the first implementation omitted original HTTP status. Status diagnostics and explicit Nemotron `enable_thinking=false` selection were then added. Restart erased the memory-only key; the running adapter is unconfigured pending local re-entry. No successful NVIDIA generation, Oracle, streaming or tool-calling qualification is claimed.

The five-case synthetic Oracle runner is ready and stops on the first prompt/schema failure. Re-enter approved credentials only in the local adapter. Run gold, empty, hard-negative, conflicting-revision and current-memory cases before a larger benchmark. Next: live Provider and same-runtime Mode A/B qualification; proper retrieval development validation/capacity/reranker experiments; natural-language memory updates and semantic compacting; Office renderer/Vision closure; hosted four-platform qualification. Private/blind and Pi/Nano production qualifications remain externally dependent. Production cutover steps remain documented but unexecuted.
