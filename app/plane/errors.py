"""Plane upstream errors.

`ToolError` is deliberately *not* used here. These errors are raised inside the
Plane client and translated once, at the tool boundary, into the appropriate
MCP outcome. Keeping them independent of the SDK lets `app/plane/` be tested
without MCP.
"""

from __future__ import annotations


class PlaneError(Exception):
    """Base class for everything the Plane client raises."""


class PlaneConfigError(PlaneError):
    """The request cannot be made with the current configuration."""


class ProjectNotAllowed(PlaneConfigError):
    """The project is outside the caller's allowlist (or does not exist)."""


class StateNotInAllowlist(PlaneConfigError):
    """The requested state exists, but the token's upstream does not list it.

    Distinct from `StateGroupForbidden` (the old group denylist) and from
    `StateNotFound`: the state is real, the operator just has not opened it to
    that upstream. The message names what is allowed so a caller can adapt.
    """


class StateNotFound(PlaneConfigError):
    """No state with that id exists on the project."""


class NothingToUpdate(PlaneConfigError):
    """An update was requested with no fields to change."""


class ModuleNotApplied(PlaneError):
    """Plane answered success but the work item is not in the module asked for.

    Module membership is a relation set by a second call; a call that returned
    success but left the relation unchanged is a failure, not a success (the
    same rule as StateNotApplied, NOTES.md F7/F10).
    """


class ModuleNotFound(PlaneError):
    """No module with that id exists on the project.

    Checked before a create so a mistyped module id cannot leave an orphan work
    item behind (NOTES.md F10).
    """


class StateNotApplied(PlaneError):
    """Plane answered success but the work item is not in the state asked for.

    Plane ignores a state field it does not recognise rather than rejecting it
    (NOTES.md F7), so the only honest check is the state in the response.
    """


class DeleteNotConfirmed(PlaneError):
    """Plane answered success to a delete, but the item is still readable."""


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
