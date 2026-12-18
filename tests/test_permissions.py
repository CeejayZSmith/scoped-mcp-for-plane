"""Permission surface tests.

Local denials make no requests. State checks can read metadata but never mutate
an item when either gate fails.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
import pytest
from conftest import (
    ISSUE,
    ISSUES_PATH,
    ITEM_PATH,
    MEMBER,
    MODULE,
    OTHER_PROJECT,
    PROJECT,
    STATE_DONE,
    STATE_TODO,
    MockPlane,
    mutations,
    registered_server,
    settings,
    upstream,
)
from mcp_http import sdk_call as call_as
from mcp_http import sdk_tools

from app.config import GRANTS, Settings, Token
from app.mcp.server import GuardedServer
from app.plane.errors import PermissionDenied, ProjectNotAllowed
from app.plane.schemas import WorkItem
from app.services import reads, writes


class Recorder:
    """A Plane that answers every call with a minimal success and records it."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.item: dict[str, Any] = {"id": ISSUE, "name": "x"}
        self.deleted = False
        self.states: list[dict[str, Any]] = [
            {"id": STATE_TODO, "name": "Todo", "group": "unstarted"},
            {"id": STATE_DONE, "name": "Done", "group": "completed"},
        ]
        self.next_states: list[dict[str, Any]] | None = None

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path.endswith("/states/"):
            if self.next_states is not None:
                if request.url.params.get("cursor") == "100:1:0":
                    return httpx2.Response(200, json={"results": self.next_states})
                return httpx2.Response(
                    200, json={"results": self.states, "next_cursor": "100:1:0", "next_page_results": True}
                )
            return httpx2.Response(200, json={"results": self.states})
        if path == f"{ITEM_PATH}archive/" and request.method in {"DELETE", "POST"}:
            self.item["archived_at"] = "2026-12-10" if request.method == "POST" else None
            return httpx2.Response(204)
        if path == ITEM_PATH and request.method == "DELETE":
            self.deleted = True
            return httpx2.Response(204)
        if path == ITEM_PATH and self.deleted:
            return httpx2.Response(404)
        if path.endswith("/archived-issues/") or path.endswith("/members/"):
            return httpx2.Response(200, json={"results": [], "next_page_results": False})
        if request.method in ("POST", "PATCH"):
            sent = json.loads(request.content) if request.content else {}
            state = sent.pop("state_id", None)
            if state is not None:
                sent["state"] = {
                    "id": state,
                    "name": "state",
                    "group": "completed" if state == STATE_DONE else "unstarted",
                }
            self.item.update(sent)
        if request.method in ("POST", "PATCH") or path.endswith(f"/issues/{ISSUE}/"):
            return httpx2.Response(200, json=self.item)
        return httpx2.Response(200, json={"results": [], "next_page_results": False})


@pytest.fixture
def plane(mock_plane: MockPlane) -> Recorder:
    recorder = Recorder()
    mock_plane(recorder.handle, recorder.requests)
    return recorder


@pytest.fixture
def server() -> GuardedServer:
    # The default upstream only allows the open states; the `review` upstream
    # allows any, which is how an operator opens completion to a specific token.
    return registered_server(reviewable_settings())


def reviewable_settings() -> Settings:
    return settings(
        upstreams={"default": upstream(["Backlog", "Todo", "In Progress"]), "review": upstream(["*"])},
        tokens={
            "tok_maintainer_" + "a" * 32: {"name": "m", "grant": "maintainer", "projects": [PROJECT]},
        },
    )


def token(**fields: Any) -> Token:
    base: dict[str, Any] = {"name": "test", "projects": [PROJECT]}
    base.update(fields)
    return Token.model_validate(base)


async def names_for(server: GuardedServer, who: Token) -> set[str]:
    return set(await sdk_tools(server, who))


# Independent expectations: changing the production mappings must not change
# what these tests expect a client to see or be allowed to call.
PROJECT_READS = {
    "list_modules": {},
    "list_states": {},
    "list_labels": {},
    "list_members": {},
    "list_work_items": {},
    "list_archived_work_items": {},
    "get_work_item": {"issue_id": ISSUE},
    "list_comments": {"issue_id": ISSUE},
}
WRITES = {
    "create_comment": {"issue_id": ISSUE, "comment_html": "note"},
    "create_work_item": {"name": "new"},
    "update_work_item": {"issue_id": ISSUE, "name": "changed"},
    "archive_work_item": {"issue_id": ISSUE},
    "restore_archived_work_item": {"issue_id": ISSUE},
    "delete_work_item": {"issue_id": ISSUE},
}
TOOL_RIGHTS = {
    "list_projects": "project:list",
    "list_modules": "module:list",
    "list_states": "state:list",
    "list_labels": "label:list",
    "list_members": "member:list",
    "list_work_items": "work_item:list",
    "list_archived_work_items": "archived:list",
    "get_work_item": "work_item:get",
    "list_comments": "comment:list",
    "create_comment": "comment:create",
    "create_work_item": "work_item:create",
    "update_work_item": "work_item:update",
    "archive_work_item": "work_item:archive",
    "restore_archived_work_item": "work_item:restore",
    "delete_work_item": "work_item:delete",
}
TOOL_MUTATIONS = {
    "create_comment": ("POST", f"{ITEM_PATH}comments/"),
    "create_work_item": ("POST", ISSUES_PATH),
    "update_work_item": ("PATCH", ITEM_PATH),
    "archive_work_item": ("POST", f"{ITEM_PATH}archive/"),
    "restore_archived_work_item": ("DELETE", f"{ITEM_PATH}archive/"),
    "delete_work_item": ("DELETE", ITEM_PATH),
}
GRANT_WRITES = {
    "observer": set(),
    "commenter": {"create_comment"},
    "planner": {"create_comment", "create_work_item"},
    "developer": {"create_comment", "create_work_item", "update_work_item"},
    "reviewer": {"create_comment", "update_work_item", "archive_work_item"},
    "maintainer": set(WRITES),
}


@pytest.mark.parametrize(("tool", "permission"), TOOL_RIGHTS.items())
async def test_every_tool_uses_only_its_expected_upstream_mutation(
    server: GuardedServer, plane: Recorder, tool: str, permission: str
) -> None:
    who = token(permissions=[permission])
    assert await names_for(server, who) == {tool}
    arguments = {} if tool == "list_projects" else {"project_id": PROJECT, **(PROJECT_READS | WRITES)[tool]}
    result = await call_as(server, who, tool, arguments)
    assert not result.is_error, result.content
    expected = [TOOL_MUTATIONS[tool]] if tool in TOOL_MUTATIONS else []
    assert mutations(plane.requests) == expected


@pytest.mark.parametrize(("grant", "allowed"), GRANT_WRITES.items())
async def test_each_grant_limits_discovery_and_direct_calls(
    server: GuardedServer, plane: Recorder, grant: str, allowed: set[str]
) -> None:
    who = token(grant=grant)
    assert await names_for(server, who) == {"list_projects", *PROJECT_READS, *allowed}
    for tool in WRITES.keys() - allowed:
        result = await call_as(server, who, tool, {"project_id": PROJECT, **WRITES[tool]})
        assert result.is_error and "not available" in result.content[0].text, tool
    assert plane.requests == []


@pytest.mark.parametrize(("tool", "arguments"), (PROJECT_READS | WRITES).items())
async def test_each_project_tool_stops_at_the_project_boundary(
    server: GuardedServer, plane: Recorder, tool: str, arguments: dict[str, str]
) -> None:
    result = await call_as(server, token(grant="maintainer"), tool, {"project_id": OTHER_PROJECT, **arguments})
    assert result.is_error and "allowlist" in result.content[0].text
    assert plane.requests == []


@pytest.mark.parametrize(
    ("tool", "field", "value", "detail"),
    [
        ("list_modules", "project_id", "../projects", "expected a UUID"),
        ("get_work_item", "issue_id", 42, "valid string"),
        ("list_work_items", "limit", "2", "valid integer"),
        ("list_work_items", "state_id", "Todo", "expected a UUID"),
        ("list_work_items", "label_id", "bug", "expected a UUID"),
        ("update_work_item", "module_id", "roadmap", "expected a UUID"),
        ("update_work_item", "assignee_ids", ["Alice"], "expected a UUID"),
        ("update_work_item", "label_ids", ["bug"], "expected a UUID"),
        ("update_work_item", "priority", "critical", "urgent"),
        ("update_work_item", "lables", [], "Unknown arguments"),
        ("create_work_item", "name", " \t", "pattern"),
        ("create_comment", "comment_html", "", "at least 1 character"),
    ],
)
async def test_invalid_arguments_report_the_field_without_reaching_plane(
    server: GuardedServer, plane: Recorder, tool: str, field: str, value: Any, detail: str
) -> None:
    defaults = (PROJECT_READS | WRITES)[tool]
    result = await call_as(server, token(grant="maintainer"), tool, {"project_id": PROJECT, **defaults, field: value})
    text = result.content[0].text
    assert result.is_error and field in text and detail in text
    assert plane.requests == []


async def test_normalized_ids_and_empty_collections_reach_plane(server: GuardedServer, plane: Recorder) -> None:
    project = OTHER_PROJECT
    who = token(grant="maintainer", projects=[project])
    result = await call_as(
        server,
        who,
        "update_work_item",
        {
            "project_id": project.upper(),
            "issue_id": ISSUE,
            "state_id": None,
            "label_ids": [],
            "assignee_ids": [],
            "priority": "none",
        },
    )
    assert not result.is_error, result.content
    patch = next(request for request in plane.requests if request.method == "PATCH")
    assert f"/projects/{project}/" in patch.url.path
    assert json.loads(patch.content) == {"labels": [], "assignees": [], "priority": "none"}


async def test_an_unauthenticated_request_sees_nothing(server: GuardedServer) -> None:
    assert await server.list_tools() == []


@pytest.mark.parametrize(
    ("operation", "permission"),
    [
        (writes.archive_work_item, "work_item:archive"),
        (writes.restore_archived_work_item, "work_item:restore"),
        (writes.delete_work_item, "work_item:delete"),
    ],
)
async def test_destructive_services_enforce_permission_before_requesting_plane(
    plane: Recorder, operation: Callable[[Settings, Token, str, str], Awaitable[WorkItem | None]], permission: str
) -> None:
    """Even if dispatch were bypassed, the service refuses before Plane is called."""
    developer = token(grant="developer")
    with pytest.raises(PermissionDenied, match=permission):
        await operation(settings(), developer, PROJECT, ISSUE)
    with pytest.raises(ProjectNotAllowed, match="allowlist"):
        await operation(settings(), token(permissions=[permission]), OTHER_PROJECT, ISSUE)
    assert plane.requests == []


async def test_member_service_also_checks_permission(plane: Recorder) -> None:
    with pytest.raises(PermissionDenied, match="member:list"):
        await reads.list_members(settings(), token(permissions=["project:list"]), PROJECT)
    assert plane.requests == []


# --- field-level update grants --------------------------------------------------
#
# A token may edit an item without being able to move it, label it, or change
# its priority. Each field is checked separately, and a refused field means the
# request is never sent.


@pytest.mark.parametrize(
    ("tool", "base"), [("create_work_item", "work_item:create"), ("update_work_item", "work_item:update")]
)
@pytest.mark.parametrize(
    ("field", "value", "needed"),
    [
        ("state_id", STATE_TODO, "work_item:update:state"),
        ("priority", "none", "work_item:update:priority"),
        ("module_id", MODULE, "work_item:update:module"),
        ("label_ids", [], "work_item:update:labels"),
        ("assignee_ids", [], "work_item:assign"),
    ],
)
async def test_a_field_the_token_lacks_is_refused_before_plane(
    server: GuardedServer, plane: Recorder, tool: str, base: str, field: str, value: Any, needed: str
) -> None:
    # An otherwise permitted state must not trigger a lookup before another field is checked.
    permissions = [base] if field == "state_id" else [base, "work_item:update:state"]
    args = {"project_id": PROJECT, **WRITES[tool], "state_id": STATE_TODO, field: value}
    result = await call_as(server, token(permissions=permissions), tool, args)
    assert result.is_error and field in result.content[0].text and needed in result.content[0].text
    assert plane.requests == []


@pytest.mark.parametrize("tool", ["create_work_item", "update_work_item"])
@pytest.mark.parametrize(
    "metadata",
    [
        [{"name": "Todo"}],
        [{"name": "Todo", "group": None}],
        [{"name": "Todo", "group": "unknown"}],
        [{"group": "started"}],
        [{"name": " ", "group": "completed"}],
        [{"name": "Todo", "group": "started"}, {"name": "Done", "group": "completed"}],
    ],
)
async def test_unreliable_state_metadata_blocks_even_wildcards(
    server: GuardedServer, plane: Recorder, tool: str, metadata: list[dict[str, Any]]
) -> None:
    plane.states = [{"id": STATE_TODO, **row} for row in metadata]
    who = token(grant="maintainer", upstream="review")
    result = await call_as(server, who, tool, {"project_id": PROJECT, **WRITES[tool], "state_id": STATE_TODO})
    assert result.is_error and "cannot verify" in result.content[0].text
    assert [request.method for request in plane.requests] == ["GET"]


async def test_duplicate_state_on_later_page_is_visible_to_write_guard(server: GuardedServer, plane: Recorder) -> None:
    plane.next_states = [{"id": STATE_TODO, "name": "Done", "group": "completed"}]
    who = token(grant="maintainer", upstream="review")
    states = await reads.list_states(reviewable_settings(), who, PROJECT)
    assert [state.id for state in states] == [STATE_TODO, STATE_DONE]
    plane.requests.clear()

    result = await call_as(
        server, who, "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_TODO}
    )
    assert result.is_error and "cannot verify" in result.content[0].text
    assert [request.method for request in plane.requests] == ["GET", "GET"]


@pytest.mark.parametrize(
    ("tool", "base"), [("create_work_item", "work_item:create"), ("update_work_item", "work_item:update")]
)
async def test_completion_denied_even_when_upstream_is_open(
    server: GuardedServer, plane: Recorder, tool: str, base: str
) -> None:
    who = token(permissions=[base, "work_item:update:state"], upstream="review")
    result = await call_as(server, who, tool, {"project_id": PROJECT, **WRITES[tool], "state_id": STATE_DONE})
    assert result.is_error and "state:set-completed" in result.content[0].text
    assert [request.method for request in plane.requests] == ["GET"]


async def test_an_editor_without_priority_may_still_rename(server: GuardedServer, plane: Recorder) -> None:
    editor = token(permissions=["work_item:update"])
    result = await call_as(
        server, editor, "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "name": "renamed"}
    )
    assert not result.is_error, result.content
    # One PATCH; the module read-back that follows is a GET, not a write.
    assert [request.method for request in plane.requests if request.method in ("POST", "PATCH")] == ["PATCH"]


async def test_priority_needs_its_own_permission(server: GuardedServer, plane: Recorder) -> None:
    editor = token(permissions=["work_item:update"])
    result = await call_as(
        server, editor, "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "priority": "high"}
    )
    assert result.is_error
    assert "work_item:update:priority" in (result.content[0].text or "")
    assert plane.requests == []


async def test_moving_to_done_needs_the_permission_and_the_upstream(server: GuardedServer, plane: Recorder) -> None:
    """Two independent gates: `state:set-completed`, then the upstream's list."""
    developer = token(grant="developer")
    reviewer = token(grant="reviewer")
    reviewer_opened = token(grant="reviewer", upstream="review")

    # 1. A developer holds `work_item:update:state` but not `state:set-completed`.
    refused = await call_as(
        server, developer, "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_DONE}
    )
    assert refused.is_error
    # The completion-capable reviewer is refused the same state by the upstream.
    upstream_gate = await call_as(
        server, reviewer, "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_DONE}
    )
    assert upstream_gate.is_error
    assert "not in the allowlist for this upstream" in (upstream_gate.content[0].text or "")
    # Reading the state to learn its name is expected; writing is not.
    assert [request.method for request in plane.requests] == ["GET", "GET"]

    # 2. The same state is not refused for a reviewer when the upstream permits it.
    allowed = await call_as(
        server,
        reviewer_opened,
        "update_work_item",
        {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_DONE},
    )
    assert not allowed.is_error, allowed.content
    assert [request.method for request in plane.requests].count("PATCH") == 1


# --- assignment -----------------------------------------------------------------
#
# Assignment is its own grant: a planner may file work and hand it out, but a
# token that may only comment can do neither. Assignees are member ids from
# `list_members`; the server does not pre-validate them, because Plane owns the
# membership and answers with its own error.


async def test_a_planner_cannot_start_work(server: GuardedServer, plane: Recorder) -> None:
    """The named case: planners file and assign, but must not move to In Progress."""
    planner = token(grant="planner")
    assert "work_item:update" not in GRANTS["planner"]
    assert "work_item:update:state" not in GRANTS["planner"]
    assert "update_work_item" not in await names_for(server, planner)
    result = await call_as(
        server, planner, "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_TODO}
    )
    assert result.is_error
    assert "not available" in (result.content[0].text or "")
    assert plane.requests == []


async def test_assignment_needs_its_own_permission(server: GuardedServer, plane: Recorder) -> None:
    editor = token(permissions=["work_item:update"])
    result = await call_as(
        server,
        editor,
        "update_work_item",
        {"project_id": PROJECT, "issue_id": ISSUE, "assignee_ids": [MEMBER]},
    )
    assert result.is_error
    assert "work_item:assign" in (result.content[0].text or "")
    assert plane.requests == []


async def test_a_planner_can_assign_a_new_work_item(server: GuardedServer, plane: Recorder) -> None:
    planner = token(grant="planner")
    result = await call_as(
        server,
        planner,
        "create_work_item",
        {"project_id": PROJECT, "name": "File the outage", "assignee_ids": [MEMBER]},
    )
    assert not result.is_error, result.content
    sent = json.loads(next(request for request in plane.requests if request.method == "POST").content)
    assert sent["assignees"] == [MEMBER]


async def test_assignment_reaches_plane_on_update(server: GuardedServer, plane: Recorder) -> None:
    maintainer = token(grant="maintainer")
    result = await call_as(
        server,
        maintainer,
        "update_work_item",
        {"project_id": PROJECT, "issue_id": ISSUE, "assignee_ids": [MEMBER]},
    )
    assert not result.is_error, result.content
    patch = next(request for request in plane.requests if request.method == "PATCH")
    assert json.loads(patch.content) == {"assignees": [MEMBER]}
