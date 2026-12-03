# WO-R34 — Hardcoding Audit (WP-01, Stage A)

Baseline: AGCore `c9a3dd2`, HD2AI `0542225`, AGTools `a47761c`, Gateway `ec2e675`.
Method: AST scan of numeric literals in `app/` (418 constants) plus a manual review of every limit on
the conversation, memory, retrieval, verification and streaming paths. Only limits that change what
the model *sees* or what the user *gets* are listed. Each row is classified:

* **REMOVE** — the limit is a workaround for missing state; it goes away with the R3.4 contract.
* **DERIVE** — the value must come from the Gateway route contract / model capability / settings.
* **KEEP (security)** — a resource or abuse bound; stays, but is configurable and reported when hit.
* **FIX** — the value is wrong (silent loss, false status).

## 1. Conversation history (the root cause of “model forgets” in long chats)

| Location | Value | Effect today | Class | R3.4 action |
|---|---|---|---|---|
| `AGPilot0011/hd2ai-shared/conversation.ts:17` | `.slice(-16)` messages | Only the last 8 turns reach AGCore; older turns are gone for the model | REMOVE | Stateful sync (CONTEXT_MANAGEMENT_CONTRACT §2): client sends only the new turn + sync cursor |
| `conversation.ts:18` | 24,000 bytes | Further drops oldest messages; long answers evict whole turns | REMOVE | Same; body size is bounded by *one turn*, not by history |
| `conversation.ts:19` | `analysis_refs.slice(-6)` | Older file analyses silently unreachable | REMOVE | Refs are stored in the archive per message; assembly selects by relevance |
| `app/schemas/agent.py:46` | `history max_length=16` | 422 if a client sends more | REMOVE (legacy path kept, bounded) | Legacy `history` accepted ≤ 16 for old clients; new clients use `sync` |
| `app/schemas/agent.py:47` | `analysis_refs max_length=10` | — | KEEP (security) | per-request bound; archive holds the rest |
| `app/schemas/agent.py:43,56` | `source_refs 10`, `document_examples 3` | — | KEEP (security) | unchanged |

Raising 16 → N is explicitly not the fix (WO WP-01): at 500 turns the full history is ~1.1 MB of JSON
(measured synthetic: 268,975 estimated tokens), which exceeds nginx/Gateway body limits and would be
re-sent every turn.

## 2. Context compaction

| Location | Value | Effect | Class | Action |
|---|---|---|---|---|
| `app/runtime/context.py` rolling summary | `text[:120]`/`[:100]` excerpts | “Summary” is truncated prefixes, not semantics; decisions in the tail of a message are lost | FIX | Structured semantic summary (decisions / facts / open items / constraints) with source message ids |
| `context.py` summary placement | `role=system` message | Gateway **override** routes (hd2ai-beta, public) replace system messages → summary dropped | FIX | Summary travels as a delimited *reference block* in the user-role context section, never as instructions |
| `context.py:72-100` EMA calibration | keyed by route | Two models behind one route share one factor | FIX | key `(provider, model)` + safety margin; persisted |
| `context.py:92` EMA clamp | 0.5 – 2.5 | — | KEEP | |
| `runtime/graph.py:172` | `max_body_chars = budget*2` | public grounding cut | DERIVE | from route contract (already) – verified |
| `public_grounding.py:92` | 12,000 chars default | fallback only | KEEP | |

## 3. Project / session memory

| Location | Value | Effect | Class | Action |
|---|---|---|---|---|
| `app/library/project.py:318` | `read(max_bytes=512 KiB)` per memory file | **At ~10K entries the file read raises FILE_TOO_LARGE; the chat path is fail-open → all project memory silently disappears** (measured, `evidence/baseline-*`) | FIX (P0) | Memory index (MEMORY_ARCHITECTURE): files canonical, entries indexed per revision; no whole-file read per turn |
| `project.py:413,425,560` | 1,500 tokens / 4 entries per turn | — | DERIVE | from route input budget share (CONTEXT_MANAGEMENT_CONTRACT §5) |
| `project.py:575` | body cut at 900 chars | long entries truncated without marker beyond “…” | KEEP + report | truncation recorded in context report |
| product memory | 3 × 300 | — | DERIVE | |
| session memory | 6 × 300, **in-process only** | lost on restart | FIX | persisted (WP-03) |
| session key | `(tenant, owner, conversation)` | **service_id missing** → two services sharing ids could collide | FIX (security) | key includes `service_id` |

## 4. Retrieval (RAG)

| Location | Value | Effect | Class | Action |
|---|---|---|---|---|
| `app/workspace/config.py:149` | `search_min_score = 0.0` | top_k always filled with unrelated chunks (“filler”); no-answer impossible | FIX | calibrated floor per mode + explicit `no_answer` result |
| `config.py:102` | `index_max_chunks_per_file = 5000` | chunks beyond 5,000 silently not indexed, workspace still READY | FIX | keep bound, report **PARTIAL** + coverage |
| `embedding.py` auto mode | falls back to `local-hash-v1` | lexical hashing labelled as “vector” search | FIX | `semantic: false` capability flag, explicit degraded mode in status and answers |
| `retrieval.py` vector scan | pure-Python cosine over all vectors | O(N) per query; see baseline at 100K | FIX | numpy / FTS prefilter (allowed local acceleration) |
| RRF `k=60` | — | — | KEEP | standard |

## 5. Verification

| Location | Value | Effect | Class | Action |
|---|---|---|---|---|
| `app/verification/service.py:198` | `max_render_pages = 12` | pages 13+ never checked, report said “verified” | FIX | coverage contract: `document` / `all_pages` / `selected_pages` with counts; pages beyond batch are batched, not dropped |
| vision unavailable | → criteria skipped | looked like NOT_APPLICABLE | FIX (FIX-03) | `UNVERIFIED` when required-but-unavailable |

## 6. Streaming

| Location | Value | Effect | Class | Action |
|---|---|---|---|---|
| Gateway client `_stream_request` | tool_call deltas only accumulated | artifact invisible until the tool call closes (PO UAT “long silent wait”) | FIX | preview-only `artifact.delta` from argument deltas (ADD-01, FIX-02) |
| `app/canvas/events.py` stream | chunks a finished `generate()` | fake streaming | REMOVE from production path | dev preview only, labelled |

## 7. Not changed (security bounds, reviewed)

Upload sizes, workspace quotas, approval list sizes, tool-loop step limits, SSRF/egress allowlists,
token caps from the Gateway contract. These remain and are surfaced in errors.
