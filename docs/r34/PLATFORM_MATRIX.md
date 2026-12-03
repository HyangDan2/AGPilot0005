# Platform matrix

| Platform | Evidence | Acceptance |
| --- | --- | --- |
| macOS ARM64 | Focused archive, session memory, index coverage, retrieval and verification contracts. HD2AI R3.4 scripts and Beta build. | Partial |
| Linux ARM64 | Pi isolated 100K uniform benchmark. Isolated Gemini compatibility and Nano embedding probes. Cross-service pinned suite is distinct from these probes. | Partial |
| Linux x86_64 | R3.4 portable CI path with pinned integration suites. | CI result required |
| Windows x86_64 | Same CI path. Review unsupported isolation transports and JUnit skips individually. | CI result required |

The Claude macOS suite recorded 1,148 passes and 169 skips. A skip is retained as unverified unless the same contract has an identified substitute. The pinned Pi reference recorded 235 passes, four failures and three skips. The failures cover MCP sandbox registration status, the capability-denial error shape, terminal archive indexing status and scoped attachment search coverage. These have separate release criteria and cannot be cleared by a global pass count. No inference from these failures has been used to waive a contract.
