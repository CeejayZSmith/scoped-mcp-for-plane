"""Write-side service functions.

Six mutations exist: create a work item, update one, comment on one, archive and
restore one, and delete one. The write path is where the security model earns
its keep:

* the token must hold the write permission the service needs;
* the project must be on the caller's allowlist (or the token wildcards it);
* a state may only be set if its name is in the upstream's `states` allowlist,
  and the name is read from Plane rather than trusted from the caller.
"""

from __future__ import annotations

from typing import Any

from app.config import FIELD_PERMISSIONS, Settings, Token
from app.plane.client import PlaneClient
from app.plane.errors import (
    DeleteNotConfirmed,
    ModuleNotApplied,
    ModuleNotFound,
    NothingToUpdate,
    PermissionDenied,
    PlaneError,
    PlaneNotFound,
    PlaneUpstreamError,
    StateNotApplied,
)
from app.plane.schemas import CreateComment, CreateWorkItem, UpdateWorkItem, WorkItem
from app.services import reads


def _check_fields(token: Token, supplied: dict[str, bool]) -> None:
    """Refuse a supplied field the token has no permission for, before any call."""
    for field, permission in FIELD_PERMISSIONS.items():
        if supplied.get(field) and not token.can(permission):
            raise PermissionDenied(f"this token may not set {field!r}; it needs {permission!r}")


def _client(settings: Settings, token: Token) -> PlaneClient:
    return PlaneClient(settings, api_key=settings.upstream_for(token).plane_key.get_secret_value())


async def create_work_item(
    settings: Settings,
    token: Token,
    project_id: str,
    body: CreateWorkItem,
    *,
    module_id: str | None = None,
) -> WorkItem:
    settings.check_can(token, "work_item:create")
    settings.check_project(token, project_id)
    _check_fields(
        token,
        {
            "state_id": body.state_id is not None,
            "priority": body.priority is not None,
            "labels": body.labels is not None,
            "module_id": module_id is not None,
            "assignee_ids": body.assignees is not None,
        },
    )
    if body.state_id is not None:
        # Raises StateNotInAllowlist / StateNotFound before anything is sent.
        await reads.require_settable_state(settings, token, project_id, body.state_id)
    async with _client(settings, token) as plane:
        if module_id is not None:
            # Prove the module exists *before* creating, so a typo cannot leave
            # an orphan work item behind (NOTES.md F10).
            await _require_module_exists(plane, project_id, module_id)
        row = await plane.create_work_item(project_id, body.payload())
        item_id = _created_id(row)
        if module_id is not None:
            try:
                # Membership is a relation, set by its own call, not an issue
                # field (NOTES.md F10).
                await _assign_module(plane, project_id, module_id, item_id)
            except PlaneError:
                # The create already succeeded; do not leave an item with no
                # module behind it. Roll it back, then let the error surface.
                await _roll_back_create(plane, project_id, item_id)
                raise
        if body.state_id is not None or module_id is not None:
            # The create response does not always expand `state` or reflect the
            # new membership; a follow-up read is cheap next to an item silently
            # filed in the wrong state or module.
            row = await plane.get_work_item(project_id, item_id)
        item = WorkItem.model_validate(row)
        if module_id is not None:
            item = await _attach_modules(plane, project_id, item)
        _require_state_applied(item, body.state_id)
        _require_module_applied(item, module_id)
    return item


async def update_work_item(
    settings: Settings,
    token: Token,
    project_id: str,
    issue_id: str,
    body: UpdateWorkItem,
    *,
    module_id: str | None = None,
) -> WorkItem:
    settings.check_can(token, "work_item:update")
    settings.check_project(token, project_id)
    _check_fields(
        token,
        {
            "state_id": body.state_id is not None,
            "priority": body.priority is not None,
            "labels": body.labels is not None,
            "module_id": module_id is not None,
            "assignee_ids": body.assignees is not None,
        },
    )
    if body.state_id is not None:
        await reads.require_settable_state(settings, token, project_id, body.state_id)
    payload = body.payload()
    if not payload and module_id is None:
        raise NothingToUpdate("nothing to update: supply at least one field")
    async with _client(settings, token) as plane:
        if payload:
            row = await plane.update_work_item(project_id, issue_id, payload)
        else:
            row = await plane.get_work_item(project_id, issue_id)
        item = WorkItem.model_validate(row)
        if module_id is not None:
            await _assign_module(plane, project_id, module_id, issue_id)
        # The PATCH response never carries module membership, and leaving it out
        # of a state-only update made a retained module look removed. The write
        # response is read back from the relation, the same as a read.
        item = await _attach_modules(plane, project_id, item)
    _require_state_applied(item, body.state_id)
    _require_module_applied(item, module_id)
    return item


async def _attach_modules(plane: PlaneClient, project_id: str, item: WorkItem) -> WorkItem:
    """Read an item's module membership from the relation and attach it."""
    membership = await reads.module_membership(plane, project_id)
    return item.with_modules(membership.get(item.id, []))


async def _require_module_exists(plane: PlaneClient, project_id: str, module_id: str) -> None:
    """Refuse a module id the project does not have, before any write."""
    for module in await plane.list_modules(project_id):
        if module["id"] == module_id:
            return
    raise ModuleNotFound(f"no module {module_id!r} on project {project_id!r}")


async def _roll_back_create(plane: PlaneClient, project_id: str, issue_id: str) -> None:
    """Delete a freshly created item whose module could not be set.

    A create that fails after the item exists must not leave the orphan behind
    (NOTES.md F10); the original error is what the caller sees.
    """
    try:
        await plane.delete_work_item(project_id, issue_id)
    except PlaneError:
        # Rollback is best-effort; the caller's error is the one that matters,
        # and a delete that did not take is caught by its own confirm-read.
        pass


async def _assign_module(plane: PlaneClient, project_id: str, module_id: str, issue_id: str) -> None:
    """Put a work item in a module, its only module.

    A `module_id` means "file it here", so any other module membership is
    removed first: an item that quietly stays in two modules is the same class
    of silent lie as a state that did not stick (NOTES.md F10).
    """
    for current in await plane.list_modules(project_id):
        if current["id"] != module_id:
            if issue_id in await plane.list_module_work_item_ids(project_id, current["id"]):
                await plane.remove_work_item_from_module(project_id, current["id"], issue_id)
    await plane.add_work_item_to_module(project_id, module_id, issue_id)


def _require_module_applied(item: WorkItem, requested: str | None) -> None:
    if requested is None:
        return
    if requested not in item.module_ids:
        raise ModuleNotApplied(
            f"Plane accepted the request but the work item is in modules {item.module_ids!r}, not "
            f"{[requested]!r}: the module assignment was not applied"
        )


def _created_id(row: dict[str, Any]) -> str:
    issue_id = row.get("id")
    if not isinstance(issue_id, str) or not issue_id:
        raise PlaneUpstreamError(0, "create response carried no work item id")
    return issue_id


def _require_state_applied(item: WorkItem, requested: str | None) -> None:
    """A write must never report a state Plane did not set (NOTES.md F7).

    Plane accepts a body it half understands: it answers 200 (or 201), moves
    `updated_at`, and leaves the state alone. The response is the only honest
    evidence, so a state that did not take is an error, not a success.
    """
    if requested is None:
        return
    actual = item.state_id
    if actual != requested:
        raise StateNotApplied(
            f"Plane accepted the request but the work item is in state {actual!r}, not {requested!r}: "
            "the state was not applied (this deployment may use a different state field)"
        )


async def create_comment(
    settings: Settings, token: Token, project_id: str, issue_id: str, body: CreateComment
) -> dict[str, Any]:
    settings.check_can(token, "comment:create")
    settings.check_project(token, project_id)
    async with _client(settings, token) as plane:
        return await plane.create_comment(project_id, issue_id, body.model_dump())


async def archive_work_item(settings: Settings, token: Token, project_id: str, issue_id: str) -> WorkItem:
    settings.check_can(token, "workitem:archive")
    settings.check_project(token, project_id)
    async with _client(settings, token) as plane:
        row = await plane.archive_work_item(project_id, issue_id)
    return WorkItem.model_validate(row)


async def restore_archived_work_item(settings: Settings, token: Token, project_id: str, issue_id: str) -> WorkItem:
    settings.check_can(token, "workitem:restore")
    settings.check_project(token, project_id)
    async with _client(settings, token) as plane:
        row = await plane.restore_archived_work_item(project_id, issue_id)
    return WorkItem.model_validate(row)


async def delete_work_item(settings: Settings, token: Token, project_id: str, issue_id: str) -> None:
    """Delete a work item, and prove that it is gone.

    Plane answers 204 for a delete it accepted. A deleted item is then absent
    from every read, so a follow-up read that still returns the item means the
    delete did not take — the same "never report a success that happened"
    rule the state write follows (NOTES.md F7, F8).
    """
    settings.check_can(token, "work_item:delete")
    settings.check_project(token, project_id)
    async with _client(settings, token) as plane:
        await plane.delete_work_item(project_id, issue_id)
        try:
            await plane.get_work_item(project_id, issue_id)
        except PlaneNotFound:
            return
    raise DeleteNotConfirmed(
        f"Plane accepted the delete of {issue_id!r} but the work item is still readable; it was not deleted"
    )
