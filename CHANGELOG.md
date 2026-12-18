# Changelog

Dated record of decisions and changes. Newest first.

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
