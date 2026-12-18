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
from app.plane.client import PlaneClient
from app.plane.errors import PermissionDenied, PlaneUpstreamError, StateNotFound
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
    """Archived work items where the deployment exposes the archive route."""
    settings.check_tool(token, "list_archived_work_items", project_id)
    async with _client(settings, token) as plane:
        rows = await plane.list_archived_work_items(project_id)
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

    Paging stops after `limit` items pass the filters. Only those items are
    enriched with membership.
    """
    settings.check_tool(token, "list_work_items", project_id)
    if limit == 0:
        return []
    items = []
    async with _client(settings, token) as plane:
        if module_id is not None:
            rows = plane.iter_module_work_items(project_id, module_id)
        else:
            rows = plane.iter_work_items(project_id)

        async for row in rows:
            item = WorkItem.model_validate(row)
            if state_id is not None and item.state_id != state_id:
                continue
            if label_id is not None and label_id not in item.label_ids:
                continue
            items.append(item)
            if limit is not None and len(items) == limit:
                break

        if not items:
            return []
        if module_id is not None:
            # The module's own list is the authoritative membership, so the
            # module is known without probing every other module.
            name = await _module_name(plane, project_id, module_id)
            return [item.with_modules([{"id": module_id, "name": name}]) for item in items]
        membership = await module_membership(plane, project_id, wanted={item.id for item in items})
        return [item.with_modules(membership.get(item.id, [])) for item in items]


async def _module_name(plane: PlaneClient, project_id: str, module_id: str) -> str:
    try:
        module = await plane.get_module(project_id, module_id)
    except PlaneUpstreamError as exc:
        if exc.status_code not in (404, 405):
            raise
    else:
        return str(module.get("name", ""))

    for module in await plane.list_modules(project_id):
        if module["id"] == module_id:
            return str(module.get("name", ""))
    return ""


async def module_membership(
    plane: PlaneClient, project_id: str, *, wanted: set[str] | None = None
) -> dict[str, list[dict[str, str]]]:
    """Work item ID → modules, optionally restricted to the requested items.

    Plane does not return a work item's modules on the issue. Membership lives
    in each module's own relation, so it is read there (NOTES.md F10).
    """
    by_item: dict[str, list[dict[str, str]]] = {}
    for module in await plane.list_modules(project_id):
        ref = {"id": module["id"], "name": str(module.get("name", ""))}
        for issue_id in await plane.list_module_work_item_ids(project_id, module["id"], wanted=wanted):
            by_item.setdefault(issue_id, []).append(ref)
    return by_item


async def get_work_item(settings: Settings, token: Token, project_id: str, issue_id: str) -> WorkItem:
    settings.check_tool(token, "get_work_item", project_id)
    async with _client(settings, token) as plane:
        row = await plane.get_work_item(project_id, issue_id)
        item = WorkItem.model_validate(row)
        membership = await module_membership(plane, project_id, wanted={issue_id})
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
