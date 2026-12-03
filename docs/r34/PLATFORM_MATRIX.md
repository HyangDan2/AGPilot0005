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
- The request used the public service, which the pinned stack did not register in its AGCore policy bindings. Authentication rejected it before workflow authorization. After registering the least-privilege service in the fixture, the macOS ARM64 real-process HTTP recheck of the structured denial passed (1 test; 3.62 seconds).
- The archive reached SKIPPED with `unsupported_media_type`. The poller omitted that terminal state. The updated fixture keeps the no-expansion, exact-byte and byte-accounting assertions and checks the actual reason. The isolated Pi retest on AGCore `99b41cee40255045a935aee4c21f5ed9b7b59a2f` passed in 7.80 seconds.
- The conversation attachment returned zero federated hits for a known synthetic token. The visibility filter continues to require the conversation tenant stamp. The original AGTools pin `fd12642dfe07942d82ed085afb2d0e7c176b6d8c` predates the attachment indexing bridge. The isolated Pi retest on the same AGCore candidate and alternate AGTools pin `a47761cf1c13d81df1d1f4f4b09658ab3cadd55e` passed in 7.59 seconds. Full pinned qualification remains open.

## Hosted CI

- [Original run](https://github.com/HyangDan2/AGPilot0010/actions/runs/47045640195) retained for provenance. The historical AGTools pin did not contain the R3.2 OCR tests; the OCR job also failed portable RAG, Office and OCR contracts.
- [Revised run](https://github.com/HyangDan2/AGPilot0010/actions/runs/47046274420) freezes AGCore at `52efe26b8c1caa09244b9ff7b1a76008e8ac5018` and uses the OCR-capable AGTools pin. The Ubuntu OCR job recorded five AGTools tests passing, and the portable RAG (P4) and Korean/English OCR (P7) checks passed. Portable Office (P5) still failed on DOCX and PPTX creation. The suite used synthetic provider inputs.
- The original Ubuntu run found that the verification gate changed the browser workspace handoff error. Candidate `78de0dbedfdafa0ebbb92f1b31f8a5a270e40fb4` restores the existing client handoff and passed the affected case plus 22 nearby Canvas and transaction tests on macOS ARM64. This correction has targeted evidence; the hosted matrix above used the earlier snapshot.

## Recovery Final rerun

The 169 baseline Linux skips were classified from the hosted JUnit artifact. Separate pinned qualification covers 83 tests requiring the AGTools checkout and 77 requiring the Gateway/AGTools stack. The remaining nine split into five no-sandbox cases covered by sandbox-aware checks, two live AGTools engine tests, one AGTools-source test, and one Gateway import-path test. The two engine cases have a targeted isolated run on macOS. The last two require their matching dependencies before qualification.

The Pi rerun of the released-candidate code exercised explicit memory revision, REST/SSE partial verification, MCP registration on a sandbox-capable host and least-privilege workflow denial. All four passed. A real isolated AGTools process passed the Office engine checks, including opening newly created DOCX/PPTX and preserving XLSX formulas and the original.

The [recovery hosted run](https://github.com/HyangDan2/AGPilot0010/actions/runs/47174844288) pins AGCore to `f52924f8b184c35336eb5d6b13bc0ee05e364323`. Its Ubuntu OCR job passed five OCR unit tests and integrated retrieval/OCR. Its P5 Office BYOK case is still failing on DOCX/PPTX publication because the portable fixture lacks a qualified pre-save Vision path. A separate real-model smoke used actual Pi AGTools renders and a local reference Vision model.

The recovery hosted Linux x86_64 job recorded 1,155 Core passes and 239 pinned integration passes; its Office P5 kept the job red. Hosted ARM64 reproduced a warm archive timing assertion around 167 ms. A targeted test with the same fixture on the Pi reported 40.30 ms cold assembly and a 3.60 ms warm median with no recompaction. Hosted macOS reported a framework-library omission from sandboxed Python. A subsequent code change permits only the framework binary for the selected interpreter, subject to the existing protected-path filter. The local targeted macOS cases and synthetic framework layout check passed; that correction was outside the hosted run's pin.

Windows reported an archive endpoint timing/persistence-test failure and a POSIX file-mode assertion. The candidate holds archive success until the runner publishes its terminal event, and the Gateway suite keeps numeric POSIX mode assertions on POSIX. Windows ACL qualification remains independent. The archive profile on macOS identified repeated SQLite lineage scans. The revised query returned identical ordered 501-row results in 1.12 ms versus 155.75 ms in the before/after sample. The focused archive, permissions, memory and REST/SSE suites passed 41 tests. The [revised candidate matrix](https://github.com/HyangDan2/AGPilot0010/actions/runs/47177939221) exercises these corrections.

On the revised candidate, Linux x86_64 recorded 1,156 Core passes and 239 pinned integration passes. Linux ARM64 recorded 1,159 Core passes, including the previously failing warm archive test. Both jobs still failed the portable Office P5 contract. The Pi focused recheck on the same runtime revision passed 15 tests.

The revised hosted macOS run advanced past the original dyld binary error and exposed a separate launcher-directory metadata denial. The subsequent targeted fix permits metadata access only to literal launcher ancestor paths and keeps the filtered content allowlist. Two real framework Python launcher paths on the Mac successfully imported the standard library inside the sandbox, and five targeted tests passed. The targeted repair still needs a hosted macOS rerun.

The revised hosted matrix finished with a failing gate. Windows recorded 1,146 Core, 188 AGTools and 92 Gateway passes. Explicit profile validation and conversation persistence passed. Its separate pinned suite stopped in the state isolation guard and portable Office P5 failed. A subsequent targeted repair makes Workspace honor the configured core state directory, pins that directory in the test harness and retains the fail-closed guard without using POSIX-only `getuid`. The targeted local suite passed 33 tests. The final portability-only source changes were verified locally and require a fresh hosted rerun once the Office fixture has a qualified Vision path.
