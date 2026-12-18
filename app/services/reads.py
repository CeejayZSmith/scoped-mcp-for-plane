"""Read-side service functions.

The services enforce the caller's project scope. State and label filters are
applied locally because Plane CE can ignore unknown query parameters, returning
work items that do not match the requested filters.
"""

from __future__ import annotations

from typing import get_args

from pydantic import ValidationError

from app.config import Settings, Token
from app.permissions import check_state_change
from app.plane.client import PlaneClient
from app.plane.errors import PermissionDenied, PlaneUpstreamError, StateNotFound
from app.plane.schemas import LabelRef, MemberRef, Module, ModuleRef, Project, StateGroup, StateRef, WorkItem
from app.services.upstream import client_for_token


async def list_projects(settings: Settings, token: Token) -> list[Project]:
    """Projects the token may see.

    A token with a wildcard project list sees everything its upstream key can
    see; otherwise the list is narrowed to the token's own allowlist.
    """
    settings.check_tool(token, "list_projects")
    async with client_for_token(settings, token) as plane:
        rows = await plane.list_projects()
    projects = [Project.model_validate(row) for row in rows]
    if token.allows_any_project:
        return projects
    allowed = settings.projects_for(token)
    # Never reveal a project outside the allowlist, even if Plane would list it.
    return [project for project in projects if project.id in allowed]


async def list_modules(settings: Settings, token: Token, project_id: str) -> list[Module]:
    settings.check_tool(token, "list_modules", project_id)
    async with client_for_token(settings, token) as plane:
        return await plane.list_modules(project_id)


async def list_states(settings: Settings, token: Token, project_id: str) -> list[StateRef]:
    settings.check_tool(token, "list_states", project_id)
    return await _project_states(settings, token, project_id)


async def _project_states(
    settings: Settings, token: Token, project_id: str, *, deduplicate: bool = True
) -> list[StateRef]:
    """Fetch state metadata for discovery or write preflight.

    The public list tool requires `state:list`. Write preflight checks project
    scope and uses the metadata internally without requiring that permission.
    """
    async with client_for_token(settings, token) as plane:
        rows = await plane.list_states(project_id, deduplicate=deduplicate)
    return [StateRef.model_validate(row) for row in rows]


async def list_labels(settings: Settings, token: Token, project_id: str) -> list[LabelRef]:
    settings.check_tool(token, "list_labels", project_id)
    async with client_for_token(settings, token) as plane:
        rows = await plane.list_labels(project_id)
    return [LabelRef.model_validate(row) for row in rows]


async def list_members(settings: Settings, token: Token, project_id: str) -> list[MemberRef]:
    """Project members, which is the set of valid assignees."""
    settings.check_tool(token, "list_members", project_id)
    async with client_for_token(settings, token) as plane:
        rows = await plane.list_members(project_id)
    return [MemberRef.model_validate(row) for row in rows]


async def list_archived(settings: Settings, token: Token, project_id: str) -> list[WorkItem]:
    """Archived work items where the deployment exposes the archive route."""
    settings.check_tool(token, "list_archived_work_items", project_id)
    async with client_for_token(settings, token) as plane:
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
    async with client_for_token(settings, token) as plane:
        if module_id is not None:
            candidates = plane.iter_module_work_items(project_id, module_id)
        else:
            candidates = (WorkItem.model_validate(row) async for row in plane.iter_work_items(project_id))

        async for item in candidates:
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
            module = ModuleRef(id=module_id, name=await _module_name(plane, project_id, module_id))
            return [item.with_modules([module]) for item in items]
        membership = await module_membership(plane, project_id, wanted={item.id for item in items})
        return [item.with_modules(membership.get(item.id, [])) for item in items]


async def _module_name(plane: PlaneClient, project_id: str, module_id: str) -> str:
    try:
        module = await plane.get_module(project_id, module_id)
    except PlaneUpstreamError as exc:
        if exc.status_code not in (404, 405):
            raise
    else:
        return module.name

    for module in await plane.list_modules(project_id):
        if module.id == module_id:
            return module.name
    return ""


async def module_membership(
    plane: PlaneClient, project_id: str, *, wanted: set[str] | None = None
) -> dict[str, list[ModuleRef]]:
    """Work item ID → modules, optionally restricted to the requested items.

    Read the membership from each module's relation endpoint, which supplies
    the links that the work-item endpoint omits.
    """
    by_item: dict[str, list[ModuleRef]] = {}
    for module in await plane.list_modules(project_id):
        ref = ModuleRef(id=module.id, name=module.name)
        for issue_id in await plane.list_module_work_item_ids(project_id, module.id, wanted=wanted):
            by_item.setdefault(issue_id, []).append(ref)
    return by_item


async def get_work_item(settings: Settings, token: Token, project_id: str, issue_id: str) -> WorkItem:
    settings.check_tool(token, "get_work_item", project_id)
    async with client_for_token(settings, token) as plane:
        item = await plane.get_work_item(project_id, issue_id)
        membership = await module_membership(plane, project_id, wanted={issue_id})
    return item.with_modules(membership.get(issue_id, []))


async def list_comments(settings: Settings, token: Token, project_id: str, issue_id: str) -> list[dict[str, object]]:
    settings.check_tool(token, "list_comments", project_id)
    async with client_for_token(settings, token) as plane:
        return await plane.list_comments(project_id, issue_id)


async def require_settable_state(settings: Settings, token: Token, project_id: str, state_id: str) -> StateRef:
    """Verify the target state in Plane and apply the state-change policy."""
    settings.check_project(token, project_id)
    try:
        # Authorization needs to see ambiguous IDs even if normal lists hide repeats.
        states = await _project_states(settings, token, project_id, deduplicate=False)
    except ValidationError:
        raise PermissionDenied("cannot verify state metadata returned by Plane") from None
    matches = [state for state in states if state.id == state_id]
    if not matches:
        raise StateNotFound(f"no state {state_id!r} on project {project_id!r}")
    state = matches[0]
    if len(matches) != 1 or not state.name.strip() or state.group not in get_args(StateGroup):
        raise PermissionDenied(f"cannot verify a unique state name and group for {state_id!r}")
    check_state_change(settings.upstream_for(token).states, token.effective_permissions, state.name, state.group)
    return state
