# Changelog

## 1.0.0 — 2026-12-18

First public release of **Scoped MCP for Plane**.

### Added

- An MCP server (Streamable HTTP) for Plane Cloud and self-hosted Plane, with a
  bearer token per client and Plane API keys kept server-side.
- Per-token access control: the `observer`, `commenter`, `planner`, `developer`,
  `reviewer` and `maintainer` grants or an explicit permission list, enforced at
  the tool and field level. Tokens also have a project allowlist, and each
  upstream has a state allowlist. Completion requires both `state:set-completed`
  and an allowed state; deletion requires `work_item:delete`.
- Tools for projects, modules, states, labels, members, work items, comments and
  the archive, plus create/update/assign, comment, archive, restore and delete.
  Reads and write responses expose module membership and assignees, and writes
  are verified against Plane's response.
- File-based policy in `config.json` with secret references resolved from the
  environment, a `*_FILE` path, `/run/secrets` or `./.secrets`, with fail-closed
  startup validation.
- Docker Compose deployment and setup workflow: first install, `--roles`
  presets for `coder`, `reviewer` and `projectmanager`, scripted `--json`
  installs, and token/key rotation, policy replacement and recovery.
- 1.0.0 wheel and container image built with locked dependencies, and an offline
  test suite.

See the [README](README.md) for an overview and [setup](docs/setup.md) for
installation and recovery.
