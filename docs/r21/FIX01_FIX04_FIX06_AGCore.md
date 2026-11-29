# R21 FIX-01 / FIX-04 / FIX-06 — AGCore (AGPilot0005)

Branch `feat/r21-document-knowledge-engine`. Additive only: no existing signature, response field
or policy changed. `main` merge and production deploy were not executed.

## FIX-01 — real Embedding path and Hybrid RAG

| Before | Now |
| --- | --- |
| `GatewayEmbeddingProvider` failed closed with `gateway_embedding_endpoint_not_available`; only the offline hash provider or a separately configured remote endpoint produced vectors | `GatewayEmbeddingProvider` calls the AI Gateway's `POST /internal/{route}/embeddings`, taking the **model from the Gateway capability snapshot**, batched (≤64 per request), L2-normalised, and adopting the dimension the Gateway reports |

- Settings (`AGCORE_WORKSPACE_*`): `EMBEDDING_GATEWAY_URL` (defaults to `AGCORE_GATEWAY_URL`),
  `EMBEDDING_GATEWAY_ROUTE` (default `hd2ai-admin`), `EMBEDDING_GATEWAY_TOKEN`
  (default `AGCORE_GATEWAY_TOKEN`), `EMBEDDING_CAPABILITY_FILE`.
- `EMBEDDING_PROVIDER=auto` order: an explicit `EMBEDDING_URL` (remote) wins, then a configured
  Gateway (URL + token + capability model), then the offline local provider. `gateway` forces the
  Gateway path; nothing can make it "succeed" without configuration.
- Capability file: the Gateway's `GET /admin/ai-gateway/api/capabilities?format=knowledge` export
  (`embedding_models[]`) or the full snapshot (`models[].capabilities` contains `embedding`).
  A model name is never written in AGCore.
- No silent retry: a provider 429 becomes `gateway_rate_limited`, any other ≥400
  `gateway_http_<status>`, and the retriever degrades hybrid → keyword with
  `degradation_reason=embedding_failed` / `vector_index_empty` / `embedding_unavailable`.
- `WorkspaceIndexer` now reads `index_key`/`dimension` **after** the first batch, so a provider
  that learns its dimension from the wire (the Gateway reports `dimensions`) can index; previously
  every vector was rejected as `embedding_dimension_mismatch`.

Round-trip and degradation tests: `tests/test_r21_embedding_hybrid.py` (8). The R2 test that
asserted "the Gateway has no embedding endpoint" (`test_gateway_embedding_endpoint_is_not_assumed`)
now asserts the new contract: real endpoint, fail-closed without URL/token/capability model.

## FIX-04 — Knowledge API authentication and data isolation

- A workspace/permission failure is mapped onto the `dk/v1` error table
  (`workspace_failure_to_knowledge`): denial → `permission_denied`, missing/closed →
  `document_not_found`. A foreign workspace is never reported as "no matches".
- When the only requested source refuses, the search raises instead of returning an empty 200;
  with several sources it stays federated (no results, explicit `workspace:<code>` warning).
- `read` now proves workspace ownership (`manager.ensure_open`) before resolving the document.
- Session attachments keep deriving the AGTools tenant from the verified caller + conversation
  (`attachment_tenant`), so another owner's or another conversation's attachments are unreachable
  by construction.

Tests: `tests/test_r21_knowledge_isolation.py` (9) — foreign workspace search/read (403/404, no
content leak), merged-source behaviour, tenant derivation per owner/conversation, 401 without an
identity in production, 403 for a non-allowlisted service, 503 when `AGCORE_KNOWLEDGE_ENABLED` is
off.

## FIX-06 — R3 office capability bridge

R3's `RuntimeOfficeAdapter` maps `workspace.file.write` to `POST /api/v1/workspace/files`; that
route now exists (`app/knowledge/r3_bridge.py`, additive router in `app/main.py`):

| Method · Path | Purpose |
| --- | --- |
| `GET /api/v1/r3/office/capabilities` | machine-readable `provided`/`elsewhere` list with the endpoint each capability is served from |
| `POST /api/v1/workspace/files` | `workspace.file.write` in the R3 envelope `{capability, ok, data}` |

- Body: `{"capability": "workspace.file.write", "params": {workspace_id, path, content|content_base64, overwrite, mime_type, expected_content_hash}}`; a flat body is also accepted.
- `overwrite` defaults to **false** (R3's contract): an existing file is `409 file_exists`.
  Path escapes, foreign workspaces and blocked extensions keep the workspace manager's own
  answers (`invalid_path`, `workspace_not_found`, `unsupported_media_type`).
- `workspace.rag.search` stays at `POST /api/v1/knowledge/search` (`dk/v1`); the manifest says so.
- R3 wiring: one `RuntimeOfficeAdapter` per owning service — AGCore for the two `workspace.*`
  capabilities (`provided_capabilities={"workspace.rag.search","workspace.file.write"}`), AGTools
  for the three `office.*` capabilities. Nothing in R3 was re-implemented or modified.

Tests: `tests/test_r21_r3_office_bridge.py` (5).

## Verification

```
cd /workspace/worktrees/r21-AGPilot0005 && python3 -m pytest tests/ -q
# 1 failed, 477 passed  (the failure is the base d7a03f5 defect: test_r1_2_final_addendum
#  `_DummyNoop.create`; unchanged by this branch)
python3 -m pytest tests/test_r21_*.py -q     # all R21 suites green
```

## Remaining gates (unchanged by this work)

- Live model verification of Gateway embeddings and Vision needs a deployment with provider
  credentials; this sandbox exercises the HTTP boundary with a real request shape.
- ARM64/Windows device testing and the lock file pin remain open (WO-R21-PREDEV-CLOSE §5).
- The R3 frontend source panel wiring (`src/services/knowledge.ts`) is still R3 scope.
