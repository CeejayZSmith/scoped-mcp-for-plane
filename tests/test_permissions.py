"""Permission surface tests.

The property under test: a token sees only the tools it can use, cannot call a
tool it cannot see by name, and every refusal happens before Plane is asked.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from conftest import ISSUE, MEMBER, PROJECT, STATE_DONE, STATE_TODO, settings
from mcp import Client

from app import auth
from app.config import GRANTS, Settings, Token
from app.mcp.server import TOOL_PERMISSIONS, GuardedServer
from app.mcp.tools.registry import register_tools


class Recorder:
    """A Plane that answers every call with a minimal success and records it."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/states/"):
            return httpx2.Response(
                200,
                json={
                    "results": [
                        {"id": STATE_TODO, "name": "Todo", "group": "unstarted"},
                        {"id": STATE_DONE, "name": "Done", "group": "completed"},
                    ]
                },
            )
        if request.method == "DELETE":
            return httpx2.Response(204)
        if path.endswith("/archived-issues/") or path.endswith("/members/"):
            return httpx2.Response(200, json={"results": [], "next_page_results": False})
        if request.method in ("POST", "PATCH") or path.endswith(f"/issues/{ISSUE}/"):
            # Echo the body, as Plane does: the write check reads state back.
            sent = json.loads(request.content) if request.content else {}
            state = sent.get("state_id")
            body: dict[str, Any] = {"id": ISSUE, "name": sent.get("name", "x")}
            if state is not None:
                body["state"] = {
                    "id": state,
                    "name": "state",
                    "group": "completed" if state == STATE_DONE else "unstarted",
                }
            return httpx2.Response(200, json=body)
        return httpx2.Response(200, json={"results": [], "next_page_results": False})

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)


@pytest.fixture
def plane(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    recorder = Recorder()

    def factory(settings: Settings, *, api_key: str, transport: Any = None) -> Any:
        from app.plane.client import PlaneClient

        return PlaneClient(settings, api_key=api_key, transport=recorder.transport())

    monkeypatch.setattr("app.services.reads.PlaneClient", factory)
    monkeypatch.setattr("app.services.writes.PlaneClient", factory)
    return recorder


@pytest.fixture
async def server() -> AsyncIterator[GuardedServer]:
    # The default upstream forbids `completed`; the `review` upstream does not,
    # which is how an operator opens completion to a specific token.
    s = GuardedServer("plane-mcp", settings=reviewable_settings())
    register_tools(s, reviewable_settings())
    yield s


def reviewable_settings() -> Settings:
    return settings(
        plane_tokens={
            "upstreams": {
                "default": {"plane_key": "k-rw"},
                "review": {"plane_key": "k-review", "forbidden_state_groups": []},
            },
            "tokens": {
                "tok_maintainer_" + "a" * 32: {"name": "m", "grant": "maintainer", "projects": [PROJECT]},
            },
        }
    )


def token(**fields: Any) -> Token:
    base: dict[str, Any] = {"name": "test", "projects": [PROJECT]}
    base.update(fields)
    return Token.model_validate(base)


async def names_for(server: GuardedServer, who: Token) -> set[str]:
    reset = auth._current_token.set(who)
    try:
        async with Client(server) as c:
            return {tool.name for tool in (await c.list_tools()).tools}
    finally:
        auth._current_token.reset(reset)


async def call_as(server: GuardedServer, who: Token, name: str, args: dict[str, Any]) -> Any:
    reset = auth._current_token.set(who)
    try:
        async with Client(server) as c:
            return await c.call_tool(name, args)
    finally:
        auth._current_token.reset(reset)


async def test_each_grant_sees_exactly_the_tools_its_permissions_gate(server: GuardedServer) -> None:
    for grant in GRANTS:
        expected = {name for name, permission in TOOL_PERMISSIONS.items() if grant_permission(grant, permission)}
        assert await names_for(server, token(grant=grant)) == expected, grant


def grant_permission(grant: str, permission: str) -> bool:
    return permission in GRANTS[grant]


async def test_a_single_permission_lists_a_single_tool(server: GuardedServer) -> None:
    lister = token(permissions=["work_item:list"])
    assert await names_for(server, lister) == {"list_work_items"}


async def test_an_unauthenticated_request_sees_nothing(server: GuardedServer) -> None:
    assert await server.list_tools() == []


async def test_a_refused_tool_is_never_sent_to_plane(server: GuardedServer, plane: Recorder) -> None:
    observer = token(grant="observer")
    result = await call_as(server, observer, "create_work_item", {"project_id": PROJECT, "name": "x"})
    assert result.is_error
    assert "not available" in (result.content[0].text or "")
    assert plane.requests == []


async def test_a_refused_delete_is_never_sent_to_plane(server: GuardedServer, plane: Recorder) -> None:
    developer = token(grant="developer")
    result = await call_as(server, developer, "delete_work_item", {"project_id": PROJECT, "issue_id": ISSUE})
    assert result.is_error
    assert "not available" in (result.content[0].text or "")
    assert plane.requests == []


async def test_the_service_layer_also_checks_the_permission(server: GuardedServer, plane: Recorder) -> None:
    """Even if dispatch were bypassed, the service refuses before Plane is called."""
    from app.services import writes

    developer = token(grant="developer")
    with pytest.raises(Exception, match="work_item:delete"):
        await writes.delete_work_item(settings(), developer, PROJECT, ISSUE)
    assert plane.requests == []


def test_every_registered_tool_has_exactly_one_permission() -> None:
    known = {permission for permissions in GRANTS.values() for permission in permissions}
    for name, permission in TOOL_PERMISSIONS.items():
        assert permission in known, f"{name} needs an unknown permission {permission}"


# --- field-level update grants --------------------------------------------------
#
# A token may edit an item without being able to move it, label it, or change
# its priority. Each field is checked separately, and a refused field means the
# request is never sent.


async def test_a_field_the_token_lacks_is_refused_before_plane(server: GuardedServer, plane: Recorder) -> None:
    editor = token(permissions=["work_item:update"])
    result = await call_as(
        server, editor, "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_TODO}
    )
    assert result.is_error
    assert "state_id" in (result.content[0].text or "")
    assert "work_item:update:state" in (result.content[0].text or "")
    assert plane.requests == []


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
    assert "forbidden on this upstream" in (upstream_gate.content[0].text or "")
    # Reading the state to learn its group is expected; writing is not.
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
