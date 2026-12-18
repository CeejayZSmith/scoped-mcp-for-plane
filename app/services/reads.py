"""Read-side service functions.

Each function takes the caller's consumer and returns plain data. They enforce
the project allowlist, and they filter *client-side* where Plane cannot: CE
silently ignores unknown query parameters and rejects `pql`/`filters`, so a
server-side filter would be a correctness trap (NOTES.md F5).
"""

from __future__ import annotations

from typing import Any

from app.config import ConsumerProfile, Settings
from app.plane.client import MODULE_ISSUES, PlaneClient
from app.plane.errors import StateGroupForbidden, StateNotFound
from app.plane.schemas import LabelRef, Module, Project, StateRef, WorkItem


def _client(settings: Settings, consumer: ConsumerProfile) -> PlaneClient:
    return PlaneClient(settings, api_key=consumer.plane_key.get_secret_value())


async def list_projects(settings: Settings, consumer: ConsumerProfile) -> list[Project]:
    """Projects the consumer may see, intersected with the global allowlist."""
    allowed = settings.allowed_projects_for(consumer)
    async with _client(settings, consumer) as plane:
        rows = await plane.list_projects()
    projects = [Project.model_validate(row) for row in rows]
    # Never reveal a project outside the allowlist, even if Plane would list it.
    return [project for project in projects if project.id in allowed]


async def list_modules(settings: Settings, consumer: ConsumerProfile, project_id: str) -> list[Module]:
    settings.check_project(consumer, project_id)
    async with _client(settings, consumer) as plane:
        rows = await plane.list_modules(project_id)
    return [Module.model_validate(row) for row in rows]


async def list_states(settings: Settings, consumer: ConsumerProfile, project_id: str) -> list[StateRef]:
    settings.check_project(consumer, project_id)
    async with _client(settings, consumer) as plane:
        rows = await plane.list_states(project_id)
    return [StateRef.model_validate(row) for row in rows]


async def list_labels(settings: Settings, consumer: ConsumerProfile, project_id: str) -> list[LabelRef]:
    settings.check_project(consumer, project_id)
    async with _client(settings, consumer) as plane:
        rows = await plane.list_labels(project_id)
    return [LabelRef.model_validate(row) for row in rows]


async def list_work_items(
    settings: Settings,
    consumer: ConsumerProfile,
    project_id: str,
    *,
    module_id: str | None = None,
    state_id: str | None = None,
    label_id: str | None = None,
    limit: int | None = None,
) -> list[WorkItem]:
    """Work items, optionally narrowed here rather than by Plane.

    A `module_id` is resolved through the module's own work-item endpoint,
    which is the authoritative membership list. `state_id` and `label_id` are
    applied client-side.

    `limit` caps how many items are *returned*; paging still reads every page
    Plane offers, because a client-side filter cannot stop early without risking
    a missed match.
    """
    settings.check_project(consumer, project_id)
    async with _client(settings, consumer) as plane:
        if module_id is not None:
            path = MODULE_ISSUES.format(project_id=project_id, module_id=module_id)
            rows = await plane.list_all(path)
        else:
            rows = await plane.list_work_items(project_id)

    items = [WorkItem.model_validate(row) for row in rows]

    if state_id is not None:
        items = [item for item in items if item.state_id == state_id]
    if label_id is not None:
        items = [item for item in items if label_id in item.label_ids]
    if limit is not None and limit >= 0:
        items = items[:limit]
    return items


async def get_work_item(settings: Settings, consumer: ConsumerProfile, project_id: str, issue_id: str) -> WorkItem:
    settings.check_project(consumer, project_id)
    async with _client(settings, consumer) as plane:
        row = await plane.get_work_item(project_id, issue_id)
    return WorkItem.model_validate(row)


async def list_comments(
    settings: Settings, consumer: ConsumerProfile, project_id: str, issue_id: str
) -> list[dict[str, Any]]:
    settings.check_project(consumer, project_id)
    async with _client(settings, consumer) as plane:
        return await plane.list_comments(project_id, issue_id)


async def require_settable_state(
    settings: Settings, consumer: ConsumerProfile, project_id: str, state_id: str
) -> StateRef:
    """Look up a state and enforce the forbidden-group gate.

    Read, but owned by the security rules: the write path must not be able to
    reach the state gate without going through here.
    """
    states = await list_states(settings, consumer, project_id)
    for state in states:
        if state.id == state_id:
            if state.group in settings.plane_forbidden_state_groups:
                raise StateGroupForbidden(
                    f"state {state.name!r} is in group {state.group!r}, which this server refuses to set"
                )
            return state
    raise StateNotFound(f"no state {state_id!r} on project {project_id!r}")
