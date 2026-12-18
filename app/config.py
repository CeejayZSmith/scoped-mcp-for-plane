"""Configuration and the security rules derived from it.

This module owns every business rule. Tool handlers may not re-implement any of
them; they raise the errors defined in `app.plane.errors` by asking the
functions here.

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

from app.plane.errors import ProjectNotAllowed, StateGroupForbidden, WriteNotAllowed

logger = logging.getLogger(__name__)

__all__ = ["ConfigError", "ConsumerProfile", "Settings", "load_settings"]


class ConfigError(RuntimeError):
    """Configuration is missing or invalid. Startup must abort."""


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value.strip()


NonBlank = Annotated[str, AfterValidator(_not_blank)]
ProfileName = Literal["read-only", "read-write"]


class ConsumerProfile(BaseModel):
    """One entry from `PLANE_CONSUMERS`: who a bearer token is, and what it may do."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: NonBlank
    profile: ProfileName
    plane_key: SecretStr
    projects: list[NonBlank] = Field(min_length=1)

    @property
    def can_write(self) -> bool:
        return self.profile == "read-write"


class Settings(BaseSettings):
    """Environment configuration. Every field without a default is required."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", frozen=True)

    plane_base_url: NonBlank = "http://plane.example.com:80"
    plane_host_header: NonBlank = "plane.example.com"
    plane_workspace_slug: NonBlank = "example"
    # Withdrawn in the specification in favour of PLANE_CONSUMERS; present only
    # so a stale .env fails loudly instead of being silently ignored.
    plane_api_key: SecretStr | None = None

    plane_allowed_projects: list[NonBlank] = Field(min_length=1)
    plane_forbidden_state_groups: list[NonBlank] = Field(default_factory=lambda: ["completed"])

    plane_consumers: dict[NonBlank, ConsumerProfile]

    plane_mcp_allowed_hosts: list[NonBlank] = Field(default_factory=lambda: ["plane-mcp", "plane-mcp:*"])

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    request_timeout_seconds: float = Field(default=30.0, gt=0)
    request_retries: int = Field(default=2, ge=0, le=10)

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.plane_api_key is not None:
            raise ValueError(
                "PLANE_API_KEY is not supported: Plane keys are configured per consumer in "
                "PLANE_CONSUMERS. Remove PLANE_API_KEY from the environment."
            )
        if not self.plane_consumers:
            raise ValueError("PLANE_CONSUMERS must name at least one consumer")
        if not self.plane_mcp_allowed_hosts:
            raise ValueError("PLANE_MCP_ALLOWED_HOSTS must name at least one host")
        for token, consumer in self.plane_consumers.items():
            if not consumer.projects:
                raise ValueError(f"consumer {consumer.name!r} has an empty project list")
            if not set(consumer.projects) & set(self.plane_allowed_projects):
                raise ValueError(
                    f"consumer {consumer.name!r} allows no project that PLANE_ALLOWED_PROJECTS permits "
                    "(the intersection is empty)"
                )
            if len(token) < 32:
                raise ValueError(f"consumer {consumer.name!r} has a bearer token shorter than 32 characters")
        return self

    @property
    def api_prefix(self) -> str:
        return f"/api/v1/workspaces/{self.plane_workspace_slug}"

    def allowed_projects_for(self, consumer: ConsumerProfile) -> frozenset[str]:
        """The intersection of the global allowlist and the consumer's own list."""
        return frozenset(consumer.projects) & frozenset(self.plane_allowed_projects)

    def check_project(self, consumer: ConsumerProfile, project_id: str) -> None:
        if project_id not in self.allowed_projects_for(consumer):
            raise ProjectNotAllowed(f"project {project_id!r} is not in the allowlist for this consumer")

    def check_can_write(self, consumer: ConsumerProfile) -> None:
        if not consumer.can_write:
            raise WriteNotAllowed(f"consumer {consumer.name!r} is read-only")

    def check_state_group(self, group: str) -> None:
        if group in self.plane_forbidden_state_groups:
            raise StateGroupForbidden(f"states in group {group!r} may not be set through this server")

    def consumer_for_token(self, token: str) -> ConsumerProfile | None:
        """Constant-time bearer lookup.

        Iterating every entry and comparing with `compare_digest` avoids
        leaking which token was closest to a match through timing.
        """
        import hmac

        found: ConsumerProfile | None = None
        for candidate, consumer in self.plane_consumers.items():
            if hmac.compare_digest(candidate.encode(), token.encode()):
                found = consumer
        return found


def load_settings() -> Settings:
    """Resolve settings, converting any failure into `ConfigError`."""
    try:
        return Settings()  # type: ignore[call-arg]  # pydantic-settings supplies required fields
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'config'}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigError(f"invalid configuration: {details}") from exc
