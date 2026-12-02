# R3.3 deployment and rollback

**Status: not deployed.** Production deploy and main merges follow the existing approval policy.
R3.3 includes WO-PRERELEASE-01 (it is built on that branch), which is also not deployed yet.

## What changes in production

| Component | From | To | Runtime change |
|---|---|---|---|
| AGCore | `/var/www/releases/agcore/r32-2120993` (drop-in `92-r32.conf`) | new release dir from `feature/wo-r33` (see RELEASE_MANIFEST) | yes |
| AGTools | `/var/www/releases/agtools/r32-7d37e89` | new release dir from `feature/wo-r33` | yes |
| AI Gateway | `releases/r32-04ca6cd` | unchanged (only the CI workflow changed) | no |
| HD2AI Beta | 2026.12.01.3 | `hd2ai-2026.12.02.3.zip` (Master Admin import + assign Beta) | yes |
| HD2AI Public | 2026.11.26.1 | `hd2ai-2026.12.02.4.zip` (separate decision) | optional |
| Pi packages | — | LibreOffice 7.4.7 nogui (writer/calc/impress) — **already installed 2026-12-02 with approval**; record and rollback list in `/var/backups/hd2lab/r33-libreoffice-20261202T131552/` | already done |

No Python dependency changes (requirements unchanged; PyYAML/PyMuPDF/Pillow/python-pptx already
pinned), so the R3.2 venvs `/opt/hd2lab-r32/*-venv` are reused.

## Steps (each needs the approval of the step before it to have passed)

0. **Backup** (same procedure as R3.2): SQLite via backup API (workspace, ledger, checkpoints,
   trajectory, conversation state), tar of `/var/lib/hd2lab-agcore` and `/var/lib/hd2lab-agtools`,
   copies of the drop-ins and env files, SHA256SUMS → `/var/backups/hd2lab/r33-<timestamp>/`.
1. **Unpack** the AGCore and AGTools release archives into new release dirs (owner `pi`).
2. **State**: R3.3 writes under `AGCORE_STATE_DIR` (default `/var/lib/hd2lab-agcore`, owned by
   `pi`): `library-overlay/`, `memory/product.json`, `learning/state.json`, `verification/`.
   Nothing to migrate; directories are created on first use.
3. **Tool profile**: add `artifact.verify` to the Beta profile (`beta-r2`) in
   `tool_policy.json` (stored policy; the default profile only applies on first boot).
4. **Drop-ins**: new `93-r33.conf` for AGCore and AGTools pointing `WorkingDirectory`/`PYTHONPATH`
   to the new release dirs (keep `92-r32.conf` untouched for rollback). Optional env:
   `AGCORE_LIBRARY_ENABLED`, `AGCORE_VERIFICATION_ENABLED`, `AGCORE_PROJECT_MEMORY_ENABLED`
   (all default on), `AGCORE_LIBRARY_OVERLAY_DIR` (default under the state dir).
   AGTools keeps its vision binding (`91-wo-int03-vision.conf`: route `hd2ai-beta`,
   capability file `/etc/hd2lab-agcore/agtools-vision-capability.json`).
5. **Restart** `hd2lab-agtools` then `hd2lab-agcore`; check `/api/v1/health`,
   `/api/v1/library/drift` (in sync, manifest ok), `/api/v1/verification/capabilities`
   (libreoffice + chromium + vision available), `/api/v1/commands`.
6. **Smoke** on the Beta route as `hd2ai-beta-qa`: `tests/uat_live/run_verification_live.py`
   and `run_workflow_live.py` (W1–W5).
7. **HD2AI**: import `hd2ai-2026.12.02.3.zip` in Master Admin and assign Beta; PO device UAT.
8. Public: separate approval.

## Rollback

* Services: `rm 93-r33.conf` → `daemon-reload` → restart (returns to `92-r32.conf`, R3.2).
  R3.3 state directories are ignored by R3.2; nothing to undo.
* HD2AI: assign the previous release (2026.12.01.3) in Master Admin.
* LibreOffice (only if wanted): `apt-get remove` the packages listed in
  `/var/backups/hd2lab/r33-libreoffice-20261202T131552/added-packages.txt`; no service uses it
  under R3.2.
* Data: restore from the step-0 backup only if a data problem is found (R3.3 does not migrate
  existing tables).
