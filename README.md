# plane-mcp

An MCP server for **Plane Community Edition**. It gives LLM clients a scoped,
auditable path to read and work on work items and comments. Every client
presents its **own bearer token**, and that token decides exactly which tools
the client can see and call. v1 targets **Open WebUI** (Streamable HTTP +
bearer); agent clients can attach with their own token.

> **Independent project.** This is not affiliated with, endorsed by, or
> supported by Plane. "Plane" is used only to describe compatibility. This
> server talks to Plane over its documented REST API; it contains no Plane code.

---

## The model: tokens, not profiles

Plane gives you one kind of credential — a personal access token tied to a
person — and coarse per-project roles. This server adds the layer Plane does
not: **per-token permissions**.

- A **token** is what a client presents. It is an MCP credential only.
- An **upstream** is a Plane credential. It stays inside this server and is
  never handed to a client.
- Several tokens may share one upstream. That keeps a single Plane identity in
  Plane's activity log while still letting each agent have its own scoped,
  individually revocable token.

A token's permissions come from **exactly one** of:

| Field | Meaning |
|---|---|
| `grant` | A named set of permissions shipped with the server |
| `permissions` | An explicit list, for a token that does not fit a grant |

They are never combined. "What can this token do?" has one answer, written in
one place.

### Grants

| Grant | Can |
|---|---|
| `observer` | Read projects, modules, states, labels, members, work items, comments, the archive |
| `commenter` | `observer` + post comments |
| `planner` | `commenter` + create work items + assign them (but **not** move them to In Progress) |
| `developer` | `planner` + update work items: state (excluding completion), priority, labels, module |
| `reviewer` | `commenter` + update work items + set completed states + archive |
| `maintainer` | Everything, including delete |

Only `maintainer` can delete. A token that should delete without the rest can
use an explicit `permissions` list.

### Permissions

Permissions are flat. Holding one never implies another; a permission that is
useless on its own (`work_item:update:state` without `work_item:update`) is
rejected at startup.

| Permission | Controls |
|---|---|
| `project:list`, `module:list`, `state:list`, `label:list`, `member:list` | The matching readers |
| `work_item:list`, `work_item:get`, `comment:list`, `archived:list` | Work items and comments |
| `work_item:create` | `create_work_item` |
| `work_item:update` | `update_work_item` (name, description) |
| `work_item:update:state` | The `state_id` argument |
| `state:set-completed` | Moving a work item into a `completed` state |
| `work_item:update:priority` | The `priority` argument |
| `work_item:update:labels` | The `label_ids` argument |
| `work_item:update:module` | The `module_id` argument |
| `work_item:assign` | The `assignee_ids` argument, on create and update |
| `comment:create` | `create_comment` |
| `workitem:archive`, `workitem:restore` | Archive and unarchive |
| `work_item:delete` | Delete a work item |

A tool a token lacks is **not listed** and is **refused by name** if a client
calls it anyway. A field a token lacks (such as `state_id`) is refused with a
message naming the permission, before Plane is asked.

### Completion is a decision, not a default

Moving a work item into a `completed` state needs **two** independent things:

1. the token holds `state:set-completed`, and
2. the token's upstream does not list that state group in
   `forbidden_state_groups` (default: `["completed"]`).

The default configuration therefore keeps agents out of Done while a `reviewer`
token on an upstream with `forbidden_state_groups: []` can close work. An agent
that finishes should post a comment with evidence and leave the state alone.

---

## Tools

| Tool | Permission | Purpose |
|---|---|---|
| `list_projects` | `project:list` | Projects the token may access |
| `list_modules` | `module:list` | A project's modules |
| `list_states` | `state:list` | Workflow states and their groups |
| `list_labels` | `label:list` | A project's labels |
| `list_members` | `member:list` | People who can be assigned work |
| `list_work_items` | `work_item:list` | Work items, optionally by module/state/label |
| `list_archived_work_items` | `archived:list` | Work items in the archive |
| `get_work_item` | `work_item:get` | One work item, including its description |
| `list_comments` | `comment:list` | A work item's comments |
| `create_work_item` | `work_item:create` | Create a work item |
| `update_work_item` | `work_item:update` | Change name/description (+ each field grant) |
| `create_comment` | `comment:create` | Post a comment (how evidence is recorded) |
| `archive_work_item` | `workitem:archive` | Archive a **completed or cancelled** item |
| `restore_archived_work_item` | `workitem:restore` | Return an archived item |
| `delete_work_item` | `work_item:delete` | Delete a work item (irreversible through the API) |

Plane Community Edition archives only completed or cancelled items; anything
else is refused by Plane and reported as a tool error.

### What Plane cannot do, and this server does not fake

Plane CE's `DELETE` retains the row and hides it from every API read. There is
**no purge endpoint and no un-delete endpoint**, not even for an admin; the
web UI's 60-day Trash is not exposed over the API. So there is a single `delete`
permission, and delete is permanent as far as the API is concerned. Archiving
is the only reversible removal.

---

## Security model

| Layer | Control |
|---|---|
| Tool surface | `TOOL_PERMISSIONS` maps every tool to one permission; anything unlisted is neither shown nor callable |
| Arguments | Field-level permissions; a refused field stops the request before Plane is called |
| Project allowlist | Every request must be for a project in the **intersection** of `PLANE_ALLOWED_PROJECTS` and the token's own list |
| State gate | Completion needs `state:set-completed` **and** an upstream that permits it; the group is read from Plane, never trusted from the caller |
| Upstream | The Plane key never leaves the server; one Plane identity per upstream gives real attribution |
| Plane role | The dedicated Plane user should be Contributor on one project only (deployment step) |
| Network | Two internal Docker networks, no published ports |

Refusals happen **before** Plane is called: a blocked call leaves no request
behind, which the tests assert.

---

## Configuration

Copy `.env.example` to `.env`, `chmod 600`, and fill it in.

| Variable | Required | Default |
|---|---|---|
| `PLANE_BASE_URL` | no | `http://plane.example.com:80` |
| `PLANE_HOST_HEADER` | no | `plane.example.com` |
| `PLANE_WORKSPACE_SLUG` | no | `example` |
| `PLANE_ALLOWED_PROJECTS` | **yes** | — |
| `PLANE_TOKENS` | **yes** | — |
| `PLANE_MCP_ALLOWED_HOSTS` | no | `["plane-mcp", "plane-mcp:*"]` |
| `LOG_LEVEL` | no | `INFO` |

### `PLANE_TOKENS`

One JSON object with `upstreams` and `tokens`:

```json
{
  "upstreams": {
    "default": { "plane_key": "<Plane PAT>" },
    "review":  { "plane_key": "<another Plane PAT>", "forbidden_state_groups": [] }
  },
  "tokens": {
    "<token>": {
      "name": "open-webui",
      "grant": "developer",
      "projects": ["<project uuid>"]
    },
    "<token>": {
      "name": "review-bot",
      "grant": "reviewer",
      "upstream": "review",
      "projects": ["<project uuid>"]
    },
    "<token>": {
      "name": "triage",
      "permissions": ["project:list", "work_item:list", "work_item:get"],
      "projects": ["<project uuid>"]
    }
  }
}
```

| Field | Required | Meaning |
|---|---|---|
| `upstreams.<name>.plane_key` | yes | The Plane personal access token for this upstream |
| `upstreams.<name>.forbidden_state_groups` | no | State groups never settable on this upstream (default `["completed"]`) |
| `tokens.<token>.name` | yes | Short non-secret label, used in logs and errors |
| `tokens.<token>.grant` | one of | A named grant |
| `tokens.<token>.permissions` | one of | An explicit permission list |
| `tokens.<token>.upstream` | no | Which upstream to act as; omit to use the one named `default` |
| `tokens.<token>.projects` | yes | This token's own project allowlist |

Startup is **fail-closed**: a missing allowlist, no upstreams, no tokens, a
token shorter than 32 characters, a blank `plane_key`, an unknown grant or
permission, a dependent permission without its base, `grant` and `permissions`
together, an undefined upstream, or a token whose projects do not intersect
`PLANE_ALLOWED_PROJECTS` all abort the process.

The old flat consumer table is a **hard break**: `PLANE_TOKENS` must have
`upstreams` and `tokens`, and anything else is rejected with that message.

---

## Running

### Docker (production shape)

```bash
cp .env.example .env && chmod 600 .env   # then edit
docker compose build
docker compose up -d
docker compose logs -f
```

The container runs as uid 10001 with a **read-only root filesystem**,
`cap_drop: ALL`, `no-new-privileges`, a `/tmp` tmpfs and no published ports. It
listens on `plane-mcp:8000` inside the `example-client-network` network.

### Locally (development)

```bash
uv sync --extra dev
uv run uvicorn app.entrypoint:factory --factory --port 8000
```

Set the same environment variables, or use a local `.env`.

---

## Tokens: create, change, revoke

Tokens live only in `PLANE_TOKENS` in `.env`. There is no database and no API
to manage them: a token is a key in the JSON, and a change takes effect on the
next restart.

**Create a token**

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Add it under `tokens` with a `name`, one of `grant`/`permissions`, and its
`projects`, then restart the container:

```bash
docker compose restart plane-mcp
```

Give the token to the client (Open WebUI: MCP server settings; OpenCode: the
`headers` of its remote MCP entry). Never put a Plane key in a client.

**Change what a token may do**

Edit its `grant`, or replace it with a `permissions` list, and restart. A token
cannot hold both. If you need a capability the grants do not describe, list the
exact permissions; the startup validator rejects any combination that would be
meaningless (such as `state:set-completed` alone).

**Revoke a token**

Delete its entry from `tokens` and restart. The next request with that bearer
value gets `401`, and any MCP session it opened stops working. If a token may
have leaked, revoke it *and* rotate the `plane_key` of its upstream, because the
token never held that key.

**Rotate an upstream key**

Replace `plane_key` for that upstream and restart. Every token using it keeps
working; no token changes.

**Audit who did what**

Tokens sharing an upstream appear as that upstream's Plane identity in Plane's
activity log. To attribute agents separately, give each agent its own upstream
(its own Plane user) rather than its own token only.

---

## Connecting Open WebUI

| Field | Value |
|---|---|
| Type | MCP (Streamable HTTP) |
| URL | `http://plane-mcp:8000/mcp` |
| Auth | Bearer — a token from `PLANE_TOKENS` |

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

The suite runs entirely offline against a mocked upstream. It covers the
pagination hazards (a `next_page_results` that never ends, grouped results,
ignored query parameters), every permission and refusal, the field gates, the
delete confirmation, and the packaging guarantees. `tests/test_packaging.py`
holds the destructive-surface allowlist: a new delete path fails the build until
it is reviewed and listed.

---

## Documentation

- `PLAN.md` — the original specification (historical).
- `NOTES.md` — findings from auditing the specification against Plane, and how
  the implementation has evolved away from it.
- `CHANGELOG.md` — dated record.

## Licence

MIT. See `LICENCE`.
