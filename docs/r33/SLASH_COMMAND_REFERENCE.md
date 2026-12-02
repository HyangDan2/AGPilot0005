# Slash command reference (WO-R33 WP-07)

One registry for every client: `GET /api/v1/commands[?workspace_id]` returns each command's
metadata, handler descriptor and **availability for this caller** (worked out from the same tool
profile, workspace binding and capability the handler is subject to), plus dynamic items
(workflows, skills, MCP servers). Nothing in the registry grants anything; every handler is
authorised again when it runs. HD2AI's `/` palette (SlashMenu) renders it; offline it falls back to
the bundled list.

| Group | Command | Handler | Requires |
|---|---|---|---|
| 실행 | `/web <질문>` | agent run (web.search) | tool profile allows `web.search` |
| 실행 | `/fetch <URL> <요청>` | agent run (web.fetch) | `web.fetch` allowed |
| 실행 | `/doc <질문>` | agent run (document tools) | a document tool allowed |
| 실행 | `/rag <주제>` | agent run (retrieval) | retrieval tool allowed |
| 실행 | `/agent <목표>` | workflow run (plan, approvals, checkpoints) | workflow enabled |
| 실행 | `/workflow <이름>` | workflow library run (inputs dialog) | workflow enabled; lists definitions dynamically |
| 실행 | `/skill <스킬> <요청>` | agent run; AGCore applies the skill's instructions on the user turn | — (lists Library + workspace skills) |
| 실행 | `/canvas <요청>` | Canvas generation | `canvas.create_artifact` allowed |
| 실행 | `/zip <이름> <요구>` | agent run + ZIP bundler | — |
| 실행 | `/verify [요구 사항]` | verification run (dialog, timeline) | workspace bound |
| 학습 | `/learn [설명]` | skill learning proposal (review dialog) | writable workspace |
| 학습 | `/remember <내용>` | project memory (or this conversation) | — |
| 관리 | `/memory` | Customizations › Memory | — |
| 관리 | `/rules` | Customizations › Rules | — |
| 관리 | `/hooks` | Customizations › Hooks | — |
| 관리 | `/mcp` | Customizations › MCP/Tools | — |
| 관리 | `/tools` | Customizations › MCP/Tools | — |
| 관리 | `/help [명령]` (alias `/tool-guide`) | guide generated from the registry | — |

There is no `/capture` command. Natural language "이 작업을 스킬로 저장해 줘" triggers `/learn`
in a workspace conversation. An unavailable command is shown dimmed with its reason and is refused
if typed.
