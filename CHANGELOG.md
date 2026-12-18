# Changelog

Dated record of decisions and changes. Newest first.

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
