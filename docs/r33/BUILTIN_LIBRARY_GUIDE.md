# AGCore Built-in Library (WO-R33 WP-01)

The Built-in Library is the set of skills, rules, hooks, workflows, tool metadata and MCP
definitions that every AGCore deployment ships with. **Git is the canonical source.**

## Layout (`library/` in AGCore)

| Path | Kind | Notes |
|---|---|---|
| `skills/<name>/SKILL.md` | skill | YAML front matter (`name`, `version`, `description`, `scope`, `required_capabilities`, `references`, `tags`, schemas) + Markdown instructions |
| `skills/<name>/references/*.md` | skill reference | loaded only when the skill is loaded (lazy) |
| `rules/*.json \| *.md` | rules | applied as **system-layer** rules (a workspace can tighten, never loosen a limit or a protected category) |
| `hooks/*.json` | hooks | `{"hooks":[{hook_id, events[], handler, failure_policy, protected, required_permission}]}` — `handler` is a **trusted handler id**, never code |
| `workflows/*.json` | workflow | `agcore.workflow/1` definitions (see `PROJECT_CUSTOMIZATION_GUIDE.md`) |
| `tools/*.json` | tool metadata | platform availability notes merged into the catalogue |
| `mcp.json` | MCP | approved connection definitions only — no credentials (a server names a `credential_ref`) |
| `manifest.json` | integrity | per-item SHA-256 over all files; `python scripts/library_manifest.py --check` fails CI when stale |

Shipped content (1.0.0): 6 skills (document-summary, document-comparison, spreadsheet-analysis,
presentation-generation, report-generation, workspace-research — identical to the former Python
built-ins, which remain only as a fallback when `library/` is absent), `core-defaults` rules
(verification limits, memory budget, learning approval), `core-hooks` (audit, write guard,
verification flag, approval notice), 7 workflows (Document Analysis, Document Comparison,
Workspace Research, Spreadsheet Analysis, Report Generation, Presentation Generation, Artifact
Verification), platform tool notes, an empty `mcp.json`.

## Trusted hook handlers

| id | effect |
|---|---|
| `audit.record` | appends a redacted entry (ids, paths, status) to an in-process audit trail and the log |
| `security.write_guard` | refuses traversal, drive paths, `.git/`, `.agcore/hooks/`, `.agcore/mcp.json`, `.agcore/settings.json` for agent writes |
| `verification.request` | marks an event as a verification candidate (never runs verification by itself) |

Validation refuses any hook with `command`, `shell`, `script`, `python`, `exec`, `code`,
`module`, `callable` or `allow_shell`, any unknown handler and any unknown event. Hooks marked
`protected` cannot be disabled.

## Production changes (PO) — never silent divergence

The PO edits the Library in the AGCore admin console (**Built-in Library** tab, `/admin/agcore/#library`).

1. **Edit** a file → **Validate** (same validator the runtime uses).
2. **Save draft** — stored as revision *n* in the overlay (`$AGCORE_STATE_DIR/library-overlay` or
   `AGCORE_LIBRARY_OVERLAY_DIR`) with author, note, the Git checksum it was based on and an
   optimistic-concurrency check (`expected_checksum`).
3. **Submit** → **Approve** (or Reject). Only an approved revision is published; publishing
   re-validates and re-applies the runtime immediately (skills, hooks, rules; same-version skill
   edits drop the cached materialisation).
4. **Drift**: every published overlay item is reported (`production_ahead_of_git`, or
   `conflict_git_changed` when Git moved under it). The console banner and `GET /api/v1/library/drift`
   show it; `GET /api/v1/library/export` packages the changes to commit to Git.
5. **Revert to Git** removes the published overlay revision; **enable/disable** is recorded too.
6. **Import** (bundle) creates drafts only — nothing is published without approval.

Every action is in the overlay audit (`GET /api/v1/library/audit`).

## API (`/api/v1/library`)

Read (any authenticated caller): `GET /items[?kind&query]`, `GET /items/{kind}/{id}`,
`GET /items/{kind}/{id}/diff?base=git|<rev>&target=effective|<rev>`, `POST /validate`,
`GET /drift`, `GET /runtime`, `GET /hook-handlers`.
Admin: `POST /items/{kind}/{id}/drafts`, `POST /items/{kind}/{id}/revisions/{n}/{submit|approve|reject}`,
`POST /items/{kind}/{id}/enabled`, `POST /items/{kind}/{id}/revert`, `GET /export`, `POST /import`, `GET /audit`.

## Changing the Library in Git

Edit files under `library/`, run `python scripts/library_manifest.py`, commit both. The suite
(`tests/test_r33_wp01_library.py`) validates every item and the manifest.
