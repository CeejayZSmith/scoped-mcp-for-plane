"""Permission surface tests.

The property under test: a token sees only the tools it can use, cannot call a
tool it cannot see by name, and every refusal happens before Plane is asked.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from conftest import ISSUE, PROJECT, STATE_TODO, settings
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
        if request.url.path.endswith("/states/"):
            return httpx2.Response(200, json={"results": [{"id": STATE_TODO, "name": "Todo", "group": "unstarted"}]})
        if request.method == "DELETE":
            return httpx2.Response(204)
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
    s = GuardedServer("plane-mcp", settings=settings())
    register_tools(s, settings())
    yield s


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
