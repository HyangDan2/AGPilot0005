# Project customization and memory (WO-R33 WP-02/03/04/05)

A project keeps its own memory, skills, rules, hooks, workflows, MCP definitions and settings in
its folder, so they travel with the repository and survive restarts:

```
<project>/.agcore/
  MEMORY.md                 index (AGCore-managed block between agcore:index markers + free text)
  memory/architecture.md    one "## title" section per entry, metadata in an HTML comment
  memory/decisions.md
  memory/known-issues.md
  memory/lessons-learned.md
  skills/<name>/SKILL.md    workspace-scoped skills (same format as the Library)
  rules/*.json|md           existing R3 workspace rules path
  hooks/*.json              trusted handler ids only
  workflows/*.json          agcore.workflow/1 definitions
  mcp.json                  approved definitions only (no credentials)
  settings.json             {"memory": {"enabled", "context_budget_tokens", "max_entries_per_turn"}}
```

## Providers

All reads and writes go through the workspace manager with the caller's scope (a project is only
visible to whoever may open its workspace).

| Workspace | Adapter | Writes | History/diff |
|---|---|---|---|
| server managed | `server_managed` | yes | workspace revisions |
| mounted folder / desktop | `writable_folder` | yes, real files | workspace revisions (external edits sync as new revisions) |
| read-only folder | `read_only_folder` | no (stated) | read |
| browser folder | `browser_snapshot` | **no** — the server holds a snapshot; edit in the folder and re-sync (stated in the UI) | read |

## Memory

Entry metadata: `id`, `source` (user / `conversation:<id>` / learned), `created`, `updated`,
`verified`. Operations: create, update (incl. moving category, marking verified), delete, search,
conflict detection (same title or similarity ≥ 0.55 → `409 memory_conflict` unless forced),
revision history and diff, export/import bundle. Secrets are refused.

**Scopes**: global (Library rules), product (per tenant+service, admin-managed,
`/api/v1/memory/product`), workspace (`.agcore`), session (per conversation, in process only,
`/api/v1/memory/session`).

**Context assembly** (every agent turn, rides the *user turn* because Beta/Public routes override
system messages): session notes of this conversation, up to 3 relevant product entries, and the
workspace block — a header plus only the entries relevant to the message (title/body similarity),
capped by `memory.max_entries_per_turn` and `memory.context_budget_tokens`; unverified entries are
labelled and must not be stated as fact. Preview it: `GET …/customizations/memory/context?query=`.
Turn off with `AGCORE_PROJECT_MEMORY_ENABLED=false` or `settings.json`.

## Skills, rules, hooks (runtime)

* **Skills** — a per-workspace engine layers the project's skills on the Library. A project skill is
  never visible from another workspace, two workspaces may both have `release-notes@1.0.0`, a
  project skill with a Library skill's name is reported as `shadows_library_skill` and not
  registered, and the engine is rebuilt on any content change (no stale cache).
  Use with `/skill <name> <request>`.
* **Rules** — read through the workspace manager (every provider), applied as the workspace layer.
* **Hooks** — registered on the shared registry, gated to events of their own workspace.

Every write answers with `runtime` — what AGCore now holds (registered skills and conflicts, hook
ids, effective rules, workflow validity); the HD2AI panel shows this read-back.

## Skill learning (`/learn`, natural language, completion suggestion)

verify (completed run, ≥1 successful tool call) → extract (Gateway model, `task_instructions`,
reasoning off; only tool names and argument *names* are sent) → dedupe (name clash → `-2`;
similar skills listed) → propose (SKILL.md, diff, validation) → **human approval** (editable) →
persist (`.agcore/skills/<name>/SKILL.md`, create-only) → refresh (registry confirms) → reuse.
A completion-time suggestion is offered once per run fingerprint (approve, reject or dismiss
marks it seen). The Library is never changed by learning.

## Workflow library (`/workflow`)

`agcore.workflow/1`: `id`, `version`, `name`, `description`, `inputs[]` (`name`, `type` ∈ string,
number, boolean, document_id, workspace_file_id, path, json; `required`, `default`),
`required_capabilities`, `steps[]` (PlanStep contract; bindings `$context.inputs.<x>`,
`$outputs.<step>.<path>`, `$scope.workspace_id`, `{"$template"…}`), `approval_gates`,
`verification.criteria`, `output`, `recovery`. Validation checks step ids, dependencies (no
forward refs), bindings to declared inputs and earlier dependent steps, capability names and
availability. Running creates an ordinary R3 run (approval gates, checkpoint, resume, recovery
unchanged); a `document_id` input may name a workspace file (`wsfile:<id>`), registered with
AGTools first. Library workflows can be cloned into the project and edited there.
