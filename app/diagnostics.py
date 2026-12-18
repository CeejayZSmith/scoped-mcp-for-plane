"""Operator diagnostics built from fixed actions, configured labels and typed errors."""

from app.plane.errors import (
    ArchiveNotApplied,
    DeleteNotConfirmed,
    ModuleNotApplied,
    PermissionDenied,
    PlaneConfigError,
    PlaneError,
    PlaneResponseError,
    PlaneTransportError,
    PlaneUpstreamError,
    PlaneWriteUnconfirmed,
    ProjectNotAllowed,
    StateNotInAllowlist,
    WorkItemFieldsNotApplied,
    WriteNotAllowed,
    WriteVerificationFailed,
)


def event(
    action: str,
    outcome: str,
    *,
    client: str | None = None,
    upstream: str | None = None,
    status: int = 0,
    reason: str | None = None,
) -> str:
    """Format an event without emitting empty fields or multiline labels."""
    fields = [f"action={action}", f"outcome={outcome}"]
    if client is not None:
        fields.append(f"client={client!r}")
    if upstream is not None:
        fields.append(f"upstream={upstream!r}")
    if status:
        fields.append(f"status={status}")
    if reason is not None:
        fields.append(f"reason={reason!r}")
    return " ".join(fields)


def plane_outcome(error: PlaneError) -> str:
    """Use the existing error categories without reading exception messages."""
    if isinstance(error, (PermissionDenied, ProjectNotAllowed, StateNotInAllowlist, WriteNotAllowed)):
        return "denied"
    if isinstance(error, (PlaneWriteUnconfirmed, WriteVerificationFailed)):
        return "write_unconfirmed"
    if isinstance(error, (ArchiveNotApplied, DeleteNotConfirmed, ModuleNotApplied, WorkItemFieldsNotApplied)):
        return "write_not_applied"
    if isinstance(error, PlaneTransportError):
        return "network_failure"
    if isinstance(error, PlaneResponseError):
        return "invalid_upstream_response"
    if isinstance(error, PlaneUpstreamError):
        if error.status_code == 408 or error.status_code >= 500:
            return "upstream_failure"
        return "plane_refused"
    if isinstance(error, PlaneConfigError):
        return "invalid_request"
    return "operation_failed"
