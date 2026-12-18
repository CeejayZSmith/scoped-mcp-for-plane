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

from asyncio import Lock
from contextlib import nullcontext
from typing import Any
from weakref import WeakValueDictionary

from app.config import Settings, Token
from app.permissions import FIELD_PERMISSIONS
from app.plane.client import PlaneClient
from app.plane.errors import (
    DeleteNotConfirmed,
    ModuleNotApplied,
    ModuleNotFound,
    NothingToUpdate,
    PermissionDenied,
    PlaneError,
    PlaneNotFound,
    PlaneWriteUnconfirmed,
    WorkItemFieldsNotApplied,
    WriteVerificationFailed,
)
from app.plane.schemas import CreateComment, CreateWorkItem, UpdateWorkItem, WorkItem
from app.services import reads

# Two moves through this process must not remove one another's destinations.
# Keep a lock only while a caller holds or awaits it.
_move_locks: WeakValueDictionary[tuple[str, str], Lock] = WeakValueDictionary()


def _check_fields(token: Token, body: CreateWorkItem | UpdateWorkItem, module_id: str | None) -> None:
    """Check all supplied fields, including empty lists, before any lookup."""
    supplied = {
        "state_id": body.state_id,
        "priority": body.priority,
        "label_ids": body.labels,
        "module_id": module_id,
        "assignee_ids": body.assignees,
    }
    for field, permission in FIELD_PERMISSIONS.items():
        if supplied[field] is not None and not token.can(permission):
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
    settings.check_tool(token, "create_work_item", project_id)
    _check_fields(token, body, module_id)
    if body.state_id is not None:
        # Raises StateNotInAllowlist / StateNotFound before anything is sent.
        await reads.require_settable_state(settings, token, project_id, body.state_id)
    async with _client(settings, token) as plane:
        if module_id is not None:
            # Prove the module exists *before* creating, so a typo cannot leave
            # an orphan work item behind (NOTES.md F10).
            await _require_module_exists(plane, project_id, module_id)
        item = WorkItem.model_validate(await plane.create_work_item(project_id, body.payload()))
        context = f"Work item {item.id} was created."
        if module_id is not None or any(value is not None for value in (body.state_id, body.labels, body.assignees)):
            item = await _read_written_item(plane, project_id, item.id, context)
        context = _confirm_fields(item, body, context)
        if module_id is not None:
            try:
                await plane.add_work_item_to_module(project_id, module_id, item.id)
            except PlaneWriteUnconfirmed as exc:
                raise WriteVerificationFailed(f"{context} Module assignment to {module_id}: {exc}") from exc
            except PlaneError as exc:
                recovery = await _recover_create(plane, token, project_id, item.id)
                raise ModuleNotApplied(f"{context} Module assignment to {module_id} failed: {exc}. {recovery}") from exc
            modules = await _read_membership(plane, project_id, item.id, context)
            _require_module_applied(modules, module_id, context)
            item = item.with_modules(list(modules.values()))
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
    settings.check_tool(token, "update_work_item", project_id)
    _check_fields(token, body, module_id)
    if body.state_id is not None:
        await reads.require_settable_state(settings, token, project_id, body.state_id)
    payload = body.payload()
    if not payload and module_id is None:
        raise NothingToUpdate("nothing to update: supply at least one field")
    move_lock = _move_locks.setdefault((project_id, issue_id), Lock()) if module_id is not None else nullcontext()
    async with move_lock, _client(settings, token) as plane:
        if module_id is not None:
            await _require_module_exists(plane, project_id, module_id)
        if payload:
            try:
                await plane.update_work_item(project_id, issue_id, payload)
            except PlaneWriteUnconfirmed as exc:
                raise WriteVerificationFailed(f"Update to work item {issue_id}: {exc}") from exc
            context = f"Plane accepted the field update to work item {issue_id}."
            item = await _read_written_item(plane, project_id, issue_id, context)
            context = _confirm_fields(item, body, context)
            modules = await _read_membership(plane, project_id, issue_id, context)
        else:
            item = WorkItem.model_validate(await plane.get_work_item(project_id, issue_id))
            context = f"Work item {issue_id}."
            modules = await _membership(plane, project_id, issue_id)
        if module_id is not None:
            modules = await _move_module(plane, project_id, issue_id, modules, module_id, context)
        return item.with_modules(list(modules.values()))


async def _read_written_item(plane: PlaneClient, project_id: str, issue_id: str, context: str) -> WorkItem:
    try:
        row = await plane.get_work_item(project_id, issue_id)
    except PlaneError as exc:
        raise WriteVerificationFailed(
            f"{context} Item verification failed: {exc}. Check Plane before retrying."
        ) from exc
    if row["id"] != issue_id:
        raise WriteVerificationFailed(f"{context} Read-back returned a different item. Check Plane before retrying.")
    return WorkItem.model_validate(row)


def _confirm_fields(item: WorkItem, body: CreateWorkItem | UpdateWorkItem, context: str) -> str:
    confirmed = []
    missing = []
    mismatches = []
    for field, wanted, actual in (
        ("state", body.state_id, item.state_id),
        ("labels", sorted(set(body.labels)) if body.labels is not None else None, sorted(set(item.label_ids))),
        (
            "assignees",
            sorted(set(body.assignees)) if body.assignees is not None else None,
            sorted(set(item.assignee_ids)),
        ),
    ):
        if wanted is None:
            continue
        if field not in item.model_fields_set:
            missing.append(field)
        elif actual != wanted:
            mismatches.append(f"{field}: stored {actual!r}, requested {wanted!r}")
        else:
            confirmed.append(f"{field}={actual!r}")
    for field in ("name", "description_html", "priority"):
        wanted = getattr(body, field)
        if wanted is not None and field in item.model_fields_set and getattr(item, field) == wanted:
            confirmed.append(field)
    if confirmed:
        context += f" Confirmed fields: {', '.join(confirmed)}."
    if mismatches:
        context += f" Requested fields not applied: {'; '.join(mismatches)}."
    if missing:
        raise WriteVerificationFailed(
            f"{context} Verification failed: read-back omitted {', '.join(missing)}. Check Plane before retrying."
        )
    if mismatches:
        raise WorkItemFieldsNotApplied(context)
    return context


async def _require_module_exists(plane: PlaneClient, project_id: str, module_id: str) -> None:
    """Refuse a module id the project does not have, before any write."""
    for module in await plane.list_modules(project_id):
        if module["id"] == module_id:
            return
    raise ModuleNotFound(f"no module {module_id!r} on project {project_id!r}")


async def _recover_create(plane: PlaneClient, token: Token, project_id: str, issue_id: str) -> str:
    """Clean up only after a definite assignment rejection, with the caller's delete grant."""
    if not token.can("work_item:delete"):
        return "Item retained: cleanup requires 'work_item:delete'. Reconcile the existing item before retrying."
    try:
        await _delete_and_confirm(plane, project_id, issue_id)
    except PlaneError as exc:
        return f"Cleanup failed: {exc}. Check the item in Plane before retrying."
    return "Cleanup confirmed: the item is no longer readable."


async def _membership(plane: PlaneClient, project_id: str, issue_id: str) -> dict[str, dict[str, str]]:
    membership = await reads.module_membership(plane, project_id)
    # Pagination can repeat relation rows. Only one mutation is needed per module.
    return {module["id"]: module for module in membership.get(issue_id, [])}


async def _read_membership(
    plane: PlaneClient, project_id: str, issue_id: str, context: str
) -> dict[str, dict[str, str]]:
    try:
        return await _membership(plane, project_id, issue_id)
    except PlaneError as exc:
        raise WriteVerificationFailed(
            f"{context} Module membership verification failed: {exc}. Check Plane before retrying."
        ) from exc


async def _move_module(
    plane: PlaneClient,
    project_id: str,
    issue_id: str,
    modules: dict[str, dict[str, str]],
    target: str,
    context: str,
) -> dict[str, dict[str, str]]:
    obsolete = modules.keys() - {target}
    if target not in modules:
        before = f"{context} Last confirmed modules: {sorted(modules)!r}. No removals attempted."
        try:
            await plane.add_work_item_to_module(project_id, target, issue_id)
        except PlaneWriteUnconfirmed as exc:
            raise WriteVerificationFailed(f"{before} Assignment to {target}: {exc}") from exc
        except PlaneError as exc:
            raise ModuleNotApplied(f"{before} Assignment to {target} failed: {exc}") from exc
        modules = await _read_membership(plane, project_id, issue_id, f"{before} Requested module: {target}.")
        if target not in modules:
            raise ModuleNotApplied(
                f"{before} Stored modules: {sorted(modules)!r}; destination {target} was not applied."
            )

    # Never remove relationships that appeared after the move began.
    obsolete &= modules.keys()
    if obsolete:
        context += f" Confirmed modules before removals: {sorted(modules)!r}."
        accepted: list[str] = []
        for module_id in sorted(obsolete):
            try:
                await plane.remove_work_item_from_module(project_id, module_id, issue_id)
            except PlaneError as exc:
                failure = (
                    f"{context} Removal from module {module_id} failed: {exc}. "
                    f"Plane accepted removals from {accepted!r}."
                )
                actual = await _read_membership(plane, project_id, issue_id, failure)
                # A response can be lost after the removal takes effect.
                if actual.keys() == {target}:
                    return actual
                raise ModuleNotApplied(
                    f"{failure} Stored modules: {sorted(actual)!r}; requested: {[target]!r}."
                ) from exc
            accepted.append(module_id)
        modules = await _read_membership(
            plane, project_id, issue_id, f"{context} Plane accepted removals from {accepted!r}."
        )
    _require_module_applied(modules, target, context)
    return modules


def _require_module_applied(modules: dict[str, dict[str, str]], requested: str, context: str) -> None:
    if modules.keys() != {requested}:
        raise ModuleNotApplied(f"{context} Stored modules: {sorted(modules)!r}; requested: {[requested]!r}.")


async def create_comment(
    settings: Settings, token: Token, project_id: str, issue_id: str, body: CreateComment
) -> dict[str, Any]:
    settings.check_tool(token, "create_comment", project_id)
    async with _client(settings, token) as plane:
        return await plane.create_comment(project_id, issue_id, body.model_dump())


async def archive_work_item(settings: Settings, token: Token, project_id: str, issue_id: str) -> WorkItem:
    settings.check_tool(token, "archive_work_item", project_id)
    async with _client(settings, token) as plane:
        row = await plane.archive_work_item(project_id, issue_id)
    return WorkItem.model_validate(row)


async def restore_archived_work_item(settings: Settings, token: Token, project_id: str, issue_id: str) -> WorkItem:
    settings.check_tool(token, "restore_archived_work_item", project_id)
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
    settings.check_tool(token, "delete_work_item", project_id)
    async with _client(settings, token) as plane:
        await _delete_and_confirm(plane, project_id, issue_id)


async def _delete_and_confirm(plane: PlaneClient, project_id: str, issue_id: str) -> None:
    context = f"Plane accepted the delete of {issue_id}"
    try:
        await plane.delete_work_item(project_id, issue_id)
    except PlaneWriteUnconfirmed as exc:
        context = f"Delete of {issue_id} was unconfirmed: {exc}"
    try:
        await plane.get_work_item(project_id, issue_id)
    except PlaneNotFound:
        return
    except PlaneError as exc:
        raise WriteVerificationFailed(
            f"{context}. Delete verification failed: {exc}. Check Plane before retrying."
        ) from exc
    raise DeleteNotConfirmed(f"{context}. Read-back confirms the work item is still readable.")
