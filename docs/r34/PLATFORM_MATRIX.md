# Platform matrix

| Platform | Evidence | Acceptance |
| --- | --- | --- |
| macOS ARM64 | Focused archive, session memory, index coverage, retrieval and verification contracts. HD2AI R3.4 scripts and Beta build. | Partial |
| Linux ARM64 | Pi isolated 100K uniform benchmark. Isolated Gemini compatibility and Nano embedding probes. Cross-service pinned suite is distinct from these probes. | Partial |
| Linux x86_64 | R3.4 portable CI path with pinned integration suites. | CI result required |
| Windows x86_64 | Same CI path. Review unsupported isolation transports and JUnit skips individually. | CI result required |

The Claude macOS suite recorded 1,148 passes and 169 skips. A skip is retained as unverified unless the same contract has an identified substitute. The pinned Pi reference recorded 235 passes, four failures and three skips. The failures cover MCP sandbox registration status, the capability-denial error shape, terminal archive indexing status and scoped attachment search coverage. These have separate release criteria and cannot be cleared by a global pass count. No inference from these failures has been used to waive a contract.

## Targeted Pi recheck

All four historical tests initially reproduced at candidate `40173f1c3a6248b019be06803ee64df07a5de571`.

- MCP registered the permitted tool on this sandbox-capable host and excluded the ungranted tool. The unsupported-sandbox premise and fail-closed branch require their own controlled environment.
- The request used the public service, which the pinned stack did not register in its AGCore policy bindings. Authentication rejected it before workflow authorization. A registered least-privilege service still needs a targeted check of the structured capability error.
- The archive reached SKIPPED with `unsupported_media_type`. The poller omitted that terminal state. The updated fixture keeps the no-expansion, exact-byte and byte-accounting assertions and checks the actual reason. The isolated Pi retest on AGCore `99b41cee40255045a935aee4c21f5ed9b7b59a2f` passed in 7.80 seconds.
- The conversation attachment returned zero federated hits for a known synthetic token. The visibility filter continues to require the conversation tenant stamp. The original AGTools pin `fd12642dfe07942d82ed085afb2d0e7c176b6d8c` predates the attachment indexing bridge. The isolated Pi retest on the same AGCore candidate and alternate AGTools pin `a47761cf1c13d81df1d1f4f4b09658ab3cadd55e` passed in 7.59 seconds. Full pinned qualification remains open.

[Gateway cross-platform CI run](https://github.com/HyangDan2/AGPilot0010/actions/runs/47045640195)
