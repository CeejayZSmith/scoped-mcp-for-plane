"""Configuration and the security rules derived from it.

This module owns every business rule. Tool handlers may not re-implement any of
them; they ask the functions here.

Two ideas shape the file:

* **An upstream** is a Plane credential. It is a secret and never leaves the
  server.
* **A token** is a bearer credential an MCP client presents. It resolves to one
  upstream plus a permission set and a project allowlist. Several tokens may
  share an upstream: the same Plane identity, different MCP scopes.

A token's permissions come from exactly one of two places — a named grant, or an
explicit list. They are never combined, so "what can this token do?" has one
answer that a reviewer can read.

Fail-closed is the rule: a missing or malformed allowlist aborts startup rather
than defaulting to "everything".
"""

from __future__ import annotations

import logging
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.plane.errors import PermissionDenied, ProjectNotAllowed, StateGroupForbidden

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


class Upstream(BaseModel):
    """A Plane credential. Secret; never exposed to a client."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plane_key: SecretStr
    # The operator's safety net: states in these groups may never be set, even
    # by a token holding `state:set-completed`.
    forbidden_state_groups: frozenset[str] = frozenset({"completed"})

    @model_validator(mode="after")
    def _check(self) -> Upstream:
        if not self.plane_key.get_secret_value().strip():
            raise ValueError("plane_key must not be blank")
        return self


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
        return self

    @property
    def effective_permissions(self) -> frozenset[str]:
        """The grant's permissions, or the explicit list. Never both."""
        if self.grant is not None:
            return GRANTS[self.grant]
        assert self.permissions is not None  # guaranteed by the model validator
        return frozenset(self.permissions)

    def can(self, permission: str) -> bool:
        return permission in self.effective_permissions


class Settings(BaseSettings):
    """Environment configuration. Every field without a default is required."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", frozen=True)

    plane_base_url: NonBlank = "http://plane.example.com:80"
    plane_host_header: NonBlank = "plane.example.com"
    plane_workspace_slug: NonBlank = "example"
    # Withdrawn: keys belong to upstreams now. Present only so a stale .env
    # fails loudly instead of being silently ignored.
    plane_api_key: SecretStr | None = None

    plane_allowed_projects: list[NonBlank] = Field(min_length=1)

    # The whole token configuration, as one JSON object with `upstreams` and
    # `tokens`. See README for the shape.
    plane_tokens: PlaneTokens

    plane_mcp_allowed_hosts: list[NonBlank] = Field(default_factory=lambda: ["plane-mcp", "plane-mcp:*"])

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    request_timeout_seconds: float = Field(default=30.0, gt=0)
    request_retries: int = Field(default=2, ge=0, le=10)

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.plane_api_key is not None:
            raise ValueError(
                "PLANE_API_KEY is not supported: Plane keys are configured per upstream in PLANE_TOKENS. "
                "Remove PLANE_API_KEY from the environment."
            )
        if not self.plane_mcp_allowed_hosts:
            raise ValueError("PLANE_MCP_ALLOWED_HOSTS must name at least one host")

        for token, entry in self.plane_tokens.tokens.items():
            if len(token) < 32:
                raise ValueError(f"token {entry.name!r} is shorter than 32 characters")
            if not set(entry.projects) & set(self.plane_allowed_projects):
                raise ValueError(
                    f"token {entry.name!r} allows no project that PLANE_ALLOWED_PROJECTS permits "
                    "(the intersection is empty)"
                )
        return self

    @property
    def api_prefix(self) -> str:
        return f"/api/v1/workspaces/{self.plane_workspace_slug}"

    def upstream_for(self, token: Token) -> Upstream:
        """The upstream a token acts as. Resolved once, at startup."""
        return self.plane_tokens.resolve_upstream(token)

    def allowed_projects_for(self, token: Token) -> frozenset[str]:
        """The intersection of the global allowlist and the token's own list."""
        return frozenset(token.projects) & frozenset(self.plane_allowed_projects)

    def check_project(self, token: Token, project_id: str) -> None:
        if project_id not in self.allowed_projects_for(token):
            raise ProjectNotAllowed(f"project {project_id!r} is not in the allowlist for this token")

    def check_can(self, token: Token, permission: str) -> None:
        if not token.can(permission):
            raise PermissionDenied(f"token {token.name!r} does not hold {permission!r}")

    def check_state_group(self, upstream: Upstream, group: str) -> None:
        if group in upstream.forbidden_state_groups:
            raise StateGroupForbidden(
                f"states in group {group!r} are forbidden on this upstream and may not be set through this server"
            )

    def token_for(self, bearer: str) -> Token | None:
        """Constant-time bearer lookup.

        Iterating every entry and comparing with `compare_digest` avoids
        leaking which token was closest to a match through timing.
        """
        import hmac

        found: Token | None = None
        for candidate, token in self.plane_tokens.tokens.items():
            if hmac.compare_digest(candidate.encode(), bearer.encode()):
                found = token
        return found


class PlaneTokens(BaseModel):
    """The `PLANE_TOKENS` object: named upstreams and the tokens that use them."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    upstreams: dict[NonBlank, Upstream] = Field(min_length=1)
    tokens: dict[NonBlank, Token] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _reject_legacy_shape(cls, data: object) -> object:
        # A hard break on purpose: silently translating a token table into a
        # permission model would be the least safe way to migrate it.
        if isinstance(data, dict) and not {"upstreams", "tokens"} & data.keys():
            raise ValueError(
                "PLANE_TOKENS must have 'upstreams' and 'tokens' keys. The flat consumer table "
                "(token -> profile/plane_key) is no longer supported; see README, 'Configuration'."
            )
        return data

    @model_validator(mode="after")
    def _check(self) -> PlaneTokens:
        default_upstreams = [name for name, token in self.tokens.items() if token.upstream is None]
        undefined = sorted({token.upstream for token in self.tokens.values() if token.upstream} - set(self.upstreams))
        if undefined:
            raise ValueError(f"tokens reference undefined upstreams: {', '.join(undefined)}")
        if default_upstreams and "default" not in self.upstreams:
            raise ValueError(
                "tokens without an 'upstream' need an upstream named 'default'; "
                f"missing it for: {', '.join(self.tokens[token].name for token in default_upstreams)}"
            )
        return self

    def resolve_upstream(self, token: Token) -> Upstream:
        return self.upstreams[token.upstream or "default"]

    def token_names(self) -> list[str]:
        """Names only, for logs. Bearer tokens must never be logged."""
        return [entry.name for entry in self.tokens.values()]


# `Settings` refers to `PlaneTokens` before it is defined so the two classes can
# read in the order they matter; resolve the reference once, at import time.
Settings.model_rebuild()


def load_settings() -> Settings:
    """Resolve settings, converting any failure into `ConfigError`."""
    try:
        return Settings()  # type: ignore[call-arg]  # pydantic-settings supplies required fields
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'config'}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigError(f"invalid configuration: {details}") from exc
