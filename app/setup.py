"""One-shot Compose setup. Secrets are supplied by prompt or stdin, never argv."""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import sys
import tempfile
import warnings
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from app.config import GRANTS, ConfigError, ConfigFile, GrantName, PlaneConfig, load_settings
from app.secrets import SecretResolver

DEFAULT_STATES = ["Backlog", "Todo", "In Progress"]
ROLES = ("coder", "reviewer", "pm")


class SetupError(Exception):
    """An operator-correctable input or installation error."""


class SetupInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    plane: PlaneConfig
    project: str
    grant: GrantName = "observer"
    keys: dict[str, SecretStr] = Field(repr=False, exclude=True)
    states: dict[str, list[str]] = Field(default_factory=dict)


def _secret(prompt: str) -> str:
    # getpass otherwise falls back to an echoed read on an unsuitable terminal.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


def wizard(roles: bool, all_projects: bool) -> SetupInput:
    print("Plane Cloud: https://api.plane.so. For self-hosting use the API origin, without /api/v1.")
    url = input("Plane API origin: ").strip()
    slug = input("Workspace slug (first segment of your workspace URL): ").strip()
    host = input("Reverse proxy Host override [use URL]: ").strip() or None
    if all_projects:
        if input("Allow every project visible to each key? Type yes: ") != "yes":
            raise SetupError("all-project access was not confirmed")
        project = "*"
    else:
        project = input("Project UUID (after /projects/ in the project URL): ").strip()
    grant = "observer"
    if roles:
        print("Creates two developer tokens, a reviewer and a project manager (maintainer minus delete).")
    else:
        print("Grants:", ", ".join(GRANTS))
        grant = input("Grant [observer]: ").strip() or "observer"
    print("Create keys in Plane → Profile Settings → Personal Access Tokens.")
    states = {}
    keys = {}
    for name in ROLES if roles else ("default",):
        raw = input(f"{name} states, comma-separated [{', '.join(DEFAULT_STATES)}]: ").strip()
        states[name] = [state.strip() for state in raw.split(",")] if raw else DEFAULT_STATES
        keys[name] = _secret(f"{name} Plane API key: ")
    return SetupInput.model_validate(
        {
            "plane": {"url": url, "workspace_slug": slug, "host_header": host},
            "project": project,
            **({} if roles else {"grant": grant}),
            "keys": keys,
            "states": states,
        }
    )


def policy(data: SetupInput, *, roles: bool, all_projects: bool) -> ConfigFile:
    names = ROLES if roles else ("default",)
    if set(data.keys) != set(names) or set(data.states).difference(names):
        raise SetupError(f"expected keys and optional state lists for: {', '.join(names)}")
    if roles and "grant" in data.model_fields_set:
        raise SetupError("the roles preset defines its own grants")
    if all_projects != (data.project == "*"):
        raise SetupError("wildcard access requires both --all-projects and project '*'")
    if not all_projects:
        try:
            project = str(UUID(data.project))
        except ValueError:
            raise SetupError("project must be a UUID") from None
    else:
        project = "*"

    upstreams = {name: {"plane_key_ref": name, "states": data.states.get(name, DEFAULT_STATES)} for name in names}
    tokens: dict[str, dict[str, Any]] = {}

    def add(ref: str, upstream: str, **access: Any) -> None:
        tokens[ref] = {"name": ref, "token_ref": ref, "upstream": upstream, "projects": [project], **access}

    if roles:
        add("coder-agent-a", "coder", grant="developer")
        add("coder-agent-b", "coder", grant="developer")
        add("reviewer-agent-a", "reviewer", grant="reviewer")
        add("open-webui-pm", "pm", permissions=sorted(GRANTS["maintainer"] - {"work_item:delete"}))
    else:
        add("client", "default", grant=data.grant)
    return ConfigFile.model_validate({"plane": data.plane, "upstreams": upstreams, "tokens": tokens})


def _write(path: Path, text: str) -> None:
    with path.open("x", encoding="utf-8") as file:
        file.write(text)
        os.fchmod(file.fileno(), 0o640)


def validate(directory: Path) -> None:
    # Match startup, without accidentally satisfying missing inputs from the host.
    resolver = SecretResolver({}, secret_dirs=(directory / ".secrets",))
    load_settings(directory / "config.json", environ={}, resolver=resolver)


def install(root: Path, data: SetupInput, *, roles: bool = False, all_projects: bool = False) -> None:
    config = policy(data, roles=roles, all_projects=all_projects)
    if any(os.path.lexists(root / name) for name in ("config.json", ".secrets")):
        raise SetupError("existing or partial installation; keep both files and review the setup guide")
    with tempfile.TemporaryDirectory(dir=root, prefix=".plane-setup-") as tmp:
        stage = Path(tmp)
        store = stage / ".secrets"
        store.mkdir(mode=0o700)
        for name, key in data.keys.items():
            value = key.get_secret_value().strip()
            if not value or not value.isascii() or not value.isprintable():
                raise SetupError("expected a non-empty, single-line Plane key")
            _write(store / name, value + "\n")
        _write(
            store / "tokens",
            "".join(f"{entry.token_ref}={secrets.token_urlsafe(32)}\n" for entry in config.tokens.values()),
        )
        _write(stage / "config.json", config.model_dump_json(indent=2, exclude_none=True) + "\n")
        validate(stage)
        store.chmod(0o750)
        store.rename(root / ".secrets")
        (stage / "config.json").rename(root / "config.json")


def main(root: Path, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roles", action="store_true", help="create the coder, reviewer and PM preset")
    parser.add_argument("--all-projects", action="store_true", help="explicitly opt in to every visible project")
    parser.add_argument("--json", action="store_true", help="read setup JSON from standard input")
    args = parser.parse_args(argv)
    try:
        if args.json:
            data = SetupInput.model_validate_json(sys.stdin.buffer.read())
        else:
            data = wizard(args.roles, args.all_projects)
        install(root, data, roles=args.roles, all_projects=args.all_projects)
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        print("Setup cancelled. Use an interactive terminal or --json with redirected input.", file=sys.stderr)
        return 1
    except ValidationError as exc:
        fields = ", ".join(
            str(error["loc"][0]) if error["loc"] and error["type"] != "extra_forbidden" else "input"
            for error in exc.errors()
        )
        print(f"Invalid setup fields: {fields}. Check the setup guide.", file=sys.stderr)
        return 1
    except (SetupError, ConfigError) as exc:
        print(f"Setup failed: {exc}", file=sys.stderr)
        return 1
    except OSError:
        print("Cannot write setup files. Check checkout ownership and permissions.", file=sys.stderr)
        return 1
    print("Validated config.json. Copy only your client's value from .secrets/tokens into its Bearer field.")
    print("Run docker compose up -d --wait plane-mcp, then connect at http://127.0.0.1:8000/mcp")
    return 0


if __name__ == "__main__":
    checkout = Path("/install")
    os.umask(0o077)
    # The one-shot service starts with SETUID only, and the runtime's group.
    os.setuid(checkout.stat().st_uid)
    raise SystemExit(main(checkout))
