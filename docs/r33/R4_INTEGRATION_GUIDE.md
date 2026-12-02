# R4 integration guide (what R3.3 gives R4)

R3.3 is the last functional phase before R4. These are the stable surfaces R4 should build on
rather than re-implement.

## Contracts

| Surface | Contract | Stable fields |
|---|---|---|
| Library | `GET /api/v1/library/items`, `/items/{kind}/{id}`, `/drift`, `/runtime` | kind, id, source (git/overlay), enabled, protected, checksum, drift |
| Project customizations | `/api/v1/projects/{ws}/customizations[...]` | adapter, writable, limitation, files, runtime read-back |
| Memory | `…/memory`, `…/memory/context`, `/memory/remember`, `/memory/session`, `/memory/product` | entry id, category, source, verified; context `text`, `entries`, `tokens`, `budget` |
| Learning | `/api/v1/learning/{suggest,proposals,…}` | proposal_id, name, text, diff, validation, similar, evidence, status |
| Workflow library | `/api/v1/workflow-library[...]` | `agcore.workflow/1` schema; runs are ordinary R3 runs |
| Verification | `/api/v1/verification/runs[...]`, `artifact.verify` capability | verdict ∈ GO/NO_GO/UNVERIFIED/NOT_APPLICABLE, criteria, iterations, evidence |
| Commands | `GET /api/v1/commands` | `agcore.commands/1`: name, group, handler.kind, available, reason, dynamic |
| AGTools | `/verification/{capabilities,capture,capture/url,judge}`, `/render/layout`, `/render/pdf/file` | fidelity, render_mode, renderer, pages[sha256], checks[] |

All are additive; no R3.2 contract changed. `render.pdf_file` now exports whole documents (or
fails with `export_too_large` / exports an explicit `sheet`/`row_limit` range stated in
`X-PDF-Content`/`X-PDF-Range`).

## Extension points

* New trusted hook handler: add to `app/library/hook_handlers.py::TRUSTED_HANDLERS` (code review),
  then reference its id from a hooks file. Never accept code from a request.
* New built-in workflow/skill/rule: add files under `library/`, regenerate the manifest.
* New verification criterion type: `app/verification/criteria.py` (defaults per type) and, for a
  deterministic check, `AGTools app/verification/capture.py::deterministic_checks`.
* New command: `app/api/commands.py::COMMANDS` + a client handler for its `handler.kind`.

## Invariants R4 must keep

Git-canonical Library with approved overlay and visible drift; trusted hook handlers only; no
credentials in Library/project files; memory and project skills scoped to the workspace; vision
model chosen by the Gateway capability snapshot only; vision alone never GO; original revisions
preserved; Windows stdio MCP fail-closed; HTTP MCP policy unchanged; no Admin chat channel.
