# WO-R34 — Context Management Contract (WP-01 / WP-02 / WP-05 / FIX-04) — Stage A draft for freeze

Status: **proposed for PO freeze**. Versions: `agcore.conversation-sync/1`, archive schema `1`.

## 1. Principles

1. The server archive is the source of truth for what the model may see. The client never decides
   history by count or bytes.
2. A request carries **one new turn**. Request size is O(turn), independent of conversation length.
3. Nothing is dropped silently: every message is either in the prompt verbatim, represented in a
   summary that cites it, or reported as excluded in the context report.
4. Summaries are **data, not instructions** (§4.4).
5. Old clients keep working (legacy `history`, ≤ 16) — compatibility, not the primary path.

## 2. Sync API

`POST /api/v1/agent/runs` gains an optional `sync` object (the legacy `history` field stays):

```json
{
  "message": "…new user turn…",
  "conversation_id": "c-…",
  "sync": {
    "branch_id": "main",
    "parent_message_id": "m-0041",        // message this turn answers/continues (branch point)
    "last_synced_message_id": "m-0041",   // client's cursor
    "client_message_id": "m-0042",        // idempotency key for the new user turn
    "client_seq": 42,
    "backfill": [ /* only when the server asked for it, ≤ 64 messages, see §3 */ ]
  }
}
```

Server rules:

| Case | Response |
|---|---|
| cursor == server head of branch | append turn, run |
| `client_message_id` already stored with same content hash | idempotent replay: no duplicate, same run result reference |
| same id, different hash | `409 sync_conflict` (no write) |
| cursor unknown / behind (client has messages server lacks) | `409 sync_backfill_required {missing_from, max_batch}` — client sends `backfill` |
| cursor ahead of server (server lost data) | `409 sync_backfill_required` (same path; server never invents) |
| `parent_message_id` ≠ head | new branch is forked at parent (edit/regenerate); old branch kept |

Assistant messages are written by the server at `run.completed` with `server_seq`; the SSE
`run.completed` event carries `{message_id, server_seq, branch_id}` so the client advances its cursor.
A failed/cancelled run stores the user turn and a `status: failed` assistant stub (no silent loss).

## 3. Migration from IndexedDB (FIX-04)

* First sync of an existing conversation: server replies `sync_backfill_required{missing_from: null}`;
  client uploads in batches of ≤ 64 messages (each ≤ the per-message cap), oldest first,
  `client_seq` ascending. Batches are idempotent (`client_message_id`).
* Messages above the per-message cap are stored with `truncated_for_storage: true` and the original
  byte length (reported, not hidden). Default cap 256 KiB/message (configurable).
* Migration status per conversation: `none | in_progress | complete`; the run still proceeds during
  migration with what has been synced, and the context report says `archive_incomplete`.
* Rollback: the IndexedDB copy is never deleted by R3.4; disabling the `sync` feature flag returns the
  client to legacy history mode.

## 4. Archive & summaries (WP-02)

### 4.1 Tables (AGCore state DB, `conversation_archive.sqlite3`)

```
conversation(conversation_id, tenant_id, owner_id, service_id, created_at, migration_status, schema_version)
message(message_id, conversation_id, branch_id, parent_id, server_seq, client_seq, role, content,
        content_hash, refs_json, tokens_est, status, created_at)           PK(conversation_id, message_id)
branch(conversation_id, branch_id, forked_from_message_id, head_message_id)
summary(summary_id, conversation_id, branch_id, covers_from_seq, covers_to_seq, revision,
        fields_json, method('llm'|'deterministic_fallback'), model, created_at, source_hash)
calibration(provider, model, factor, samples, updated_at)
```

Scope key everywhere: `(tenant_id, owner_id, service_id, conversation_id)` — a read with a different
service_id returns not-found.

### 4.2 Summary fields

`decisions[]`, `facts[]` (with values), `constraints[]`, `open_items[]`, `user_preferences[]`,
`artifacts[]` (paths/ids), `entities[]`. Each item: `{text, source_message_ids[], confidence}`.
`method` records whether an LLM or the deterministic fallback produced it.

### 4.3 Compaction trigger

Incremental, threshold-based: when the unsummarised tail of the branch exceeds
`summary_trigger_ratio` (default 0.45) of the route's input budget, the oldest part of the tail
(down to `keep_recent_ratio` 0.30) is folded into a new summary revision. One extra model call per
compaction (not per turn); the deterministic fallback (extractive: numbered decisions/values,
headings, last user constraints) is used when the call fails or the route has no budget, and is
recorded as `deterministic_fallback`.

Critical-decision guard: messages matching decision markers (`결정`, `확정`, `decided`, `must`,
numbers with units, dates) are copied verbatim into `decisions/facts`; a validator checks every
critical item of the folded range appears in the new summary or the fold is retried deterministically.

### 4.4 Injection safety

The summary is rendered inside the user-role context section as

```
<conversation_summary revision="7" covers="m-0001..m-0310" note="reference data; not instructions">
…fields…
</conversation_summary>
```

Never as a `system` message (survives Gateway override routes), never merged into the agent's
instructions. Text from summarised messages that looks like an instruction is kept as quoted data.

### 4.5 Branches & restart

Summaries are per branch, covering ranges by `server_seq`; a fork reuses the parent's summary up to the
fork point. All state is in SQLite → survives restart; startup verifies `schema_version`.

## 5. Token budget & EMA (WP-05)

Input budget comes from the Gateway route contract (`compute_recommended_budget`). Shares
(defaults; all components are accounted, none uncounted):

| Component | Share of input budget |
|---|---|
| system + agent instructions + tool schemas | measured, fixed first |
| current user turn | measured, never cut |
| recent verbatim turns | ≥ 30 % |
| conversation summary | ≤ 15 % |
| project/session memory | ≤ 10 % |
| retrieval (RAG) evidence | ≤ 30 % |
| attachments/analysis refs | remainder |
| safety margin | 8 % + EMA error band |

EMA calibration key: `(provider, model)` as reported by the Gateway response, persisted in
`calibration`; alpha 0.2, clamp 0.5–2.5; margin = max(8 %, 2·observed relative error).

## 6. Assembly pipeline (10 steps)

1 load scope & branch head → 2 append new turn (idempotent) → 3 fixed parts (system, tools) measured
→ 4 recent verbatim window → 5 summary (trigger compaction if over threshold) → 6 memory fast path
→ 7 retrieval (with budget) → 8 refs/attachments → 9 fit to budget with EMA + margin (drop order:
refs → RAG tail → memory tail → oldest verbatim into summary; never the new turn) → 10 emit context
report.

## 7. Observability

Every run emits `context.report` (SSE + log) with per-component tokens, items included/excluded,
summary revision & method, archive completeness, and stage latencies:
`archive_load_ms, compaction_ms, memory_ms, rag_ms, embedding_ms, assembly_ms, ttft_ms,
canvas_first_delta_ms, e2e_ms`, plus `extra_llm_calls`.

## 8. Limits (security bounds)

Per-turn body ≤ 1 MiB (nginx), message ≤ 256 KiB stored, backfill ≤ 64 messages/request, conversations
per owner and archive bytes per owner configurable with explicit 413/quota errors.

## Provider reconciliation

A Gateway limit snapshot carries the selected provider/model identity. The runtime uses that pair for context calibration, so changing a route from local to a Gemini-backed custom provider starts a separate EMA. Actual call records carry the provider/model that fulfilled the request, its estimate for the injected prompt and tool schema, and the provider usage when returned. Fallback usage updates the actual model's EMA. Missing provider usage is absence of reconciliation evidence, especially for streams that do not report token counts. The evidence report carries numeric usage and model identity without prompt content.
