"""Permission policy shared by configuration, discovery and service guards."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal, get_args

from app.plane.errors import PermissionDenied, ProjectNotAllowed, StateNotInAllowlist

WILDCARD = "*"

ReadPermission = Literal[
    "project:list",
    "module:list",
    "state:list",
    "label:list",
    "member:list",
    "work_item:list",
    "work_item:get",
    "comment:list",
    "archived:list",
]
WritePermission = Literal[
    "comment:create",
    "work_item:create",
    "work_item:update",
    "work_item:update:state",
    "state:set-completed",
    "work_item:update:priority",
    "work_item:update:labels",
    "work_item:update:module",
    "work_item:assign",
    "work_item:delete",
    "work_item:archive",
    "work_item:restore",
]
Permission = Literal[ReadPermission, WritePermission]
GrantName = Literal["observer", "commenter", "planner", "developer", "reviewer", "maintainer"]

READ_PERMISSIONS: frozenset[str] = frozenset(get_args(ReadPermission))
PERMISSIONS: frozenset[str] = frozenset(get_args(Permission))

TOOL_PERMISSIONS: Mapping[str, Permission] = MappingProxyType(
    {
        "list_projects": "project:list",
        "list_modules": "module:list",
        "list_states": "state:list",
        "list_labels": "label:list",
        "list_members": "member:list",
        "list_work_items": "work_item:list",
        "list_archived_work_items": "archived:list",
        "get_work_item": "work_item:get",
        "list_comments": "comment:list",
        "create_work_item": "work_item:create",
        "update_work_item": "work_item:update",
        "create_comment": "comment:create",
        "archive_work_item": "work_item:archive",
        "restore_archived_work_item": "work_item:restore",
        "delete_work_item": "work_item:delete",
    }
)

# Field capabilities apply on either operation, but confer neither base right.
FIELD_PERMISSIONS: Mapping[str, Permission] = MappingProxyType(
    {
        "state_id": "work_item:update:state",
        "priority": "work_item:update:priority",
        "label_ids": "work_item:update:labels",
        "module_id": "work_item:update:module",
        "assignee_ids": "work_item:assign",
    }
)
_BASE_WRITES = frozenset({"work_item:create", "work_item:update"})
_DEPENDS = {
    **dict.fromkeys(FIELD_PERMISSIONS.values(), _BASE_WRITES),
    "state:set-completed": frozenset({"work_item:update:state"}),
}

_COMMENTER = READ_PERMISSIONS | {"comment:create"}
_PLANNER = _COMMENTER | {"work_item:create", "work_item:assign"}
_EDITOR = frozenset(
    {
        "work_item:update",
        "work_item:update:state",
        "work_item:update:priority",
        "work_item:update:labels",
        "work_item:update:module",
    }
)
GRANTS: Mapping[GrantName, frozenset[str]] = MappingProxyType(
    {
        "observer": READ_PERMISSIONS,
        "commenter": _COMMENTER,
        "planner": _PLANNER,
        "developer": _PLANNER | _EDITOR,
        "reviewer": _COMMENTER | _EDITOR | {"state:set-completed", "work_item:archive"},
        "maintainer": PERMISSIONS,
    }
)


def current_permission(value: object) -> object:
    """Reject retired spellings with a migration hint before Literal validation."""
    if value in ("workitem:archive", "workitem:restore"):
        raise ValueError(f"replace {value!r} with {str(value).replace('workitem:', 'work_item:')!r} in permissions")
    return value


def check_permissions(owner: str, permissions: frozenset[str]) -> None:
    if not permissions:
        raise ValueError(f"{owner} has an empty permission list")
    for permission, needed in _DEPENDS.items():
        if permission in permissions and not needed.intersection(permissions):
            raise ValueError(f"{owner} has {permission!r} without {' or '.join(sorted(repr(item) for item in needed))}")


def allows_value(allowlist: tuple[str, ...], value: str) -> bool:
    return WILDCARD in allowlist or value in allowlist


def check_project(projects: tuple[str, ...], project_id: str) -> None:
    # A wildcard defers to the upstream Plane key's own project access.
    if not allows_value(projects, project_id):
        raise ProjectNotAllowed(f"project {project_id!r} is not in the allowlist for this token")


def check_can(owner: str, permissions: frozenset[str], permission: str) -> None:
    if permission not in permissions:
        raise PermissionDenied(f"token {owner!r} does not hold {permission!r}")


def may_use_tool(permissions: frozenset[str], tool: str) -> bool:
    # An unmapped tool is never exposed, even if the SDK registered it.
    permission = TOOL_PERMISSIONS.get(tool)
    return permission is not None and permission in permissions


def check_tool(
    owner: str, permissions: frozenset[str], projects: tuple[str, ...], tool: str, project_id: str | None
) -> None:
    check_can(owner, permissions, TOOL_PERMISSIONS[tool])
    if project_id is not None:
        check_project(projects, project_id)


def check_fields(permissions: frozenset[str], supplied: Mapping[str, object]) -> None:
    """An empty collection is a supplied field; None means no change requested."""
    for field, permission in FIELD_PERMISSIONS.items():
        if supplied[field] is not None and permission not in permissions:
            raise PermissionDenied(f"this token may not set {field!r}; it needs {permission!r}")


def check_state(states: tuple[str, ...], name: str) -> None:
    if not allows_value(states, name):
        allowed = ", ".join(states)
        raise StateNotInAllowlist(
            f"state {name!r} is not in the allowlist for this upstream (allowed: {allowed}). "
            "If the state exists under another name on this project, adjust the upstream's 'states'."
        )


def check_state_change(states: tuple[str, ...], permissions: frozenset[str], name: str, group: str) -> None:
    """Apply both completion gates to state metadata verified by the service."""
    check_state(states, name)
    if group == "completed" and "state:set-completed" not in permissions:
        raise PermissionDenied(f"state {name!r} completes work; this token does not hold 'state:set-completed'")
