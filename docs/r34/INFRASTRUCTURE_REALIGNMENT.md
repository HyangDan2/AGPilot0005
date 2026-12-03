# Infrastructure realignment

Status · **HOLD** · 2026-12-03 · Production inventory read and isolated provider tests completed.

| Active route | Primary at audit | Data boundary |
| --- | --- | --- |
| `hd2lingo-public` | `qwen3:4b-instruct` | Public lesson explanation context. Gateway profile change and cross-route regression pending. |
| `forest` | `qwen3:4b-instruct` | Moderation caller passes user-authored text. Cloud data classification at egress needs a verifiable enforcement point. The caller's four-output-token request and 3.5 s timeout require an exact-contract smoke. |
| `hd2photo` | `qwen3:4b-instruct` | Authenticated photo workflow sends original image bytes and a prompt. The source permits private content and uses a legacy envelope. Cloud eligibility and compatibility are release blockers. |

The three presets were primary bindings. No enabled route used a Qwen3:4B fallback. The installed chat aliases and the boot-time preload were present. Production Gateway and AGCore service bindings were read without restarting either service. The Nano preload remained enabled. Production Chat stayed resident while the isolated embedding checks ran. The QA-owned embedding load was released afterward.

The existing Gemini account returned metadata for `gemini-3.1-flash-lite`. Input limit 1,048,576, output limit 65,536, and `generateContent` were reported by the API. The existing Gateway Runtime generated synthetic JSON with a schema. Streamed text and tool calls passed with reasoning off and a 512-token cap. A 96-token tool-call attempt with low reasoning exhausted output. The smoke did not establish continuation after a tool result, tenant-data authorization, or production response time. [Gemini model contract](https://aistudio.google.com/docs/models/gemini-3.1-flash-lite) · [Compatibility API](https://aistudio.google.com/docs/openai)

| Embedding evidence | Result |
| --- | --- |
| Isolation | Existing QA Gateway profile and route grant, synthetic input, Nano Chat still present |
| Model and dimensions | `qwen3-embedding:0.6b`, 1024 dimensions |
| Single sample | Cold 12,476 ms, warm 121 ms |
| Historical coexistence throughput | 2.6 texts/sec from the Claude handoff |
| Dedicated qualification | Pending approved cutover. Batch 1/8/16/32/64, saturation, peak RAM/GPU, 1K/10K projections, 100K extrapolation, restart and p50/p95 require measurement in the dedicated state. |

The PO reported an automatic cost block. Account billing configuration and per-route external data classification were not independently proven. Google permits model improvement and possible human review of unpaid API inputs and outputs. Existing authorization for a local service or caller token cannot establish the classification of a user text or an image. [Gemini pricing and data use](https://ai.google.dev/gemini-api/docs/pricing) · [Gemini terms](https://aistudio.google.com/docs/terms#data-use-unpaid)

## Cutover and rollback

1. Establish route-by-route egress proof and the account quota/cost gate. Exercise synthetic request shapes through the target route, including the existing caller envelopes, error handling, streaming and tool continuation. Keep private-only workloads in their approved boundary.
2. Capture the live policy revision, affected profile and capability snapshots, model residency and warm-up state. Save a permission-restricted backup outside Git. Stage the exact changed profiles, verify existing unrelated routes and apply the Gateway revision using its atomic policy path.
3. Drain in-flight local chat requests while the new route accepts already-approved inputs. Disable the Chat warm-up and probe paths under the authorized operator context. Unload the models using Ollama's residency controls. Confirm no client or boot action brings them back. Retain the original models and Ollama service.
4. Apply the existing embedding profile and route grants, measure available capacity and use those results to set concurrency and batch admission. Check saturation, warm-up and restart recovery.
5. Before Chat shutdown, restore only the changed policy bindings if needed and reconcile concurrent policy edits using the saved revision. After shutdown, report dependency outages and fail closed. Any decision to re-enable local Chat during rollback is a manual PO decision.

## Recovery Final hardware observation

The isolated Pi Gateway semantic run used the existing Nano route and returned 1,024-dimensional embeddings. It took 414.5 s for 266 requests across two Dev variants and query comparisons. The observed coexistence snapshot showed approximately 812 MiB available on Nano while both models were resident; this is a sample rather than a measured peak or dedicated-node throughput.

The local-Qwen Oracle produced seven responses before a timeout. The Nano rebooted during the broader evaluation window and later Ollama reported no resident models. An attempt to restore the previous 4,096-context Chat residency timed out during llama-server loading. The reboot reason is unconfirmed. Further Nano inference was stopped, and there was no production route, systemd or deployment change. Validate existing Chat readiness before adding more Nano load. Route-by-route external-data authorization remains the cutover blocker.

Final read-only inspection confirmed that `qwen3:4b-instruct` had returned to 4,096-context residency with a 3.2 GB GPU allocation and indefinite keep-alive. The cause of the preceding reboot remains open. This inspection did not exercise a production inference request.
