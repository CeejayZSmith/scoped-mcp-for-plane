# Changelog

Dated record of decisions and changes. Newest first.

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
