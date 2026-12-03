# Evidence provenance

Claude's original evidence remains in the independently verified private handoff archive and the original local Git branch. Public candidate history does not contain the private dataset or raw evidence. All measurements here identify their source run.

- Original code `3fba22b76b5bcfa5718a10321f141ac2069b9bd7` and handoff `777ceef7dc4a97f08f438bd80a4c1e5e856d9484` have revised candidate refs in the SHA mapping. The replay audit verified identical `app` trees at corresponding source checkpoints. Earlier results retain their original SHA labels.
- Pi uniform search rerun used `40173f1c3a6248b019be06803ee64df07a5de571`, Linux ARM64, 100,000 chunks and eight measured queries. Hybrid warm p95 424.70 ms; keyword 353.98 ms; vector 83.81 ms. Mean result count 8.0 remained unchanged. Mac query-plan comparison before/after found equal top candidate IDs and scores for all eight queries.
- The two supplied PDF and unrelated testbench datasets did not enter this run. Candidate qualification used the frozen R3.4 corpus locally and synthetic infrastructure probes.
- The private `qualification/` directory preserves local ablation, long-horizon context diagnostics and publication audit. It contains no provider keys. [Original qualification interpretation](../QUALIFICATION_RESULTS.md)
