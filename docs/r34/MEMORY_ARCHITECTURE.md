# WO-R34 — Memory Architecture (WP-03 / FIX-01) — Stage A draft for freeze

## 1. R3.3 as measured (baseline, Pi ARM64)

Per chat turn `turn_memory_context` → `memory_context` does: read `settings.json`, list **every file
of the workspace** (`_files`, recursive), read and parse **all four memory files**, score **every
entry** with token overlap, then pick ≤ 4 entries within 1,500 tokens.

| Entries | memory_context p50 | first call | peak alloc |
|---|---|---|---|
| 100 | 104 ms | 129 ms | 0.2 MB |
| 1,000 | 368–384 ms | 516 ms (cold) | 1.4 MB |
| 10,000 | **fails** — `FILE_TOO_LARGE` (512 KiB read cap per memory file) | | |

Because the chat path is fail-open, the 10K failure means **project memory silently disappears**
from every turn (finding P0-MEM-1). Session memory is in-process only (lost on restart, P1-MEM-2);
its key lacks `service_id` (P1-MEM-3, scope). Ranking is lexical only (no paraphrase recall).

## 2. Design (no new memory engine; reuse workspace store + RAG index)

* **Canonical:** the `.agcore/memory/*.md` files stay canonical (Git/overlay/revisions as R3.3).
* **Derived index:** each entry becomes a row in a `memory_entry` table in the workspace store DB
  (same SQLite file as the RAG index) and is embedded/indexed through the existing workspace
  chunk/FTS/vector tables under a reserved namespace `memory:` — derived, rebuildable, never edited.

```
memory_entry(workspace_id, entry_id, memory_type, category, title, body_hash, file_id, file_revision,
             status('active'|'superseded'|'tombstoned'), supersedes, created_at, updated_at, verified,
             source, scope_service_id)
```

### 2.1 Memory types

| Type | Store | Lifetime | Example |
|---|---|---|---|
| Working | archive turn window + summary (CONTEXT_MANAGEMENT_CONTRACT) | conversation | current task state |
| Episodic | conversation summary fields (`decisions`, `facts`) per branch | conversation, persisted | "we chose Seoul region" |
| Semantic | project memory entries (`architecture`, `decisions`) | project, Git | "DB port 5432 for staging" |
| Procedural | `lessons-learned`, skills (R3.3 skill learning) | project / library | "run migrations before deploy" |

### 2.2 Lifecycle

* **Revision:** update writes a new file revision (R3.3) and a new `memory_entry` row; the previous row
  becomes `superseded` (kept for history/diff, not retrieved).
* **Tombstone:** delete marks `tombstoned` with timestamp; the entry is removed from the file; the
  index row stays so a stale cache/embedding can never resurrect it.
* **Conflict detection:** on add/update, nearest neighbours (lexical + vector) with similarity ≥ 0.82
  in the same category are returned as `conflicts` (existing R3.3 `conflicts()` extended); the UI/agent
  must choose supersede/keep-both.

## 3. Fast path / deep path (FIX-01)

**Fast path (every turn, no LLM call):**
1. Revision check: `(workspace_id, memory_revision_vector)` — a tuple of the four file revisions read
   from the store row (one indexed query, no file list, no file read).
2. If unchanged → in-process cache of the parsed entry table (keyed by revision vector, LRU per
   workspace, bounded).
3. Candidate generation: FTS5 over `memory:` chunks (top 32) ∪ vector top 32 (if the embedder is
   semantic) ∪ pinned (`decisions` marked critical).
4. Rerank (lexical overlap + vector score + recency + verified flag), budget-fit.
5. Target: **p95 ≤ 40 ms at 10K entries** on the Pi (Stage A target; see §5).

**Deep path (only when triggered):** explicit "remember/recall" intent, conflict on write, or
fast path returned nothing while the turn references the past ("지난번", "earlier", "we decided").
May use one retrieval-agent step (bounded: 1 extra model call, 1,500 tokens) — counted in
`extra_llm_calls`.

**Write path:** add/update writes the file (canonical) and **synchronously** upserts the
`memory_entry` row and its FTS row in the same request (read-after-write consistent for the next
turn); embedding of the *changed entry only* is done inline if ≤ 8 entries changed, otherwise queued
(the entry is retrievable by FTS immediately, by vector once embedded — reported as
`memory_index: partial`). Unchanged entries are never re-embedded (keyed by `body_hash`).

**External edits** (Git pull, editor): the workspace indexer already sees new revisions; a
revision-vector mismatch triggers a diff-based re-parse of only the changed category file.

## 4. Scope isolation

Every read is keyed by `(tenant_id, owner_id, service_id, workspace_id)`; session memory key becomes
`(tenant, owner, service_id, conversation_id)` and is persisted in the conversation archive DB.
Product memory stays per `(tenant, service)`. Tests: cross-service, cross-owner, cross-workspace reads
return nothing; leakage target = 0.

## 5. Targets (FIX-05, Pi ARM64, same device as baseline)

| Metric | R3.3 baseline | R3.4 target |
|---|---|---|
| memory fast path p95, 100 entries | 131 ms (p50) | ≤ 25 ms |
| memory fast path p95, 1K entries | 371 ms | ≤ 30 ms |
| memory fast path p95, 10K entries | fails (silent loss) | ≤ 40 ms, **0 failures** |
| extra LLM calls per ordinary turn | 0 | 0 |
| re-embeddings of unchanged entries | n/a | 0 |
| read-after-write (next turn sees update) | yes (no cache) | yes (100 %) |
| peak RAM, 10K entries | n/a | ≤ 64 MB above process baseline |
| Long-horizon Fact Recall / Critical Decision Recall | measured Stage E | ≥ 95 % / 100 % |

## Session notes and archive recovery

Session notes are bounded rows in the existing SQLite conversation archive. Writes and scope-local pruning are transactional. The key includes tenant, owner, service, conversation, workspace and branch. Existing endpoints default to the main branch and respect the verified workspace binding. A turn reads only the latest six notes. The former in-process notes had no persistent migration source.

The existing archive incrementally indexes completed messages with FTS and migrates the existing archive once. Compacted conversations can surface bounded, cited excerpts from the current lineage with zero extra LLM calls. Wrapped excerpts are reference data. An older value may still appear in historical reference evidence; stale-value resolution and live answer fidelity remain acceptance gates.

## Recovery Final · explicit session revisions

The existing scoped session-note endpoint accepts optional `supersedes_id`. The archive atomically replaces the active note and preserves the old payload and successor link. The runtime reads the active projection. Authenticated callers can request history explicitly with `include_history`; the same tenant, owner, service, conversation, workspace and branch key applies. A missing, reused, stale or cross-scope predecessor returns a conflict. An explicit deletion preserves the existing removal semantics for the specified note.

The frozen 500-turn fixture was also exercised with known source links as structured revision input. Its deterministic projection retained 51/51 current sources, excluded all eight superseded fact sources, and kept the 1,000 original messages. This test uses oracle annotations for fact identity and supersession. Natural-language extraction and 500-turn production answer acceptance remain unqualified. A separate local reference model evaluation supplied the projected records and measured exact answers.

The real local reference model matched current values exactly on 11/41 fact probes, including 2/8 revised facts, and 3/10 decisions. It gave zero exact superseded values. These are answer scores under explicit oracle annotations and are below the release thresholds. The candidate also uses indexed parent lookups for the archive lineage and preserves REST write ordering with the terminal event.
