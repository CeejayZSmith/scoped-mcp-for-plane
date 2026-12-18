"""Plane client and service errors.

The tool boundary translates these SDK-independent errors into MCP tool errors.
"""

from __future__ import annotations


class PlaneError(Exception):
    """Base class for errors reported by the Plane client and services."""


class PlaneConfigError(PlaneError):
    """The request cannot be made with the current configuration."""


class ProjectNotAllowed(PlaneConfigError):
    """The project is outside the caller's allowlist."""


class StateNotInAllowlist(PlaneConfigError):
    """Plane returned the requested state, but its name is outside the upstream's allowlist."""


class StateNotFound(PlaneConfigError):
    """The project's state metadata did not include the requested ID."""


class NothingToUpdate(PlaneConfigError):
    """An update was requested with no fields to change."""


class ModuleNotApplied(PlaneError):
    """The requested module change was rejected or contradicted by read-back."""


class ModuleNotFound(PlaneError):
    """The project's module list did not include the requested ID.

    Check before creating or updating a work item, since filing it in a module
    requires a separate relation write.
    """


class WorkItemFieldsNotApplied(PlaneError):
    """The stored work-item fields differ from the requested values."""


class ArchiveNotApplied(PlaneError):
    """The stored archive status contradicts the requested change."""


class WriteVerificationFailed(PlaneError):
    """A follow-up read could not establish the outcome of an acknowledged write."""


class DeleteNotConfirmed(PlaneError):
    """The item is still readable after a delete attempt."""


class WriteNotAllowed(PlaneConfigError):
    """The caller asked for a write it is not permitted to make."""


class PermissionDenied(PlaneConfigError):
    """The caller's token does not hold the permission a call requires."""


class PlaneUpstreamError(PlaneError):
    """The upstream request or response could not be used."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"Plane returned {status_code}: {message}" if status_code else f"Plane: {message}")
        self.status_code = status_code
        self.message = message


class PlaneAuthError(PlaneUpstreamError):
    """Plane rejected the API key (401/403)."""


class PlaneNotFound(PlaneUpstreamError):
    """Plane reports the resource does not exist (404)."""


class ArchiveUnavailable(PlaneUpstreamError):
    """The archive route or its target is unavailable on the connected API."""

    def __init__(self, status_code: int, operation: str) -> None:
        super().__init__(
            status_code,
            f"cannot {operation}: Plane CE v1.5.1 does not expose work item archive operations in REST v1. "
            "On deployments that support this route, check the project and work item IDs and their visibility.",
        )


class PlaneRateLimited(PlaneUpstreamError):
    """Plane asked us to slow down (429)."""


class PlaneValidationError(PlaneUpstreamError):
    """Plane rejected the request data."""


class PlaneTransportError(PlaneUpstreamError):
    """The HTTP client could not complete the request."""


class PlaneResponseError(PlaneUpstreamError):
    """Plane returned an unexpected status or unusable payload."""


class PlaneWriteUnconfirmed(PlaneUpstreamError):
    """A mutation may have taken effect even though its outcome is unknown."""

    def __init__(self, status_code: int, reason: str) -> None:
        super().__init__(
            status_code,
            f"{reason}. The write may have succeeded. Check Plane to see whether the change "
            "was applied before retrying.",
        )
