# Scoped MCP for Plane

[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENCE)

Add MCP to any compatible **Plane Cloud or self-hosted** instance with granular,
per-client controls. Each client gets its own bearer token and sees only the
tools, fields and projects that token allows; any Plane API keys stay on the
mcp server.

## Quick start

You need Docker Compose 2.24.4+ and a Plane personal API key. From a fresh
checkout:

```sh
SOURCE_REVISION="$(git rev-parse HEAD)" docker compose build scoped-mcp-for-plane
docker compose run --rm setup
docker compose up -d --wait scoped-mcp-for-plane
docker compose exec scoped-mcp-for-plane python -m app.check
```

`setup` prompts for:

- **Plane API origin** — `https://api.plane.so` for Plane Cloud, or your
  self-hosted origin.
- **Workspace slug and project UUID** — from the project URL, e.g.
  `/team-1/projects/<uuid>/`.
- **Plane API key** — input is masked.
- **Grant** — defaults to `observer` (read-only). Accept it for a first run;
  choose another grant later in `config.json`.

The service listens on loopback at `http://127.0.0.1:8000/mcp` (Streamable HTTP).
Setup writes client bearers to `.secrets/tokens`; give a client the value after
`client=`. `app.check` performs the first verified read and fails on a bad key.

See [setup](docs/setup.md) for scripted installs, presets, rotation and recovery,
and [deployment](docs/deployment.md) for container clients and upgrades.

## Why I built this

I wanted chat to a **Planner AI agent** and ask it to create/assign tasks, but 
without full access to also be able to close or delete tasks. I also wanted a 
**Reviewer AI Agent** to only be able to read tasks but not move their status 
into `In Progress`, from `Backlog`, etc. Plane's personal access tokens belong 
to an account and its project roles are coarse, so that distinction is hard to 
express upstream. This server adds per-token permissionsin front of Plane: one
client can plan and comment, another can move work to completion, and only a 
maintainer candelete.

Client tokens keep the Plane key server-side. A token is an MCP credential
only; it never carries the Plane key. Each upstream is a Plane key held by the
server, and several client tokens can share one upstream so they appear under
one Plane identity in the activity log.

## Grants

A token's permissions come from exactly one of `grant` (a named set) or
`permissions` (an explicit list). They are never combined.

| Grant | Can |
|---|---|
| `observer` | Read projects, modules, states, labels, members, work items, comments and the archive |
| `commenter` | `observer` + post comments |
| `planner` | `commenter` + create work items + assign them (no state changes) |
| `developer` | `planner` + update state (not completed), priority, labels and module |
| `reviewer` | `commenter` + update work items + set completed states + archive |
| `maintainer` | Everything, including delete |

A tool a token lacks is not listed and is refused by name if called anyway.
Field arguments are gated too: a token without `work_item:update:state` cannot
set `state_id`. Completion needs both `state:set-completed` on the token and
the target state's name in the upstream `states` allowlist.

Among the grants, only `maintainer` includes delete; an explicit `permissions`
list can grant `work_item:delete` on its own. Plane CE's `DELETE` hides the row
from every API read; there is no purge or un-delete endpoint. Archive and
restore are conditional on the upstream exposing those routes. See the
[compatibility matrix and smoke checks](docs/plane-rest-v1.md).

## Architecture

```mermaid
flowchart LR
  C["MCP client<br/>Open WebUI, OpenCode, ..."] -->|"Bearer token per client"| M["Scoped MCP for Plane"]
  M -->|"tool, field, project and state checks"| P["config.json + .secrets"]
  M -->|"Plane API key per upstream"| A["Plane REST v1<br/>Cloud or self-hosted"]
```

Clients authenticate to the server with a bearer token. The server applies the
token's grant, field permissions, project allowlist and the upstream state
allowlist before calling Plane. Denials make no upstream request.

## Policy example

Policy is data in `config.json`; secrets are references resolved from the
environment, a `*_FILE` path, `/run/secrets` or `./.secrets`. A two-client
policy might look like this:

```json
{
  "plane": { "url": "https://api.plane.so", "workspace_slug": "team-1" },
  "upstreams": {
    "default": {
      "plane_key_ref": "default",
      "states": ["Backlog", "Todo", "In Progress", "Done"]
    }
  },
  "tokens": {
    "planner": {
      "token_ref": "planner", "name": "planner", "grant": "planner",
      "upstream": "default", "projects": ["<project-uuid>"]
    },
    "reviewer": {
      "token_ref": "reviewer", "name": "reviewer", "grant": "reviewer",
      "upstream": "default", "projects": ["<project-uuid>"]
    }
  }
}
```

`states` lists the exact workflow state names the upstream may move work into;
`Done` is included here so the reviewer token can complete work, while the
planner token has no state permission. Startup is fail-closed and rejects a
missing or blank secret, an unknown grant or permission, a token shorter than
32 characters, an empty allowlist and other invalid combinations. See
[deployment](docs/deployment.md) for origin rules and
[`.env.example`](.env.example) for secret sources.

## Compatibility

- **Self-hosted Plane CE v1.5.1** — live-tested, including pagination, writes,
  module membership and the smoke checks in
  [docs/plane-rest-v1.md](docs/plane-rest-v1.md).
- **Plane Cloud** — uses the public REST v1 contract (`https://api.plane.so`);
  not live-tested here. Run the smoke checks against a disposable project.
- **Other self-hosted CE or Commercial versions** — not live-tested; check the
  deployed edition and version with the same smoke procedure.
- **Archive routes** — CE v1.5.1 returns 404 for the public archive endpoints;
  archive and restore report an operation-specific error rather than faking it.

## Development

The default test suite runs offline against a mocked Plane upstream:

```sh
uv sync --extra dev
uv run uvicorn app.entrypoint:factory --factory --port 8000
sh scripts/check-local.sh test   # also: lock, format, lint, types, shellcheck, wheel
```

Point `PLANE_CONFIG_FILE` at your `config.json` for local runs. See
[development checks](docs/checks.md) for every stage, Compose rendering and
Docker verification, and the optional [disposable Plane lab](plane-lab/README.md)
for live CE testing.

## Documentation

- [First installation and recovery](docs/setup.md)
- [Deployment, permissions and migration](docs/deployment.md)
- [Plane REST v1 compatibility and smoke checks](docs/plane-rest-v1.md)
- [Development checks](docs/checks.md)
- `NOTES.md` — findings from auditing the spec against Plane.
- `CHANGELOG.md` — dated record.

> **Independent project.** Not affiliated with, endorsed by, or supported by
> Plane. "Plane" is used only to describe compatibility. The server talks to
> Plane's documented REST API and contains no Plane code.

## Licence

MIT. See [LICENCE](LICENCE).
