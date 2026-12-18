# plane-mcp

An MCP server for **Plane Community Edition**, giving LLM clients a scoped,
auditable path to read, create and update work items — and to read and post
comments. It is built for Open WebUI (Streamable HTTP + bearer token) in v1 and
for agent clients later.

> **Independent project.** This is not affiliated with, endorsed by, or
> supported by Plane. "Plane" is used only to describe compatibility. This
> server talks to Plane over its documented REST API; it contains no Plane code.

## The guarantee

Deletion is not refused — it is **absent**. There is no delete tool, no archive
tool, and no page/cycle/intake/admin surface. The tool list is:

| Tool | Kind |
|---|---|
| `list_projects` | read |
| `list_modules` | read |
| `list_states` | read |
| `list_labels` | read |
| `list_work_items` | read |
| `get_work_item` | read |
| `list_comments` | read |
| `create_work_item` | write |
| `update_work_item` | write |
| `create_comment` | write |

A `read-only` consumer never sees the three writers; a `read-write` consumer
sees all ten.

## Status

Under construction. See `NOTES.md` for the audit of the specification against
current SDK behaviour.

## Licence

MIT. See `LICENCE`.
