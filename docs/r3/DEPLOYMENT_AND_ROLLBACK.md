# WO-INT-02 Deployment & Rollback Procedure (`integration/r3-handoff-candidate`)

> **WP-10 갱신(2026-11-29)**: 핀 SHA를 최종 후보로 교체했다. 이전 값(`9932d82` Gateway,
> `9509899` AGTools, `bf53158` AGCore, `b77f294` HD2AI)은 §3 롤백 대상으로만 남긴다.
> 근거: `docs/r3/R3_RELEASE_MANIFEST.md`, `docs/r3/qualification/WP10_CODEX_HANDOFF_AND_RELEASE_GATE.md`.

## 1. Deployment Order (Staging / Codex Integration)
Deploy in dependency order from pinned `integration/r3-handoff-candidate` SHAs:
1. **Gateway (`HyangDan2/AGPilot0010` @ `97e248b`)**
   - Verify `GET /v1/capabilities` exposes `embedding_models` and auth middleware is active.
2. **AGTools (`HyangDan2/AGPilot0006` @ `fd12642`)**
   - Ensure `python-docx`, `openpyxl`, `python-pptx`, `python-multipart` are installed.
   - Verify `GET /api/v1/r3/office/capabilities` returns `office.xlsx.analyze`, `office.docx.compare`, `office.pptx.generate` as `provided`.
3. **AGCore (`HyangDan2/AGPilot0005` @ `37c9c26` + WP-10 commit)**
   - Set required environment variables:
     - `AGCORE_R3_OFFICE_ADAPTER=runtime`
     - `AGCORE_R3_OFFICE_AGCORE_URL=<AGCore service root>`
     - `AGCORE_R3_OFFICE_AGTOOLS_URL=<AGTools service root>`
     - `AGCORE_R3_OFFICE_AGCORE_TOKEN=<AGCore credential secret>` (WP-01)
     - `AGCORE_R3_OFFICE_AGTOOLS_TOKEN=<AGTools service token>` (WP-01)
     - `AGCORE_KNOWLEDGE_ALLOWED_SERVICES=<comma-separated caller services>`
     - `AGCORE_WORKSPACE_ALLOWED_SERVICES=<comma-separated caller services>`
   - Verify `GET /api/v1/r3/office/capabilities` and `POST /api/v1/workspace/files`.
4. **HD2AI (`HyangDan2/AGPilot0011` @ `1624ca8`)**
   - Build `hd2ai-admin` and `hd2ai-beta` (`tsc -b && vite build`).
   - Route `/admin/agcore/api/v1/*` to AGCore.

## 2. Smoke Checks Post-Deploy
- Run `GET /v1/capabilities` on Gateway, `GET /api/v1/r3/office/capabilities` on AGCore & AGTools.
- Execute a gated Office workflow (`office.pptx.generate` → approval → `workspace.file.write`) and verify `evidence_coverage` + `partial` consistency in UI.
- Verify `bwrap` sandbox read-confinement (`confines_reads=true`) on target Linux host.
- **WP-01 credential checks**: `office.xlsx.analyze` must reach AGTools with `X-Owner-Id`/`X-Tenant-Id` of the run (not `default_user`/`default_tenant`) and with the AGTools token, while AGCore calls carry `X-Service-Token` of the AGCore credential; a service whose credential is removed must fail the step with `credential_missing` and send nothing.

## 3. Rollback Procedure
If any service fails smoke checks or introduces regression:
1. **Immediate Feature Flag Isolation (No Code Revert Needed)**:
   - Set `AGCORE_R3_OFFICE_ADAPTER=unavailable` (or disable workflow execution mode in Gateway/HD2AI proxy) to fail-closed R3 Office calls without affecting R2/R2.1.
2. **Per-Service SHA Rollback** (reverse dependency order):
   - **HD2AI**: revert to `63860f2` (pre-INT-01) or `main`.
   - **AGCore**: revert to `333cc6b` (FIX-05) or `4e12f7a` (`codex/r2-hotfix08b`). Note: R3 `EventJournal` is in-memory; SQLite execution ledger & checkpoints remain backward-compatible.
   - **AGTools**: revert to `ec158fe` (`feat/r21-document-knowledge-engine`) or `98113bc` (`feat/r3-workflow-extensibility`).
   - **Gateway**: revert to `f1d3b12` (`feat/r21-document-knowledge-engine`) or `e317130` (`feat/r3-workflow-extensibility`).
3. **Database / State**:
   - No destructive schema migration was introduced in `WO-INT-01`; rollback requires no DB drop.
