# First installation

Use Docker Compose 2.24.4+ in a fresh checkout. Run:

```sh
SOURCE_REVISION="$(git rev-parse HEAD)" docker compose build scoped-mcp-for-plane
docker compose run --rm setup
docker compose up -d --wait scoped-mcp-for-plane
docker compose exec scoped-mcp-for-plane python -m app.check
```

- **Origin:** `https://api.plane.so` or your [self-hosted origin](deployment.md#plane-connection).
- **Workspace and project:** in `/team-1/projects/<uuid>/…`, use `team-1` and the UUID.
- **Grant:** `observer` reads only. Choose `developer` for scoped writes without completion or deletion.
- **States:** enter the exact names from Plane, separated by commas. The default is `Backlog, Todo, In Progress`.
- **API key:** create a personal access token in Plane → Profile Settings. Input is masked.

Open `.secrets/tokens` privately. Give your MCP client only the value after
`client=` as its bearer token. Use Streamable HTTP at `http://127.0.0.1:8000/mcp`.
The setup container works offline after the build; `app.check` tests Plane access separately.
See [runtime permissions](deployment.md#runtime-permissions) for existing
installs, POSIX file modes and Docker user mapping.

## Optional presets

For three Plane identities, append `--roles` to the setup command. All clients
start on the selected project. You can edit each token's scope in `config.json`.

| Upstream | Token references | Access |
|---|---|---|
| coder | `coder-agent-a`, `coder-agent-b` | developer |
| reviewer | `reviewer-agent-a` | reviewer |
| pm | `open-webui-pm` | maintainer minus delete |

For unrestricted project scope, pass `--all-projects` and confirm. This exposes
every project each Plane key can access. State permissions are independent.

## Scripted installation

Feed JSON on stdin from a protected file outside the checkout or a secret manager:

```sh
SOURCE_REVISION="$(git rev-parse HEAD)" docker compose build scoped-mcp-for-plane
docker compose run --rm -T setup --json < /private/setup.json
```

```json
{
  "plane": {"url": "https://api.plane.so", "workspace_slug": "team-1"},
  "project": "11111111-1111-4111-8111-111111111111",
  "keys": {"default": "<Plane key>"},
  "grant": "observer",
  "states": {"default": ["Todo", "In Progress", "Testing"]}
}
```

With `--roles`, omit `grant` and use `coder`, `reviewer` and `pm` as the names
in `keys` and optional `states`. A project of `"*"` also requires `--all-projects`.

## Changes and recovery

Running setup again refuses to replace an existing or partial installation.
Back up `config.json` and `.secrets/` together privately. For a file-backed
installation, choose **one** operation, then recreate the service:

```sh
docker compose run --rm setup --rotate-token client
docker compose run --rm setup --rotate-key default
docker compose run --rm -T setup --apply-policy < /private/revised-config.json
```

Use the exact `token_ref` or `plane_key_ref` in your policy. Token rotation
updates just that line in `.secrets/tokens`; key rotation prompts for the new
Plane key and affects everyone sharing it. `--apply-policy` takes a **complete**
replacement policy, validates it against existing secrets and keeps those files.

```sh
docker compose up -d --force-recreate --wait scoped-mcp-for-plane
```

Check a retained client and confirm a replaced bearer gets HTTP 401.
After an interruption, if `.secrets/.pending-policy` exists and `config.json`
is absent, `docker compose run --rm setup --recover` validates and finishes
the first install. If neither output exists, retry setup. Otherwise check the
current files before retrying a rotation; restore the matching backup pair if
incomplete. Once no setup is running, remove any abandoned `.plane-setup-*`
staging directories privately; they may contain secrets.
