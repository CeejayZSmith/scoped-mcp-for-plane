"""Read-side service functions.

Each function takes the caller's token and returns plain data. They enforce
the project allowlist, and they filter *client-side* where Plane cannot: CE
silently ignores unknown query parameters and rejects `pql`/`filters`, so a
server-side filter would be a correctness trap (NOTES.md F5).
"""

from __future__ import annotations

from typing import Any, get_args

from pydantic import ValidationError

from app.config import Settings, Token
from app.plane.client import ARCHIVED_WORK_ITEMS, MODULE_ISSUES, PlaneClient
from app.plane.errors import PermissionDenied, StateNotFound
from app.plane.schemas import LabelRef, MemberRef, Module, Project, StateGroup, StateRef, WorkItem


def _client(settings: Settings, token: Token) -> PlaneClient:
    return PlaneClient(settings, api_key=settings.upstream_for(token).plane_key.get_secret_value())


async def list_projects(settings: Settings, token: Token) -> list[Project]:
    """Projects the token may see.

    A token with a wildcard project list sees everything its upstream key can
    see; otherwise the list is narrowed to the token's own allowlist.
    """
    settings.check_tool(token, "list_projects")
    async with _client(settings, token) as plane:
        rows = await plane.list_projects()
    projects = [Project.model_validate(row) for row in rows]
    if token.allows_any_project:
        return projects
    allowed = settings.projects_for(token)
    # Never reveal a project outside the allowlist, even if Plane would list it.
    return [project for project in projects if project.id in allowed]


async def list_modules(settings: Settings, token: Token, project_id: str) -> list[Module]:
    settings.check_tool(token, "list_modules", project_id)
    async with _client(settings, token) as plane:
        rows = await plane.list_modules(project_id)
    return [Module.model_validate(row) for row in rows]


async def list_states(settings: Settings, token: Token, project_id: str) -> list[StateRef]:
    settings.check_tool(token, "list_states", project_id)
    return await _project_states(settings, token, project_id)


async def _project_states(settings: Settings, token: Token, project_id: str) -> list[StateRef]:
    """Internal state checks need no permission to expose the state catalogue."""
    async with _client(settings, token) as plane:
        rows = await plane.list_states(project_id)
    return [StateRef.model_validate(row) for row in rows]


async def list_labels(settings: Settings, token: Token, project_id: str) -> list[LabelRef]:
    settings.check_tool(token, "list_labels", project_id)
    async with _client(settings, token) as plane:
        rows = await plane.list_labels(project_id)
    return [LabelRef.model_validate(row) for row in rows]


async def list_members(settings: Settings, token: Token, project_id: str) -> list[MemberRef]:
    """Project members, which is the set of valid assignees."""
    settings.check_tool(token, "list_members", project_id)
    async with _client(settings, token) as plane:
        rows = await plane.list_members(project_id)
    return [MemberRef.model_validate(row) for row in rows]


async def list_archived(settings: Settings, token: Token, project_id: str) -> list[WorkItem]:
    """Archived work items. CE archives only completed or cancelled items."""
    settings.check_tool(token, "list_archived_work_items", project_id)
    async with _client(settings, token) as plane:
        rows = await plane.list_all(ARCHIVED_WORK_ITEMS.format(project_id=project_id))
    return [WorkItem.model_validate(row) for row in rows]


async def list_work_items(
    settings: Settings,
    token: Token,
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
    settings.check_tool(token, "list_work_items", project_id)
    async with _client(settings, token) as plane:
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

        if module_id is not None:
            # The module's own list is the authoritative membership, so the
            # module is known without probing every other module.
            name = await _module_name(plane, project_id, module_id)
            items = [item.with_modules([{"id": module_id, "name": name}]) for item in items]
        else:
            membership = await module_membership(plane, project_id)
            items = [item.with_modules(membership.get(item.id, [])) for item in items]

    if limit is not None and limit >= 0:
        items = items[:limit]
    return items


async def _module_name(plane: PlaneClient, project_id: str, module_id: str) -> str:
    for module in await plane.list_modules(project_id):
        if module["id"] == module_id:
            return str(module.get("name", ""))
    return ""


async def module_membership(plane: PlaneClient, project_id: str) -> dict[str, list[dict[str, str]]]:
    """Work item id → the modules it is in, across the whole project.

    Plane does not return a work item's modules on the issue. Membership lives
    in each module's own relation, so it is read there (NOTES.md F10).
    """
    by_item: dict[str, list[dict[str, str]]] = {}
    for module in await plane.list_modules(project_id):
        ref = {"id": module["id"], "name": str(module.get("name", ""))}
        for issue_id in await plane.list_module_work_item_ids(project_id, module["id"]):
            by_item.setdefault(issue_id, []).append(ref)
    return by_item


async def get_work_item(settings: Settings, token: Token, project_id: str, issue_id: str) -> WorkItem:
    settings.check_tool(token, "get_work_item", project_id)
    async with _client(settings, token) as plane:
        row = await plane.get_work_item(project_id, issue_id)
        item = WorkItem.model_validate(row)
        membership = await module_membership(plane, project_id)
    return item.with_modules(membership.get(issue_id, []))


async def list_comments(settings: Settings, token: Token, project_id: str, issue_id: str) -> list[dict[str, Any]]:
    settings.check_tool(token, "list_comments", project_id)
    async with _client(settings, token) as plane:
        return await plane.list_comments(project_id, issue_id)


async def require_settable_state(settings: Settings, token: Token, project_id: str, state_id: str) -> StateRef:
    """Look up a state and enforce the upstream's state allowlist.

    Read, but owned by the security rules: the write path must not be able to
    reach the state gate without going through here.

    Two independent gates, unchanged in spirit from the group denylist they
    replace:

    1. the state's *name* must be in the upstream's `states` list (`"*"` allows
       any), which is the operator's gate;
    2. a `completed`-group state also needs `state:set-completed` on the token,
       which is the capability gate.

    State names are per project in Plane, and startup cannot know them, so a
    name the allowlist does not cover is refused here with the allowed list in
    the message.
    """
    settings.check_project(token, project_id)
    try:
        states = await _project_states(settings, token, project_id)
    except ValidationError:
        raise PermissionDenied("cannot verify state metadata returned by Plane") from None
    matches = [state for state in states if state.id == state_id]
    if not matches:
        raise StateNotFound(f"no state {state_id!r} on project {project_id!r}")
    state = matches[0]
    if len(matches) != 1 or not state.name.strip() or state.group not in get_args(StateGroup):
        raise PermissionDenied(f"cannot verify a unique state name and group for {state_id!r}")
    settings.check_state(settings.upstream_for(token), state.name)
    if state.group == "completed" and not token.can("state:set-completed"):
        raise PermissionDenied(f"state {state.name!r} completes work; this token does not hold 'state:set-completed'")
    return state
