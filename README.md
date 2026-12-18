# Scoped MCP for Plane

An MCP server for **Plane Community Edition**. It gives LLM clients a scoped,
auditable path to read and work on work items and comments. Every client
presents its **own bearer token**, and that token decides exactly which tools
the client can see and call. v1 targets **Open WebUI** (Streamable HTTP +
bearer); agent clients can attach with their own token.

> **Independent project.** This is not affiliated with, endorsed by, or
> supported by Plane. "Plane" is used only to describe compatibility. This
> server talks to Plane over its documented REST API; it contains no Plane code.

---

## Quick start

From a fresh checkout with Docker Compose 2.24.4 or newer:

```sh
SOURCE_REVISION="$(git rev-parse HEAD)" docker compose build scoped-mcp-for-plane
docker compose run --rm setup
docker compose up -d --wait scoped-mcp-for-plane
```

Enter your Plane API origin, workspace slug, project UUID and API key.
Accept `observer` for read-only access. Connect to `http://127.0.0.1:8000/mcp`
with the bearer value after `client=` in `.secrets/tokens`.
See [setup](docs/setup.md) for other grants, scripted setup and the three-role preset.
Upgrading? See [migration and rollback](docs/deployment.md#migrating-a-pinned-deployment).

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

Field permissions require `work_item:create` or `work_item:update` and apply
only to operations the token holds. For example, `["work_item:create",
"work_item:update:labels"]` can file a labelled item without editing existing ones.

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
| `work_item:archive`, `work_item:restore` | Archive and restore |
| `work_item:delete` | Delete a work item |

A tool a token lacks is **not listed** and is **refused by name** if a client
calls it anyway. A field a token lacks (such as `state_id`) is refused with a
message naming the permission, before Plane is asked.

### Completion is a decision, not a default

Moving a work item into a `completed` state needs **two** independent things:

1. the token holds `state:set-completed`, and
2. the target state's **name** is in the token's upstream `states` allowlist.

The same checks apply at creation. Even with `["*"]`, the server must verify
the state name and group from Plane. The default setup lists `Backlog`, `Todo`
and `In Progress`. Use the exact workflow names for your projects.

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
| `list_archived_work_items` | `archived:list` | Work items in the archive where supported |
| `get_work_item` | `work_item:get` | One work item, including its description |
| `list_comments` | `comment:list` | A work item's comments |
| `create_work_item` | `work_item:create` | Create a work item |
| `update_work_item` | `work_item:update` | Change name/description (+ each field grant) |
| `create_comment` | `comment:create` | Post a new comment |
| `archive_work_item` | `work_item:archive` | Archive an item where supported |
| `restore_archived_work_item` | `work_item:restore` | Return an archived item where supported |
| `delete_work_item` | `work_item:delete` | Delete a work item (irreversible through the API) |

Archive operations require corresponding upstream routes. Plane CE v1.5.1
does not expose these through its public REST v1 API. See the
[compatibility matrix and smoke checks](docs/plane-rest-v1.md).

Use UUIDs for resource arguments. On updates, omitted or `null` fields stay
unchanged; `[]` clears labels or assignees. Setting `module_id` replaces existing
module memberships. A move can partially succeed, so check the item before
retrying a failed write.

### What Plane cannot do, and this server does not fake

Plane CE's `DELETE` retains the row and hides it from every API read. There is
**no purge endpoint and no un-delete endpoint**, not even for an admin; the
web UI's 60-day Trash is not exposed over the API. So there is a single `delete`
permission, and delete is permanent as far as the API is concerned. Archiving
is reversible where the upstream exposes it.

---

## Security model

| Layer | Control |
|---|---|
| Tool surface | `TOOL_PERMISSIONS` maps every tool to one permission; anything unlisted is neither shown nor callable |
| Arguments | Field-level permissions; a refused field stops the request before Plane is called |
| Project allowlist | Each token lists its projects; `["*"]` defers to the upstream Plane key, whose own access is the boundary |
| State allowlist | A work item may only be moved into a state whose name is in the upstream's `states` (`["*"]` allows any); the name is read from Plane, never trusted from the caller |
| Completion gate | A `completed`-group state additionally needs `state:set-completed` on the token |
| Upstream | The Plane key never leaves the server; one Plane identity per upstream gives real attribution |
| Plane role | Give a dedicated user the minimum project access needed |
| Network | Loopback by default; [private override](docs/deployment.md) for container clients |

Tool, project and field denials make no requests. State checks read Plane's
workflow metadata before allowing a write.

---

## Configuration

Config is **data, secrets are references**. Policy lives in `config.json`;
every secret in it is a *name*, resolved at startup from the environment, a
`*_FILE` path, `/run/secrets`, or `./.secrets`. The config file can therefore
be reviewed and versioned without leaking a Plane key or a bearer token, and
`docker compose up -d --force-recreate` reloads it even after file replacement.

### `config.json`

```json
{
  "plane": { "url": "https://plane.example.com", "workspace_slug": "example" },
  "mcp_allowed_hosts": ["scoped-mcp-for-plane:8000", "127.0.0.1:8000", "localhost:8000"],
  "log_level": "INFO",
  "upstreams": {
    "default": { "plane_key_ref": "default", "states": ["Backlog", "Todo", "In Progress"] }
  },
  "tokens": {
    "client": { "token_ref": "client", "name": "client", "grant": "observer", "upstream": "default", "projects": ["<project uuid>"] }
  }
}
```

| Field | Required | Meaning |
|---|---|---|
| `plane.url`, `plane.workspace_slug` | yes | [Plane API origin and workspace](docs/deployment.md#plane-connection) |
| `plane.host_header` | no | Override the outbound Host only for a virtual host proxy |
| `mcp_allowed_hosts` | no | Accepted `Host` values (421 otherwise) |
| `log_level` | no | `INFO` |
| `upstreams.<name>.plane_key_ref` | yes | The secret name holding this upstream's Plane key |
| `upstreams.<name>.states` | yes | State names this upstream may move work into, or `["*"]` |
| `tokens.<ref>.token_ref` | yes | The secret name holding this bearer token |
| `tokens.<ref>.name` | yes | Short non-secret label, used in logs and errors |
| `tokens.<ref>.grant` | one of | A named grant |
| `tokens.<ref>.permissions` | one of | An explicit permission list |
| `tokens.<ref>.upstream` | no | Which upstream to act as; omit only if an upstream is named `default` |
| `tokens.<ref>.projects` | yes | Project UUIDs, or `["*"]` to defer to the Plane key |

`["*"]` must be the only element when used. A missing `config.json` stops startup.

### Secrets

Compose mounts `.secrets/` at `/run/secrets` read-only. Each Plane key has
its own file named by `plane_key_ref`. Client credentials are `ref=value`
lines in `tokens`. See [`.env.example`](.env.example) for alternative sources.

State names are per project in Plane, and startup cannot know them, so keep
workflow state names consistent across the projects a token covers. If a state
exists under a different name on one project, that move is refused and the error
names the allowlist.

Startup is **fail-closed**: no upstreams, no tokens, a missing or blank secret,
an empty project or state list, a token shorter than 32 characters, an unknown
grant or permission, a dependent permission without its base, `grant` and
`permissions` together, a wildcard mixed with explicit entries, or an undefined
upstream all abort the process.
---

## Running

### Docker Compose

`config.json` and `.secrets/` are bind-mounted read-only (`/app/config.json`
and `/run/secrets`). Because the directory is mounted whole, compose declares no
per-secret list and cannot drift from `config.json`: add an upstream and its file
is found without editing compose. Changing a grant or a state list is an edit to
`config.json`; rotating a key or a token is a change under `.secrets/`. Either
way, `docker compose up -d --force-recreate` applies it.

The container runs as uid 10001 with a **read-only root filesystem**,
`cap_drop: ALL`, `no-new-privileges` and a `/tmp` tmpfs. Connect to
`http://127.0.0.1:8000/mcp` locally. For container clients, follow the
[private deployment guide](docs/deployment.md) to remove the host port.

### Locally (development)

```bash
uv sync --extra dev
uv run uvicorn app.entrypoint:factory --factory --port 8000
```

Point `PLANE_CONFIG_FILE` at your `config.json` (default: `./config.json`) and
let the resolver find `.secrets/` in the working directory.

---

## Tokens: create, change, revoke

Tokens live in `config.json` as *references*; the values live in the secrets
store. Apply changes with `docker compose up -d --force-recreate --wait scoped-mcp-for-plane`.

**Create a token**

```bash
docker compose exec scoped-mcp-for-plane python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Add `token_ref: "<ref>"` under `tokens` with a `name`, one of
`grant`/`permissions`, and `projects`, and put `<ref>=<value>` in `.secrets/tokens`
(or set `MCP_TOKEN__<ref>`). Then:

```bash
docker compose up -d --force-recreate scoped-mcp-for-plane
```

Give the value to the client (Open WebUI: MCP server settings; OpenCode: the
`headers` of its remote MCP entry). Never put a Plane key in a client.

**Change what a token may do**

Edit its `grant`, or replace it with a `permissions` list, in `config.json` and
recreate the service. A token cannot hold both. If you need a capability the grants do not
describe, list the exact permissions; the startup validator rejects any
combination that would be meaningless (such as `state:set-completed` alone).

**Revoke a token**

Delete its entry from `tokens`, remove its line from `.secrets/tokens`, and
recreate the service. Verify the old bearer gets `401` and a retained token still works.

**Rotate an upstream key**

Replace `.secrets/<ref>` and recreate the service. Every token using it keeps working; no
token changes.

**Audit who did what**

Tokens sharing an upstream appear as that upstream's Plane identity in Plane's
activity log. To attribute agents separately, give each agent its own upstream
(its own Plane user) rather than its own token only.

---

## Connecting Open WebUI on a shared private network

| Field | Value |
|---|---|
| Type | MCP (Streamable HTTP) |
| URL | `http://scoped-mcp-for-plane:8000/mcp` |
| Auth | Bearer — an MCP token from your secrets store |

Open WebUI connects server-side, so it sends no `Origin` header and needs no CORS
configuration.

---

## Development

```bash
uv sync --locked --extra dev
uv run --locked --extra dev ruff format --check .
uv run --locked --extra dev ruff check .
uv run --locked --extra dev mypy app
uv run --locked --extra dev pytest          # offline; no network or credentials needed
```

The default suite runs offline against a mocked upstream. It covers the
pagination hazards (a `next_page_results` that never ends, grouped results,
ignored query parameters), every permission and refusal, the field gates, the
delete confirmation, and startup. Permission tests check the tool catalogue
and the exact upstream mutations allowed for each tool.

To run the working tree against real Plane CE, see the optional
[disposable Plane lab and OpenCode setup](plane-lab/README.md).
To check a committed revision on Docker, run the [isolated Compose smoke check](docs/deployment.md#host-verification).

---

## Documentation

- [Deployment and migration](docs/deployment.md)
- `NOTES.md` — findings from auditing the specification against Plane, and how
  the implementation has evolved away from it.
- `CHANGELOG.md` — dated record.

## Licence

MIT. See `LICENCE`.
