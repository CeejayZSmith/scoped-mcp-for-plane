"""Archive, restore and delete tests.

Two properties matter here beyond the permission gate:

* a delete is only reported as successful if the item is genuinely gone, so the
  upstream stubs the 404 that follows a real delete (NOTES.md F8);
* archive attempts use one route. The success stubs cover deployments exposing
  the route; CE v1.5.1 instead returns 404.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from conftest import ISSUE, PROJECT, settings
from mcp import Client

from app import auth
from app.config import Settings, Token
from app.mcp.server import GuardedServer
from app.mcp.tools.registry import register_tools


class Upstream:
    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.deleted = False
        self.archived_at: str | None = "2026-12-09"

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "DELETE" and path.endswith(f"/issues/{ISSUE}/"):
            self.deleted = True
            return httpx2.Response(204)
        if request.method == "DELETE" and path.endswith(f"/issues/{ISSUE}/archive/"):
            self.archived_at = None
            return httpx2.Response(204)
        if request.method == "POST" and path.endswith(f"/issues/{ISSUE}/archive/"):
            self.archived_at = "2026-12-10"
            return httpx2.Response(200, json={"archived_at": self.archived_at})
        if request.method == "GET" and path.endswith(f"/issues/{ISSUE}/"):
            if self.deleted:
                return httpx2.Response(404, json={"error": "The required object does not exist."})
            return httpx2.Response(200, json={"id": ISSUE, "name": "x", "archived_at": self.archived_at})
        return httpx2.Response(404, json={"detail": f"no route {request.method} {path}"})

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)

    def methods(self) -> list[str]:
        return [request.method for request in self.requests]


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    up = Upstream()

    def factory(settings: Settings, *, api_key: str, transport: Any = None) -> Any:
        from app.plane.client import PlaneClient

        return PlaneClient(settings, api_key=api_key, transport=up.transport())

    monkeypatch.setattr("app.services.reads.PlaneClient", factory)
    monkeypatch.setattr("app.services.writes.PlaneClient", factory)
    return up


@pytest.fixture
async def server() -> AsyncIterator[GuardedServer]:
    s = GuardedServer("plane-mcp", settings=settings())
    register_tools(s, settings())
    yield s


def token(grant: str = "maintainer") -> Token:
    return Token.model_validate({"name": "t", "grant": grant, "projects": [PROJECT]})


async def call_as(server: GuardedServer, grant: str, name: str, args: dict[str, Any]) -> Any:
    reset = auth._current_token.set(token(grant))
    try:
        async with Client(server) as c:
            return await c.call_tool(name, args)
    finally:
        auth._current_token.reset(reset)


# --- delete ---------------------------------------------------------------------


async def test_delete_sends_one_delete_and_confirms_the_item_is_gone(server: GuardedServer, upstream: Upstream) -> None:
    result = await call_as(server, "maintainer", "delete_work_item", {"project_id": PROJECT, "issue_id": ISSUE})
    assert not result.is_error, result.content
    assert result.structured_content == {"id": ISSUE, "deleted": True}
    assert upstream.methods() == ["DELETE", "GET"]


async def test_a_delete_that_does_not_stick_is_an_error(
    server: GuardedServer, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plane says 204 but the item is still readable: do not claim deletion."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        upstream.requests.append(request)
        if request.method == "DELETE" and request.url.path.endswith(f"/issues/{ISSUE}/"):
            return httpx2.Response(204)
        return httpx2.Response(200, json={"id": ISSUE, "name": "still here"})

    from app.plane.client import PlaneClient

    def factory(settings: Settings, *, api_key: str, transport: Any = None) -> Any:
        return PlaneClient(settings, api_key=api_key, transport=httpx2.MockTransport(handler))

    monkeypatch.setattr("app.services.writes.PlaneClient", factory)

    result = await call_as(server, "maintainer", "delete_work_item", {"project_id": PROJECT, "issue_id": ISSUE})
    assert result.is_error
    assert "still readable" in (result.content[0].text or "")


async def test_delete_is_refused_for_a_reviewer(server: GuardedServer, upstream: Upstream) -> None:
    result = await call_as(server, "reviewer", "delete_work_item", {"project_id": PROJECT, "issue_id": ISSUE})
    assert result.is_error
    assert upstream.requests == []


async def test_delete_never_touches_a_project_outside_the_allowlist(server: GuardedServer, upstream: Upstream) -> None:
    result = await call_as(
        server,
        "maintainer",
        "delete_work_item",
        {"project_id": "99999999-0000-0000-0000-000000000000", "issue_id": ISSUE},
    )
    assert result.is_error
    assert "allowlist" in (result.content[0].text or "")
    assert upstream.requests == []


# --- archive --------------------------------------------------------------------


async def test_archive_posts_to_the_archive_route_and_reads_it_back(server: GuardedServer, upstream: Upstream) -> None:
    result = await call_as(server, "maintainer", "archive_work_item", {"project_id": PROJECT, "issue_id": ISSUE})
    assert not result.is_error, result.content
    assert result.structured_content is not None
    assert result.structured_content["id"] == ISSUE
    assert result.structured_content["archived_at"] == "2026-12-10"
    assert upstream.methods() == ["POST", "GET"]


async def test_restore_deletes_the_archive_route(server: GuardedServer, upstream: Upstream) -> None:
    result = await call_as(
        server, "maintainer", "restore_archived_work_item", {"project_id": PROJECT, "issue_id": ISSUE}
    )
    assert not result.is_error, result.content
    assert result.structured_content["archived_at"] is None
    assert upstream.methods() == ["DELETE", "GET"]
    block = next(request for request in upstream.requests if request.method == "DELETE")
    assert block.url.path.endswith(f"/issues/{ISSUE}/archive/")


@pytest.mark.parametrize(
    ("tool", "method", "status", "read_back", "message"),
    [
        ("archive_work_item", "POST", 200, {"archived_at": None}, "still active"),
        ("restore_archived_work_item", "DELETE", 200, {"archived_at": "2026-12-10"}, "still archived"),
        ("restore_archived_work_item", "DELETE", 200, {}, "did not establish its archive status"),
        ("archive_work_item", "POST", 404, {}, "verification failed"),
    ],
)
async def test_archive_read_back_must_establish_the_requested_status(
    server: GuardedServer,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    method: str,
    status: int,
    read_back: dict[str, Any],
    message: str,
) -> None:
    original = upstream.handle

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            upstream.requests.append(request)
            return httpx2.Response(status, json={"id": ISSUE, **read_back})
        return await original(request)

    monkeypatch.setattr(upstream, "handle", handler)
    result = await call_as(server, "maintainer", tool, {"project_id": PROJECT, "issue_id": ISSUE})
    assert result.is_error
    assert ISSUE in result.content[0].text and message in result.content[0].text
    assert upstream.methods() == [method, "GET"]


async def test_archive_preserves_a_workflow_validation_error(
    server: GuardedServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An archive validation error keeps the workflow guidance without echoing Plane's body."""
    seen: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(400, json={"error": "private upstream details"})

    from app.plane.client import PlaneClient

    def factory(settings: Settings, *, api_key: str, transport: Any = None) -> Any:
        return PlaneClient(settings, api_key=api_key, transport=httpx2.MockTransport(handler))

    monkeypatch.setattr("app.services.writes.PlaneClient", factory)

    result = await call_as(server, "maintainer", "archive_work_item", {"project_id": PROJECT, "issue_id": ISSUE})
    assert result.is_error
    assert "completed or cancelled" in (result.content[0].text or "")
    assert "private upstream details" not in (result.content[0].text or "")


@pytest.mark.parametrize(
    ("tool", "method", "suffix"),
    [
        ("list_archived_work_items", "GET", "archived-issues/"),
        ("archive_work_item", "POST", f"issues/{ISSUE}/archive/"),
        ("restore_archived_work_item", "DELETE", f"issues/{ISSUE}/archive/"),
    ],
)
@pytest.mark.parametrize("status", [404, 405])
async def test_missing_archive_capability_has_no_fallback(
    server: GuardedServer, monkeypatch: pytest.MonkeyPatch, tool: str, method: str, suffix: str, status: int
) -> None:
    from app.plane.client import PlaneClient

    seen = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.method, request.url.path))
        return httpx2.Response(status, json={"error": "Not Found"})

    def factory(settings: Settings, *, api_key: str) -> PlaneClient:
        return PlaneClient(settings, api_key=api_key, transport=httpx2.MockTransport(handler))

    monkeypatch.setattr("app.services.reads.PlaneClient", factory)
    monkeypatch.setattr("app.services.writes.PlaneClient", factory)
    args = {"project_id": PROJECT}
    if method != "GET":
        args["issue_id"] = ISSUE
    result = await call_as(server, "maintainer", tool, args)
    assert result.is_error
    message = result.content[0].text or ""
    assert str(status) in message and "does not expose work item archive operations in REST v1" in message
    assert seen == [(method, f"/api/v1/workspaces/demo/projects/{PROJECT}/{suffix}")]


async def test_a_developer_cannot_archive(server: GuardedServer, upstream: Upstream) -> None:
    result = await call_as(server, "developer", "archive_work_item", {"project_id": PROJECT, "issue_id": ISSUE})
    assert result.is_error
    assert upstream.requests == []


async def test_the_reviewer_grant_may_archive_but_not_delete(server: GuardedServer) -> None:
    """The reviewer's job is to close work out, which includes archiving it."""
    reset = auth._current_token.set(token("reviewer"))
    try:
        async with Client(server) as c:
            names = {tool.name for tool in (await c.list_tools()).tools}
    finally:
        auth._current_token.reset(reset)
    assert {"archive_work_item", "update_work_item"} <= names
    assert "delete_work_item" not in names
    assert "create_work_item" not in names
