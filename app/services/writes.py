"""Write-side service functions.

Only three mutations exist: create a work item, update a work item, and create a
comment. The write path is where the security model earns its keep:

* the consumer's profile must permit writes;
* the project must be on the caller's allowlist;
* a state may only be set if its group is not forbidden, and the group is read
  from Plane rather than trusted from the caller.
"""

from __future__ import annotations

from typing import Any

from app.config import ConsumerProfile, Settings
from app.plane.client import PlaneClient
from app.plane.errors import NothingToUpdate, PlaneUpstreamError, StateNotApplied
from app.plane.schemas import CreateComment, CreateWorkItem, UpdateWorkItem, WorkItem
from app.services import reads


def _client(settings: Settings, consumer: ConsumerProfile) -> PlaneClient:
    return PlaneClient(settings, api_key=consumer.plane_key.get_secret_value())


async def create_work_item(
    settings: Settings, consumer: ConsumerProfile, project_id: str, body: CreateWorkItem
) -> WorkItem:
    settings.check_can_write(consumer)
    settings.check_project(consumer, project_id)
    if body.state_id is not None:
        # Raises StateGroupForbidden / StateNotFound before anything is sent.
        await reads.require_settable_state(settings, consumer, project_id, body.state_id)
    async with _client(settings, consumer) as plane:
        row = await plane.create_work_item(project_id, body.payload())
        if body.state_id is not None:
            # The create response does not always expand `state`; a follow-up read
            # is cheap next to a work item silently filed in the wrong state.
            row = await plane.get_work_item(project_id, _created_id(row))
    item = WorkItem.model_validate(row)
    _require_state_applied(item, body.state_id)
    return item


async def update_work_item(
    settings: Settings,
    consumer: ConsumerProfile,
    project_id: str,
    issue_id: str,
    body: UpdateWorkItem,
) -> WorkItem:
    settings.check_can_write(consumer)
    settings.check_project(consumer, project_id)
    if body.state_id is not None:
        await reads.require_settable_state(settings, consumer, project_id, body.state_id)
    payload = body.payload()
    if not payload:
        raise NothingToUpdate("nothing to update: supply at least one field")
    async with _client(settings, consumer) as plane:
        row = await plane.update_work_item(project_id, issue_id, payload)
    item = WorkItem.model_validate(row)
    _require_state_applied(item, body.state_id)
    return item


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
    settings: Settings, consumer: ConsumerProfile, project_id: str, issue_id: str, body: CreateComment
) -> dict[str, Any]:
    settings.check_can_write(consumer)
    settings.check_project(consumer, project_id)
    async with _client(settings, consumer) as plane:
        return await plane.create_comment(project_id, issue_id, body.model_dump())
