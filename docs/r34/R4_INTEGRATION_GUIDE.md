# R4 downstream integration

R3.4 remains HOLD. Build previews use the exact three repository pins in [the manifest](RELEASE_MANIFEST.json). R4 desktop assembly starts after the PO accepts an upstream candidate.

Use the existing Gateway calls and route IDs. AGCore owns conversation archives, session notes, workspace bounds, candidate staging and retrieval. Gateway owns credentials, model and embedding profiles. The application renders the existing event stream.

- Run the conversation sync cursor contract `agcore.conversation-sync/1` with preserved IDs, idempotent retries, bounded backfill and explicit forks. Treat archive evidence IDs as scoped conversation references.
- Render provisional artifact bytes from `artifact.delta`. Promotion uses `artifact.committed`, with integrity read-back and verification details tracked independently. `artifact.discarded` leaves the existing file authoritative.
- Handle index state `PARTIAL` separately from queued states. Index jobs carry extracted and indexed chunk counts for new jobs. Older READY rows at the previous indexing bound require audit/reindex to establish coverage.
- Account for the provider/model-bound context estimate and Gateway-observed usage. Consumers obtain capabilities through the existing Gateway/AGCore contract.
- Persist the exact release pins and device architecture. Reuse scoped auth, archive and workspace storage. Back up the state database before migration; rollback deploys the previous binaries and restores the compatible state snapshot only when reconciliation is required.

Cloud rollout, optional Vision grants, and operating rollback procedures are listed in [the infrastructure record](INFRASTRUCTURE_REALIGNMENT.md). [Qualification gates](QUALIFICATION_REPORT.md)
