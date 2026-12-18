# First installation

Use Docker Compose 2.24.4+ in a fresh checkout. Run:

```sh
docker compose run --rm --build setup
docker compose up -d --wait plane-mcp
docker compose exec plane-mcp python -m app.check
```

- **Origin:** `https://api.plane.so` or your [self-hosted origin](deployment.md#plane-connection).
- **Workspace and project:** in `/team-1/projects/<uuid>/…`, use `team-1` and the UUID.
- **Grant:** `observer` reads only. Choose `developer` for scoped writes without completion or deletion.
- **States:** enter the exact names from Plane, separated by commas. The default is `Backlog, Todo, In Progress`.
- **API key:** create a personal access token in Plane → Profile Settings. Input is masked.

Open `.secrets/tokens` privately. Give your MCP client only the value after
`client=` as its bearer token. Use Streamable HTTP at `http://127.0.0.1:8000/mcp`.
The setup container works offline after the build; `app.check` tests Plane access separately.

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
docker compose run --rm --build -T setup --json < /private/setup.json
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
