# Changelog

Dated record of decisions and changes. Newest first.

## Unreleased

### Changed

- Use Scoped MCP for Plane, with `scoped-mcp-for-plane` as the distribution,
  image, Compose project and service, and MCP server name. See the
  [migration and rollback guide](docs/deployment.md#migrating-a-pinned-deployment).
- Build the 1.0.0 wheel and image with locked dependencies.
- The `--roles` preset creates one token per role: `coder` (developer),
  `reviewer` (reviewer) and `projectmanager` (maintainer minus delete).

### Removed

- The one-off legacy module backfill helper is retired for 1.0. See
  [Repair missing legacy module assignments](docs/deployment.md#repair-missing-legacy-module-assignments)
  for the supported in-place migration.

## 2026-12-11 — config file, referenced secrets, state allowlists  (0.3.0)

Internal, pre-release change; no backward-compatibility shims are provided for
the withdrawn environment variables.

### Changed

- **Config is a file, secrets are references.** `config.json` holds policy only;
  every secret in it is a name (`plane_key_ref`, `token_ref`) resolved at
  startup by `app/secrets.py`. The config can be versioned without leaking a
  Plane key or a bearer token. Seen from `docker compose restart`.
  `PLANE_BASE_URL`, `PLANE_HOST_HEADER`, `PLANE_WORKSPACE_SLUG`,
  `PLANE_MCP_ALLOWED_HOSTS`, `LOG_LEVEL` and `PLANE_TOKENS` are no longer read.
- **Secret resolution order** (`app/secrets.py`): environment → `<VAR>_FILE` →
  `/run/secrets/<name>` → `./.secrets/<name>`. The `default` upstream also
  accepts `PLANE_API_KEY` as a one-key shorthand. Setting both a variable and
  its `_FILE`, or a blank value, is an error rather than a fall-through.
- **State gate is an allowlist of names.** `forbidden_state_groups` is gone;
  each upstream lists the state names it may move work into, or `["*"]`. A
  `completed`-group state still also needs `state:set-completed` on the token
  (the two-gate rule is unchanged). A state outside the list raises
  `StateNotInAllowlist`, naming the list, distinct from `StateNotFound`.
- **Project allowlist is per token.** The global `PLANE_ALLOWED_PROJECTS` is
  gone; a token lists its projects, or `["*"]` to defer to the Plane key's own
  access. `["*"]` must be the only element.
- **Quick start and roles.** `setup.sh` takes a Plane key and URL and writes a
  working `config.json` plus `.secrets/`, and prints the one generated token
  once. `setup-roles.sh` builds the coder/reviewer/project-manager shape. The
  PM token is `maintainer` minus `work_item:delete`.

### Notes

- The setup scripts prove the generated `config.json` validates before printing
  tokens, using the same `ConfigFile` model the server loads.
- The role script assumes a custom workflow (Ready for Review, In Test, Agent
  Verified); stock states differ (NOTES.md F11).

### Fixed

- **First-run deploy needed a manual chmod.** Secrets were Docker `secrets:`,
  and compose had to list every upstream by hand: it drifted from `config.json`,
  and a missing name made Docker create an empty directory at `/run/secrets/<ref>`
  (`Permission denied`). The whole `.secrets/` directory is now bind-mounted at
  `/run/secrets`, so compose needs no secret list at all. The setup scripts set
  the directory `711` and the files `640` owned by group `0` (the container's
  gid), so uid 10001 can read them without any manual step and without making
  them world-readable; if `chgrp 0` is not permitted they fall back to `644`.
- **`setup.sh` / `setup-roles.sh` left `config.json` at mode 600**, inherited
  from the script's `umask 077`. The container bind-mounts that file, so startup
  failed with `PermissionError: /app/config.json`. Both now `chmod 644` it; it
  holds no secrets.

## 2026-12-10 — fix: `module_id` was silently ignored, and no read exposed modules

Reported against the deployed server: `create_work_item` / `update_work_item`
with a `module_id` reported success and filed nothing, and no read tool showed a
work item's module, so the failure was invisible from the client.

### Fixed

- **Module membership is written as a relation** (`app/services/writes.py`,
  `app/plane/client.py`): Plane has no `module_id` field on an issue — membership
  is created and deleted on the module's own `module-issues/` endpoint. A module
  assignment is now a second call after the create or update, and any other
  module membership is removed first, so `module_id` files an item in exactly
  one module (NOTES.md F10).
- **The write is verified**: membership is read back and a module that did not
  take raises `ModuleNotApplied` → a tool error, not a success.
- **Membership read-back accepts both row shapes** (`app/plane/client.py`): the
  relation list returns either relation rows (`issue` key) or work-item rows
  (own `id`); reading only `issue` made a working write look broken.
- **Create is atomic** (`app/services/writes.py`): the module id is checked
  before the issue is created (`ModuleNotFound`), and a relation write that fails
  afterwards rolls the new item back instead of leaving an orphan.
- **`module_id` is gone from the issue body** (`app/plane/schemas.py`): it is not
  a field there, so it can no longer be sent and silently dropped.
- **Modules are exposed on read** (`app/plane/schemas.py`,
  `app/services/reads.py`, `app/mcp/tools/reads.py`): `get_work_item`,
  `list_work_items`, `list_archived_work_items` and every write response now
  return `modules` as `{id, name}`, read from the relation rather than the issue.
- **`assignees` is exposed on read** for the same reason: it was writable but
  invisible, which is the class of bug this change is about.
- **`update_work_item` with only a `module_id`** is a valid update, not
  "nothing to update".
- **The write response reflects retained modules**: an update that does not
  mention the module (e.g. a state-only change) used to echo `modules: []`
  because the PATCH response carries no module data. Every update now reads
  membership back, so the response matches the stored state.

### Tests

- Module assignment writes the relation, moves between modules, is an error
  when Plane ignores it, needs `work_item:update:module` (all before Plane is
  called), refuses an unknown module before creating, and rolls back a create
  whose relation write fails. Membership ids are read from relation rows,
  work-item rows and expanded objects. Reads expose module id+name and
  assignees. 174 offline tests.

## 2026-12-10 — per-token permissions replace consumer profiles

The server is rebuilt around tokens and permissions. Nothing is public yet, so
this is a hard break rather than a migration.

### Changed

- **Configuration** (`app/config.py`): `PLANE_CONSUMERS` (`{token: {profile,
  plane_key, projects}}`) is replaced by `PLANE_TOKENS`
  (`{upstreams, tokens}`). A token names exactly one of a `grant` or a
  `permissions` list, never both. The old shape is refused with an explicit
  error.
- **Upstreams**: a Plane key lives on a named upstream; several tokens may share
  one. `forbidden_state_groups` moved from a global setting to each upstream.
- **Permissions**: flat and explicit. A tool a token lacks is not listed and is
  refused by name; a field it lacks (`state_id`, `priority`, `label_ids`,
  `module_id`, `assignee_ids`) is refused before Plane is called. The dispatcher
  refuses any tool missing from `TOOL_PERMISSIONS`.
- **Grants**: `observer`, `commenter`, `planner` (create + assign, cannot move to
  In Progress), `developer`, `reviewer` (may complete and archive), `maintainer`
  (may delete).

### Added

- `state:set-completed`, on top of the upstream's `forbidden_state_groups`, so a
  reviewer token can close work while the default keeps agents out of Done.
- Tools: `list_members`, `list_archived_work_items`, `archive_work_item`,
  `restore_archived_work_item`, and `delete_work_item` (`work_item:delete`).
- `assignee_ids` on `create_work_item` and `update_work_item` (`work_item:assign`).
- A delete confirms the item is gone by re-reading it; a delete Plane accepted
  but that did not take is an error (`DeleteNotConfirmed`).

### Removed

- The "nothing can be deleted" guarantee. Its replacement is the permission
  model plus the destructive-surface allowlist in `tests/test_packaging.py`,
  which fails the build for any new delete path.

### Verified

- Plane CE has no purge endpoint and no un-delete endpoint; `DELETE` is a soft
  delete that no API call reverses, and CE archives only completed or cancelled
  items (NOTES.md F8).

## 2026-12-10 — fix: `state_id` was silently ignored on create and update

Reported against the deployed server: every call moved the item to Backlog
regardless of the state asked for, returned success, and moved `updated_at`.

### Fixed

- **The state field's spelling** (`app/plane/schemas.py`): create and update now
  send both `state_id` and `state`. Plane editions disagree on which one they
  read and silently ignore the other (NOTES.md F7).
- **False success** (`app/services/writes.py`): a write that requested a state
  is now checked against the state Plane returned; a mismatch is a tool error.
  `create_work_item` re-reads the item first, since the create response does not
  always expand `state`.
- `create_work_item` now builds its body through `payload()`, like update, so
  the two write paths cannot diverge again.

### Tests

- Body shape pinned (`tests/test_write_payloads.py`).
- The ignored-state failure is reproduced and asserted to be an error
  (`tests/test_write_tools.py`). 104 offline tests.

## 2026-12-09 — initial implementation

Built from `PLAN.md` (status `proposed`). Ten tools, no deletion surface.

### Added

- **Configuration** (`app/config.py`): fail-closed settings; per-consumer bearer
  profiles; project allowlist as an intersection; configurable forbidden state
  groups (default `completed`).
- **Authentication** (`app/auth.py`): raw-ASGI bearer middleware with
  constant-time token lookup, plus a session→consumer table that refuses a
  second consumer reusing another's `Mcp-Session-Id`.
- **Plane client** (`app/plane/`): `httpx2` client, typed error mapping, retries
  with `Retry-After`, cursor pagination that survives Plane CE's
  never-terminating pagination, and request/response schemas.
- **Services** (`app/services/`): allowlist-enforcing reads and the three
  guarded writes.
- **MCP server** (`app/mcp/`): `GuardedServer` filtered by consumer profile,
  seven read tools and three write tools, all with tool annotations.
- **ASGI app** (`app/main.py`, `app/entrypoint.py`): `/health`, `/mcp`, Host
  allowlist, bearer auth, lifespan-managed MCP session manager.
- **Packaging**: two-stage Dockerfile, hardened `compose.yaml`, `.env.example`.
- **Tests**: 91 offline tests covering guards, pagination, the client, every
  tool, and the packaging guarantees.

### Deviations from the specification (see `NOTES.md`)

- MCP SDK 2.3.0 (`MCPServer`, not FastMCP 1.x); `httpx2`, not `httpx`.
- Python 3.14 image (spec named 3.12); code still targets `>=3.12`.
- Bearer-only auth implemented in our middleware because the SDK's
  `TokenVerifier` requires OAuth settings we do not have.
- Pagination defends against a `next_page_results` that never ends.
- Work-item filters are applied client-side because CE ignores unknown query
  parameters.

### Discovered while auditing

- A bearer middleware without session binding lets one token reuse another
  consumer's session (proved, then fixed).
- Vendor API behaviour differs from the specification in ways that would have
  caused either silent truncation or an infinite loop.
