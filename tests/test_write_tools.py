"""Write tool tests.

The critical property is that the guards run *before* Plane is called: a refused
write must leave no request behind. The upstream is a MockTransport that records
every request, so "refused" means "Plane never saw it".
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from mcp import Client

from app import auth
from app.config import ConsumerProfile, Settings
from app.mcp.server import GuardedServer
from app.mcp.tools.registry import register_tools

PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT = "aaaaaaaa-0000-0000-0000-000000000000"
ISSUE = "66666666-6666-6666-6666-666666666666"
STATE_TODO = "33333333-3333-3333-3333-333333333333"
STATE_DONE = "44444444-4444-4444-4444-444444444444"

RW_TOKEN = "tok_owui_" + "a" * 40
RO_TOKEN = "tok_agent_" + "b" * 40


def settings(**overrides: Any) -> Settings:
    kwargs: dict[str, Any] = {
        "_env_file": None,
        "plane_allowed_projects": [PROJECT],
        "plane_consumers": {
            RW_TOKEN: {
                "name": "open-webui",
                "profile": "read-write",
                "plane_key": "k-rw",
                "projects": [PROJECT],
            },
            RO_TOKEN: {
                "name": "readonly-agent",
                "profile": "read-only",
                "plane_key": "k-ro",
                "projects": [PROJECT],
            },
        },
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def consumer(profile: str = "read-write", projects: list[str] | None = None) -> ConsumerProfile:
    return ConsumerProfile.model_validate(
        {
            "name": "open-webui" if profile == "read-write" else "readonly-agent",
            "profile": profile,
            "plane_key": "k",
            "projects": projects or [PROJECT],
        }
    )


STATES = [
    {"id": STATE_TODO, "name": "Todo", "group": "unstarted"},
    {"id": STATE_DONE, "name": "Done", "group": "completed"},
]


class Upstream:
    """A scripted Plane that records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/states/"):
            return httpx2.Response(200, json={"results": STATES, "next_page_results": False})
        if request.method == "POST" and path.endswith("/comments/"):
            return httpx2.Response(201, json={"id": "comment-1", "comment_html": "<p>ok</p>"})
        if request.method in ("POST", "PATCH") and path.endswith("/issues/"):
            return httpx2.Response(
                201 if request.method == "POST" else 200,
                json={
                    "id": ISSUE,
                    "name": "created",
                    "state": {"id": STATE_TODO, "name": "Todo", "group": "unstarted"},
                },
            )
        if request.method == "PATCH" and path.endswith(f"/issues/{ISSUE}/"):
            return httpx2.Response(
                200,
                json={
                    "id": ISSUE,
                    "name": "updated",
                    "state": {"id": STATE_TODO, "name": "Todo", "group": "unstarted"},
                },
            )
        return httpx2.Response(404, json={"detail": f"no route {request.method} {path}"})

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    up = Upstream()

    def client_factory(settings: Settings, *, api_key: str, transport: Any = None) -> Any:
        from app.plane.client import PlaneClient

        return PlaneClient(settings, api_key=api_key, transport=up.transport())

    monkeypatch.setattr("app.services.reads.PlaneClient", client_factory)
    monkeypatch.setattr("app.services.writes.PlaneClient", client_factory)
    return up


@pytest.fixture
async def server() -> AsyncIterator[GuardedServer]:
    s = GuardedServer("plane-mcp", settings=settings())
    register_tools(s, settings())
    yield s


def as_consumer(profile: str = "read-write") -> Any:
    return auth._current_consumer.set(consumer(profile))


async def call(server: GuardedServer, profile: str, name: str, args: dict[str, Any]) -> Any:
    token = as_consumer(profile)
    try:
        async with Client(server) as c:
            return await c.call_tool(name, args)
    finally:
        auth._current_consumer.reset(token)


def wrote(upstream: Upstream) -> list[httpx2.Request]:
    return [r for r in upstream.requests if r.method in ("POST", "PATCH")]


# --- the state gate -----------------------------------------------------------


async def test_create_with_a_completed_state_is_refused_before_plane(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(
        server,
        "read-write",
        "create_work_item",
        {"project_id": PROJECT, "name": "x", "state_id": STATE_DONE},
    )
    assert result.is_error
    assert "completed" in (result.content[0].text or "")
    assert wrote(upstream) == []


async def test_update_to_a_completed_state_is_refused(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(
        server,
        "read-write",
        "update_work_item",
        {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_DONE},
    )
    assert result.is_error
    assert "completed" in (result.content[0].text or "")
    assert wrote(upstream) == []


async def test_unknown_state_is_refused(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(
        server,
        "read-write",
        "update_work_item",
        {"project_id": PROJECT, "issue_id": ISSUE, "state_id": "99999999-9999-9999-9999-999999999999"},
    )
    assert result.is_error
    assert wrote(upstream) == []


# --- profiles ------------------------------------------------------------------


async def test_read_only_consumer_does_not_see_writers(server: GuardedServer) -> None:
    token = as_consumer("read-only")
    try:
        async with Client(server) as c:
            names = {tool.name for tool in (await c.list_tools()).tools}
    finally:
        auth._current_consumer.reset(token)
    assert names.isdisjoint({"create_work_item", "update_work_item", "create_comment"})


async def test_read_only_consumer_cannot_call_a_writer_by_name(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(server, "read-only", "create_work_item", {"project_id": PROJECT, "name": "sneaky"})
    assert result.is_error
    assert "not available" in (result.content[0].text or "")
    assert wrote(upstream) == []


async def test_write_to_a_project_outside_the_allowlist_is_refused(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(server, "read-write", "create_work_item", {"project_id": OTHER_PROJECT, "name": "x"})
    assert result.is_error
    assert wrote(upstream) == []


# --- happy paths -----------------------------------------------------------------


async def test_create_work_item_happy_path(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(
        server,
        "read-write",
        "create_work_item",
        {"project_id": PROJECT, "name": "Switch to Caddy", "state_id": STATE_TODO, "priority": "high"},
    )
    assert not result.is_error, result.content
    assert result.structured_content is not None
    assert result.structured_content["name"] == "created"
    sent = wrote(upstream)
    assert len(sent) == 1
    assert sent[0].method == "POST"


async def test_update_work_item_sends_only_supplied_fields(server: GuardedServer, upstream: Upstream) -> None:
    import json

    result = await call(
        server, "read-write", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "name": "renamed"}
    )
    assert not result.is_error, result.content
    body = json.loads(wrote(upstream)[0].content)
    assert body == {"name": "renamed"}


async def test_update_with_nothing_to_change_is_refused(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(server, "read-write", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE})
    assert result.is_error
    assert wrote(upstream) == []


async def test_create_comment_happy_path(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(
        server,
        "read-write",
        "create_comment",
        {"project_id": PROJECT, "issue_id": ISSUE, "comment_html": "<p>done, evidence: logs</p>"},
    )
    assert not result.is_error, result.content
    assert result.structured_content is not None
    assert result.structured_content["id"] == "comment-1"


async def test_all_writers_are_marked_non_read_only(server: GuardedServer) -> None:
    token = as_consumer("read-write")
    try:
        async with Client(server) as c:
            tools = {tool.name: tool for tool in (await c.list_tools()).tools}
    finally:
        auth._current_consumer.reset(token)
    for name in ("create_work_item", "update_work_item", "create_comment"):
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.read_only_hint is False
        assert annotations.destructive_hint is False


def test_the_whole_surface_is_ten_tools() -> None:
    """Read 7 + write 3, and nothing else."""
    from asyncio import run

    s = GuardedServer("plane-mcp", settings=settings())
    register_tools(s, settings())
    token = as_consumer("read-write")
    try:

        async def _names() -> set[str]:
            async with Client(s) as c:
                return {tool.name for tool in (await c.list_tools()).tools}

        names = run(_names())
    finally:
        auth._current_consumer.reset(token)
    assert names == {
        "list_projects",
        "list_modules",
        "list_states",
        "list_labels",
        "list_work_items",
        "get_work_item",
        "list_comments",
        "create_work_item",
        "update_work_item",
        "create_comment",
    }
