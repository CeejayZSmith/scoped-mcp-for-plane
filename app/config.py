"""Configuration and the security rules derived from it.

This module owns every business rule. Tool handlers may not re-implement any of
them; they ask the functions here.

Three ideas shape the file:

* **Config is data, secrets are references.** `config.json` is a JSON file that
  holds policy only. Every secret in it is a *name* (`plane_key_ref`,
  `token_ref`); the value is resolved by `app.secrets.SecretResolver` at
  startup. A config file can therefore be reviewed and versioned without
  leaking a Plane key or a bearer token.
* **An upstream** is a Plane credential plus the states that credential may
  move work into. The key never leaves the server.
* **A token** is a bearer credential an MCP client presents. It resolves to one
  upstream plus a permission set and a project allowlist. Several tokens may
  share an upstream: the same Plane identity, different MCP scopes.

A token's permissions come from exactly one of two places — a named grant, or an
explicit list. They are never combined, so "what can this token do?" has one
answer that a reviewer can read.

Fail-closed is the rule: a missing or malformed secret, an empty project or
state list, or a token with no permissions aborts startup rather than
defaulting to "everything".
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    model_validator,
)

from app.plane.errors import PermissionDenied, ProjectNotAllowed, StateNotInAllowlist
from app.secrets import SecretError, SecretResolver

logger = logging.getLogger(__name__)

__all__ = [
    "GRANTS",
    "PERMISSIONS",
    "ConfigError",
    "Permission",
    "Settings",
    "Token",
    "Upstream",
    "load_settings",
]

# Any single element of a list may be "*", meaning "no restriction here".
WILDCARD = "*"


class ConfigError(RuntimeError):
    """Configuration is missing or invalid. Startup must abort."""


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value.strip()


NonBlank = Annotated[str, AfterValidator(_not_blank)]

# --- permissions -------------------------------------------------------------
#
# Flat and explicit. There are no implied parents: a token that may update a
# work item does not automatically gain the right to move it to another state.
# The single helper relationship (`state:set-completed` without
# `work_item:update:state`) is enforced as an error, not expanded.

READ_PERMISSIONS: frozenset[str] = frozenset(
    {
        "project:list",
        "module:list",
        "state:list",
        "label:list",
        "member:list",
        "work_item:list",
        "work_item:get",
        "comment:list",
        "archived:list",
    }
)

WRITE_PERMISSIONS: frozenset[str] = frozenset(
    {
        "comment:create",
        "work_item:create",
        "work_item:update",
        "work_item:update:state",
        "state:set-completed",
        "work_item:update:priority",
        "work_item:update:labels",
        "work_item:update:module",
        "work_item:assign",
        "work_item:delete",
        "workitem:archive",
        "workitem:restore",
    }
)

PERMISSIONS: frozenset[str] = READ_PERMISSIONS | WRITE_PERMISSIONS

# A permission that is meaningless without its base grant.
_DEPENDS = {
    "work_item:update:state": {"work_item:update"},
    "work_item:update:priority": {"work_item:update"},
    "work_item:update:labels": {"work_item:update"},
    "work_item:update:module": {"work_item:update"},
    "state:set-completed": {"work_item:update:state"},
    "work_item:assign": {"work_item:create", "work_item:update"},
}

# The permission each field argument needs on create and on update. Any field a
# token lacks is refused *by name* rather than silently dropped, so a model can
# read the refusal and adapt.
FIELD_PERMISSIONS: dict[str, str] = {
    "state_id": "work_item:update:state",
    "state": "work_item:update:state",
    "priority": "work_item:update:priority",
    "labels": "work_item:update:labels",
    "label_ids": "work_item:update:labels",
    "module_id": "work_item:update:module",
    "assignee_ids": "work_item:assign",
}

GRANTS: dict[str, frozenset[str]] = {
    # Reader, nothing else.
    "observer": READ_PERMISSIONS,
    # Reads and comments — the evidence-posting actor.
    "commenter": READ_PERMISSIONS | {"comment:create"},
    # Files work and hands it out, but cannot start it.
    "planner": READ_PERMISSIONS | {"comment:create", "work_item:create", "work_item:assign"},
    # Works items through everything except completion and deletion.
    "developer": READ_PERMISSIONS
    | {
        "comment:create",
        "work_item:create",
        "work_item:update",
        "work_item:update:state",
        "work_item:update:priority",
        "work_item:update:labels",
        "work_item:update:module",
        "work_item:assign",
    },
    # Verifies work: may set completed, may not create or delete.
    "reviewer": READ_PERMISSIONS
    | {
        "comment:create",
        "work_item:update",
        "work_item:update:state",
        "state:set-completed",
        "work_item:update:priority",
        "work_item:update:labels",
        "work_item:update:module",
        "workitem:archive",
    },
    # Everything the server can do to an existing item, including deletion.
    "maintainer": READ_PERMISSIONS
    | {
        "comment:create",
        "work_item:create",
        "work_item:update",
        "work_item:update:state",
        "state:set-completed",
        "work_item:update:priority",
        "work_item:update:labels",
        "work_item:update:module",
        "work_item:assign",
        "work_item:delete",
        "workitem:archive",
        "workitem:restore",
    },
}

Permission = Literal[
    "project:list",
    "module:list",
    "state:list",
    "label:list",
    "member:list",
    "work_item:list",
    "work_item:get",
    "comment:list",
    "archived:list",
    "comment:create",
    "work_item:create",
    "work_item:update",
    "work_item:update:state",
    "state:set-completed",
    "work_item:update:priority",
    "work_item:update:labels",
    "work_item:update:module",
    "work_item:assign",
    "work_item:delete",
    "workitem:archive",
    "workitem:restore",
]

GrantName = Literal["observer", "commenter", "planner", "developer", "reviewer", "maintainer"]


def _check_permissions(owner: str, permissions: frozenset[str]) -> None:
    """Refuse unknown, empty, or dependent-without-base permission sets."""
    if not permissions:
        raise ValueError(f"{owner} has an empty permission list")
    unknown = permissions - PERMISSIONS
    if unknown:
        raise ValueError(f"{owner} names unknown permissions: {', '.join(sorted(unknown))}")
    for permission, needed in _DEPENDS.items():
        if permission in permissions and not (needed & permissions):
            raise ValueError(f"{owner} has {permission!r} without {' or '.join(sorted(repr(item) for item in needed))}")


def _check_list(owner: str, values: tuple[str, ...], what: str) -> None:
    """A list may be a lone wildcard or a set of names/UUIDs. Never empty.

    `["*", "X"]` is rejected: the wildcard already allows everything, so mixing
    it with entries is a sign the author meant one or the other.
    """
    if not values:
        raise ValueError(f"{owner} must list at least one {what} (or '*')")
    if WILDCARD in values and len(values) > 1:
        raise ValueError(f"{owner} mixes '*' with explicit {what}s: use '*' alone or list them")


def _is_wildcard(values: list[str] | frozenset[str]) -> bool:
    return WILDCARD in values


class Upstream(BaseModel):
    """A Plane credential and the states it may move work into.

    The reference is resolved at load time into `plane_key`; the model itself
    never sees a reference.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    plane_key: SecretStr = Field(exclude=True, repr=False)
    # The operator's gate: work may only be moved into a state named here.
    # `["*"]` allows any state. `state:set-completed` on the token is still a
    # separate capability gate (see NOTES, the two-gate rule).
    states: list[NonBlank] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> Upstream:
        if not self.plane_key.get_secret_value().strip():
            raise ValueError("plane_key must not be blank")
        _check_list("upstream states", tuple(self.states), "state")
        return self

    @property
    def allows_any_state(self) -> bool:
        return _is_wildcard(self.states)

    def allows_state(self, name: str) -> bool:
        return self.allows_any_state or name in self.states


class Token(BaseModel):
    """One bearer token: who it is, what it may do, and where it may do it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: NonBlank
    grant: GrantName | None = None
    permissions: frozenset[Permission] | None = None
    upstream: NonBlank | None = None
    projects: list[NonBlank] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> Token:
        if (self.grant is None) == (self.permissions is None):
            raise ValueError("a token needs exactly one of 'grant' or 'permissions'")
        _check_permissions(self.name, self.effective_permissions)
        _check_list(f"token {self.name!r} projects", tuple(self.projects), "project")
        return self

    @property
    def effective_permissions(self) -> frozenset[str]:
        """The grant's permissions, or the explicit list. Never both."""
        if self.grant is not None:
            return GRANTS[self.grant]
        assert self.permissions is not None  # guaranteed by the model validator
        return frozenset(self.permissions)

    @property
    def allows_any_project(self) -> bool:
        return _is_wildcard(self.projects)

    def can(self, permission: str) -> bool:
        return permission in self.effective_permissions


# --- the config file ---------------------------------------------------------

DEFAULT_CONFIG_FILE = Path("config.json")
# The quick-start setup writes here; a missing file falls back to these values.
_DEFAULT_PLANE_URL = "https://plane.invalid"
_DEFAULT_HOST_HEADER = "plane.invalid"
_DEFAULT_WORKSPACE_SLUG = "example"
_DEFAULT_MCP_HOSTS = ["plane-mcp", "plane-mcp:*", "127.0.0.1:8000", "localhost:8000"]
_DEFAULT_AGENT_STATES = ["Backlog", "Todo", "In Progress"]


class PlaneUpstreamRef(BaseModel):
    """One entry of `upstreams`: a secret reference and its state allowlist."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plane_key_ref: NonBlank
    states: list[NonBlank] = Field(min_length=1)


class TokenEntry(BaseModel):
    """One entry of `tokens`: how to resolve the bearer value, and its scope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    token_ref: NonBlank
    name: NonBlank
    grant: GrantName | None = None
    permissions: frozenset[Permission] | None = None
    upstream: NonBlank | None = None
    projects: list[NonBlank] = Field(min_length=1)


class PlaneConfig(BaseModel):
    """The `plane` block: where Plane is, not how to authenticate to it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    url: NonBlank = _DEFAULT_PLANE_URL
    host_header: NonBlank = _DEFAULT_HOST_HEADER
    workspace_slug: NonBlank = _DEFAULT_WORKSPACE_SLUG


class ConfigFile(BaseModel):
    """The on-disk `config.json`: policy, with secrets named rather than held."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plane: PlaneConfig = Field(default_factory=PlaneConfig)
    mcp_allowed_hosts: list[NonBlank] = Field(default_factory=lambda: list(_DEFAULT_MCP_HOSTS))
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    upstreams: dict[NonBlank, PlaneUpstreamRef] = Field(min_length=1)
    tokens: dict[NonBlank, TokenEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> ConfigFile:
        if not self.mcp_allowed_hosts:
            raise ValueError("mcp_allowed_hosts must name at least one host")
        undefined = sorted({entry.upstream for entry in self.tokens.values() if entry.upstream} - set(self.upstreams))
        if undefined:
            raise ValueError(f"tokens reference undefined upstreams: {', '.join(undefined)}")
        needs_default = [key for key, entry in self.tokens.items() if entry.upstream is None]
        if needs_default and "default" not in self.upstreams:
            raise ValueError(
                "tokens without an 'upstream' need an upstream named 'default'; "
                f"missing it for: {', '.join(sorted(needs_default))}"
            )
        return self

    @classmethod
    def default(cls) -> ConfigFile:
        """The configuration a quick-start install gets when it edits nothing.

        One upstream named `agent` covering the stock Plane states except
        completion, and one token named `open-webui` whose bearer value the
        setup script generates. It is not loadable as-is: the token reference
        has no secret until the setup script writes one, so startup fails
        closed rather than running with no token.
        """
        return cls.model_validate(
            {
                "upstreams": {"default": {"plane_key_ref": "agent", "states": _DEFAULT_AGENT_STATES}},
                "tokens": {
                    "open-webui": {
                        "token_ref": "open-webui",
                        "name": "open-webui",
                        "grant": "developer",
                        "projects": [WILDCARD],
                    }
                },
            }
        )


class Settings(BaseModel):
    """Resolved configuration: the file's policy plus resolved secrets."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plane_base_url: NonBlank = _DEFAULT_PLANE_URL
    plane_host_header: NonBlank = _DEFAULT_HOST_HEADER
    plane_workspace_slug: NonBlank = _DEFAULT_WORKSPACE_SLUG
    plane_mcp_allowed_hosts: list[NonBlank] = Field(default_factory=lambda: list(_DEFAULT_MCP_HOSTS))
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    request_timeout_seconds: float = Field(default=30.0, gt=0)
    request_retries: int = Field(default=2, ge=0, le=10)

    upstreams: dict[NonBlank, Upstream] = Field(min_length=1)
    tokens: dict[str, Token] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if not self.plane_mcp_allowed_hosts:
            raise ValueError("plane_mcp_allowed_hosts must name at least one host")
        for bearer, entry in self.tokens.items():
            if len(bearer) < 32:
                raise ValueError(f"token {entry.name!r} is shorter than 32 characters")
        return self

    @property
    def api_prefix(self) -> str:
        return f"/api/v1/workspaces/{self.plane_workspace_slug}"

    def upstream_for(self, token: Token) -> Upstream:
        """The upstream a token acts as. Resolved once, at startup."""
        return self.upstreams[token.upstream or "default"]

    def projects_for(self, token: Token) -> frozenset[str]:
        """The token's project allowlist, minus the wildcard sentinel."""
        return frozenset(project for project in token.projects if project != WILDCARD)

    def check_project(self, token: Token, project_id: str) -> None:
        # A wildcard defers to Plane: the upstream key's own access is the
        # boundary, and a project it cannot reach fails at Plane, not here.
        if token.allows_any_project:
            return
        if project_id not in self.projects_for(token):
            raise ProjectNotAllowed(f"project {project_id!r} is not in the allowlist for this token")

    def check_can(self, token: Token, permission: str) -> None:
        if not token.can(permission):
            raise PermissionDenied(f"token {token.name!r} does not hold {permission!r}")

    def check_state(self, upstream: Upstream, state_name: str) -> None:
        if not upstream.allows_state(state_name):
            allowed = ", ".join(upstream.states)
            raise StateNotInAllowlist(
                f"state {state_name!r} is not in the allowlist for this upstream (allowed: {allowed}). "
                "If the state exists under another name on this project, adjust the upstream's 'states'."
            )

    def token_for(self, bearer: str) -> Token | None:
        """Constant-time bearer lookup.

        Iterating every entry and comparing with `compare_digest` avoids
        leaking which token was closest to a match through timing.
        """
        import hmac

        found: Token | None = None
        for candidate, token in self.tokens.items():
            if hmac.compare_digest(candidate.encode(), bearer.encode()):
                found = token
        return found

    def token_names(self) -> list[str]:
        """Names only, for logs. Bearer tokens must never be logged."""
        return [entry.name for entry in self.tokens.values()]


# `Settings` refers to `Upstream`/`Token` before they are defined so the file can
# read in the order it matters; resolve the reference once, at import time.
Settings.model_rebuild()


# --- loading -----------------------------------------------------------------


def _resolve(config: ConfigFile, resolver: SecretResolver) -> Settings:
    """Turn the file's references into resolved secrets. Fails on any missing."""
    upstreams: dict[str, Upstream] = {}
    for name, ref in config.upstreams.items():
        try:
            plane_key = resolver.plane_key(ref.plane_key_ref)
        except SecretError as exc:
            raise ConfigError(str(exc)) from exc
        upstreams[name] = Upstream(plane_key=plane_key, states=ref.states)

    tokens: dict[str, Token] = {}
    for entry in config.tokens.values():
        try:
            bearer = resolver.token(entry.token_ref)
        except SecretError as exc:
            raise ConfigError(str(exc)) from exc
        value = bearer.get_secret_value()
        tokens[value] = Token(
            name=entry.name,
            grant=entry.grant,
            permissions=entry.permissions,
            upstream=entry.upstream,
            projects=entry.projects,
        )

    return Settings(
        plane_base_url=config.plane.url,
        plane_host_header=config.plane.host_header,
        plane_workspace_slug=config.plane.workspace_slug,
        plane_mcp_allowed_hosts=config.mcp_allowed_hosts,
        log_level=config.log_level,
        upstreams=upstreams,
        tokens=tokens,
    )


def load_config_file(
    path: Path | None = None,
    *,
    environ: dict[str, str] | None = None,
) -> ConfigFile:
    """Read `config.json`, or the built-in defaults when the file is absent.

    The path may also come from `PLANE_CONFIG_FILE`. Fail-closed: a file that
    exists but cannot be parsed aborts; it is never silently ignored.
    """
    import os

    source = environ if environ is not None else os.environ
    chosen = path or Path(source.get("PLANE_CONFIG_FILE", DEFAULT_CONFIG_FILE))
    if not chosen.is_file():
        try:
            return ConfigFile.default()
        except ValidationError as exc:
            raise ConfigError(f"the built-in default config is invalid: {exc}") from exc
    try:
        raw: Any = json.loads(chosen.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read {chosen}: {exc}") from exc
    try:
        return ConfigFile.model_validate(raw)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'config'}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigError(f"invalid {chosen}: {details}") from exc


def load_settings(
    path: Path | None = None,
    *,
    environ: dict[str, str] | None = None,
    resolver: SecretResolver | None = None,
) -> Settings:
    """Resolve the config file and its secrets, converting any failure to `ConfigError`."""
    config = load_config_file(path, environ=environ)
    try:
        return _resolve(config, resolver or SecretResolver(environ))
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'config'}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigError(f"invalid configuration: {details}") from exc
