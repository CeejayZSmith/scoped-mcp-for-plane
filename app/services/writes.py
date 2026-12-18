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
from app.plane.errors import NothingToUpdate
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
        row = await plane.create_work_item(project_id, body.model_dump(exclude_none=True))
    return WorkItem.model_validate(row)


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
    return WorkItem.model_validate(row)


async def create_comment(
    settings: Settings, consumer: ConsumerProfile, project_id: str, issue_id: str, body: CreateComment
) -> dict[str, Any]:
    settings.check_can_write(consumer)
    settings.check_project(consumer, project_id)
    async with _client(settings, consumer) as plane:
        return await plane.create_comment(project_id, issue_id, body.model_dump())
