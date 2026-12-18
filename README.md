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
2. the target state's **name** is in the token's upstream `states` allowlist.

States are allowlisted by name, not by group: an upstream lists the states it
may move work into (`["*"]` allows any). The default `agent` upstream lists the
stock Plane states except completion, so agents cannot close work; a `reviewer`
or `pm` upstream with `"*"` can. An agent that finishes should post a comment
with evidence and leave the state alone.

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
| Project allowlist | Each token lists its projects; `["*"]` defers to the upstream Plane key, whose own access is the boundary |
| State allowlist | A work item may only be moved into a state whose name is in the upstream's `states` (`["*"]` allows any); the name is read from Plane, never trusted from the caller |
| Completion gate | A `completed`-group state additionally needs `state:set-completed` on the token |
| Upstream | The Plane key never leaves the server; one Plane identity per upstream gives real attribution |
| Plane role | Give a dedicated user the minimum project access needed |
| Network | Loopback by default; [private override](docs/deployment.md) for container clients |

Refusals happen **before** Plane is called: a blocked call leaves no request
behind, which the tests assert.

---

## Configuration

Config is **data, secrets are references**. Policy lives in `config.json`;
every secret in it is a *name*, resolved at startup from the environment, a
`*_FILE` path, `/run/secrets`, or `./.secrets`. The config file can therefore
be reviewed and versioned without leaking a Plane key or a bearer token, and
`docker compose up -d --force-recreate` reloads it even after file replacement.

### Quick start

```bash
PLANE_URL=https://plane.example.com PLANE_WORKSPACE_SLUG=example ./setup.sh
docker compose up -d
```

The script prompts for anything not given, writes `.secrets/agent` and
`.secrets/tokens` (mode 600), writes a `config.json` that refers to them, and
prints the one generated MCP token to your terminal. That is the only place it
is ever shown: nothing is logged and the server never writes it. Give it to your
client and use it. Lose it, and rerun `./setup.sh`.

### `config.json`

```json
{
  "plane": { "url": "https://plane.example.com", "host_header": "plane.example.com", "workspace_slug": "example" },
  "mcp_allowed_hosts": ["plane-mcp", "plane-mcp:*", "127.0.0.1:8000", "localhost:8000"],
  "log_level": "INFO",
  "upstreams": {
    "default": { "plane_key_ref": "agent", "states": ["Backlog", "Todo", "In Progress"] },
    "pm":      { "plane_key_ref": "pm",    "states": ["*"] }
  },
  "tokens": {
    "open-webui": { "token_ref": "open-webui", "name": "open-webui", "grant": "developer", "upstream": "default", "projects": ["<project uuid>"] }
  }
}
```

| Field | Required | Meaning |
|---|---|---|
| `plane.url`, `plane.host_header`, `plane.workspace_slug` | set these | Plane origin, proxy host and workspace. Set `PLANE_HOST_HEADER` during setup for a host override. |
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

`["*"]` must be the only element when used. A missing `config.json` falls back
to the built-in default (one `default` upstream, stock states except completion,
one `open-webui` token); startup then still fails closed until that token has a
secret.

### Secrets

Resolution order for each secret, first that exists wins:

1. the environment variable (`PLANE_KEY__<REF>`, `MCP_TOKEN__<ref>`);
2. `<VAR>_FILE`, a path to a file holding it;
3. `/run/secrets/<name>` (compose mounts `.secrets/` there);
4. `./.secrets/<name>`.

The upstream named `default` also accepts `PLANE_API_KEY`, which is what the
quick-start script relies on. Setting both a variable and its `_FILE`, or a
variable to a blank value, is an error, not a fall-through. Under compose the
secrets arrive because compose bind-mounts `.secrets/` at `/run/secrets`. The
setup scripts set the directory `711` (searchable, not listable) and the files
`640` with group `0`, matching the container's gid, so no manual chmod is ever
needed and no secret is world-readable. If the host user cannot `chgrp 0`, the
scripts fall back to `644` files so first-run deploy still works.

### Three roles

For a coder/reviewer/project-manager split, run `./setup-roles.sh`. It writes
one Plane key per identity and one token per agent, and a `config.json` like:

| Upstream | States | Token | Grant |
|---|---|---|---|
| `coder` | Backlog, Todo, In Progress, Ready for Review, In Test | `coder-agent-a`, `coder-agent-b` | `developer` |
| `reviewer` | the coder states + Agent Verified | `reviewer-agent-a` | `reviewer` |
| `pm` | `*` | `open-webui-pm` | `maintainer` minus delete |

The role script **assumes a custom workflow**: stock Plane has no *Ready for
Review*, *In Test* or *Agent Verified*. Create those states in Plane, or edit
the `states` lists to your own. A state not in a list is refused at request
time, naming the list.

The PM token uses an explicit permission list rather than `maintainer` so a chat
client cannot permanently delete a work item; add `work_item:delete` to the list
if you want that.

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

### Docker (production shape)

```bash
./setup.sh                        # writes config.json and .secrets/
docker compose build
docker compose up -d
docker compose logs -f
```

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
store. There is no database and no API to manage them: a edit plus a restart is
the whole lifecycle.

**Create a token**

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Add `token_ref: "<ref>"` under `tokens` with a `name`, one of
`grant`/`permissions`, and `projects`, and put `<ref>=<value>` in `.secrets/tokens`
(or set `MCP_TOKEN__<ref>`). Then:

```bash
docker compose up -d --force-recreate plane-mcp
```

Give the value to the client (Open WebUI: MCP server settings; OpenCode: the
`headers` of its remote MCP entry). Never put a Plane key in a client.

**Change what a token may do**

Edit its `grant`, or replace it with a `permissions` list, in `config.json` and
restart. A token cannot hold both. If you need a capability the grants do not
describe, list the exact permissions; the startup validator rejects any
combination that would be meaningless (such as `state:set-completed` alone).

**Revoke a token**

Delete its entry from `tokens`, remove its line from `.secrets/tokens`, and
restart. The next request with that bearer value gets `401`, and any MCP session
it opened stops working. If a token may have leaked, revoke it *and* rotate the
Plane key of its upstream, because the token never held that key.

**Rotate an upstream key**

Replace `.secrets/<ref>` and restart. Every token using it keeps working; no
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
| URL | `http://plane-mcp:8000/mcp` |
| Auth | Bearer — an MCP token from your secrets store |

Open WebUI connects server-side, so it sends no `Origin` header and needs no CORS
configuration.

---

## Development

```bash
uv sync --locked --extra dev
uv run --extra dev ruff format --check .
uv run --extra dev ruff check .
uv run --extra dev mypy app
uv run --extra dev pytest          # offline; no network or credentials needed
```

The default suite runs offline against a mocked upstream. It covers the
pagination hazards (a `next_page_results` that never ends, grouped results,
ignored query parameters), every permission and refusal, the field gates, the
delete confirmation, and the packaging guarantees. `tests/test_packaging.py`
holds the destructive-surface allowlist: a new delete path fails the build until
it is reviewed and listed.

To run the working tree against real Plane CE, see the optional
[disposable Plane lab and OpenCode setup](plane-lab/README.md).

---

## Documentation

- [Deployment and migration](docs/deployment.md)
- `NOTES.md` — findings from auditing the specification against Plane, and how
  the implementation has evolved away from it.
- `CHANGELOG.md` — dated record.

## Licence

MIT. See `LICENCE`.
