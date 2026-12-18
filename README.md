# plane-mcp

An MCP server for **Plane Community Edition**. It gives LLM clients a scoped,
auditable path to read, create and update work items and comments. v1 targets
**Open WebUI** (Streamable HTTP + bearer token); agent clients can attach later.

> **Independent project.** This is not affiliated with, endorsed by, or
> supported by Plane. "Plane" is used only to describe compatibility. This
> server talks to Plane over its documented REST API; it contains no Plane code.

---

## The guarantee: nothing can be deleted

Deletion is not *refused* by a check — it is **absent**. There is no delete tool,
no archive tool, and no page, cycle, intake, admin or member surface. No such
function exists in the source; a test walks the AST to prove it
(`tests/test_packaging.py`).

## Tools

| Tool | Kind | Purpose |
|---|---|---|
| `list_projects` | read | Projects the consumer may access |
| `list_modules` | read | A project's modules |
| `list_states` | read | A project's workflow states and their groups |
| `list_labels` | read | A project's labels |
| `list_work_items` | read | Work items, optionally by module/state/label |
| `get_work_item` | read | One work item, including its description |
| `list_comments` | read | A work item's comments |
| `create_work_item` | **write** | Create a work item |
| `update_work_item` | **write** | Change name/description/state/module/labels/priority |
| `create_comment` | **write** | Post a comment (how evidence is recorded) |

A `read-only` consumer sees only the seven readers. The three writers are hidden
**and** refused by name.

### Completion is a human decision

The server refuses to set any state whose group is forbidden (`completed` by
default). An agent that finishes work **posts a comment with evidence and leaves
the state alone**; a human moves it to Done.

---

## Security model

| Layer | Control |
|---|---|
| Tool surface | No delete tool is implemented |
| Consumer profile | Each bearer token is `read-only` or `read-write` |
| Project allowlist | Every request must be for a project in the **intersection** of `PLANE_ALLOWED_PROJECTS` and the consumer's own list |
| State gate | States in `PLANE_FORBIDDEN_STATE_GROUPS` cannot be set; the group is read from Plane, never trusted from the caller |
| Plane role | The dedicated Plane user should be Contributor on one project only (deployment step) |
| Network | Two internal Docker networks, no published ports |

Refusals happen **before** Plane is called: a blocked write leaves no request
behind, which the tests assert.

---

## Configuration

Copy `.env.example` to `.env`, `chmod 600`, and fill it in. The important value
is `PLANE_CONSUMERS`, a JSON map from bearer token to profile:

```json
{
  "<32+ char token>": {
    "name": "open-webui",
    "profile": "read-write",
    "plane_key": "<Plane personal access token>",
    "projects": ["<project uuid>"]
  }
}
```

One Plane key per consumer gives real attribution in Plane's activity log.
Startup is **fail-closed**: a missing or empty allowlist, an unknown profile, a
short token, or a consumer whose projects do not intersect the global allowlist
all abort the process.

| Variable | Required | Default |
|---|---|---|
| `PLANE_BASE_URL` | no | `http://plane.example.com:80` |
| `PLANE_HOST_HEADER` | no | `plane.example.com` |
| `PLANE_WORKSPACE_SLUG` | no | `example` |
| `PLANE_ALLOWED_PROJECTS` | **yes** | — |
| `PLANE_CONSUMERS` | **yes** | — |
| `PLANE_FORBIDDEN_STATE_GROUPS` | no | `["completed"]` |
| `PLANE_MCP_ALLOWED_HOSTS` | no | `["plane-mcp", "plane-mcp:*"]` |
| `LOG_LEVEL` | no | `INFO` |

`PLANE_MCP_ALLOWED_HOSTS` is the transport Host allowlist. Anything else is
answered with `421 Misdirected Request` before an MCP message is read.

---

## Running

### Docker (production shape)

```bash
cp .env.example .env && chmod 600 .env   # then edit
docker compose build
docker compose up -d
docker compose logs -f
```

The container runs as uid 10001 with a **read-only root filesystem**, `cap_drop:
ALL`, `no-new-privileges`, a `/tmp` tmpfs and no published ports. It listens on
`plane-mcp:8000` inside the `example-client-network` network.

### Locally (development)

```bash
uv sync --extra dev
uv run uvicorn app.entrypoint:factory --factory --port 8000
```

Set the same environment variables, or use a local `.env`.

---

## Connecting Open WebUI

| Field | Value |
|---|---|
| Type | MCP (Streamable HTTP) |
| URL | `http://plane-mcp:8000/mcp` |
| Auth | Bearer — a token from `PLANE_CONSUMERS` |

Open WebUI connects server-side, so it sends no `Origin` header and needs no CORS
configuration.

---

## Development

```bash
uv run ruff format .
uv run ruff check .
uv run mypy .          # strict
uv run pytest          # offline; no network or credentials needed
```

The suite runs entirely offline against a mocked upstream. The pagination tests
specifically cover Plane CE's known failure modes (a `next_page_results` that
never ends, grouped results, ignored query parameters), because a naive
implementation would either silently truncate or loop forever.

---

## Documentation

- `PLAN.md` — the authoritative specification (not modified).
- `NOTES.md` — findings from auditing the specification against current software,
  and every deviation, with reasons.
- `CHANGELOG.md` — dated record.

## Licence

MIT. See `LICENCE`.
