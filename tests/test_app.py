"""End-to-end tests for the ASGI app.

These start the real application in-process (no external port) and speak HTTP to
it with `TestClient`, so they exercise the middleware, the Host allowlist and
the MCP transport together.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from conftest import OWUI_TOKEN, PROJECT, settings
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from mcp_http import initialize, tool_names
from starlette.testclient import TestClient

from app import auth
from app.auth import SessionOwners
from app.config import Settings, Token
from app.main import create_app
from app.mcp.server import GuardedServer, current_user

AGENT_TOKEN = "tok_agent_" + "b" * 40


def app_settings() -> Settings:
    return settings(
        plane_mcp_allowed_hosts=["plane-mcp", "plane-mcp:*"],
    )


def add_probe_tools(server: GuardedServer) -> None:
    """Two tools standing in for the real read/write handlers."""

    @server.tool(annotations=ToolAnnotations(title="Read probe", read_only_hint=True))
    def list_projects() -> str:
        """A read-only probe."""
        return f"read by {current_user().name}"

    @server.tool(
        annotations=ToolAnnotations(
            title="Write probe", read_only_hint=False, destructive_hint=False, idempotent_hint=False
        )
    )
    def create_work_item() -> str:
        """A write probe."""
        return f"write by {current_user().name}"


def _token(grant: str = "maintainer") -> Token:
    return Token.model_validate({"name": "test", "grant": grant, "projects": [PROJECT]})


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(app_settings()), base_url="http://plane-mcp") as c:
        yield c


# --- ingress ------------------------------------------------------------------


def test_health_is_unauthenticated(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_mcp_without_token_is_401(client: TestClient) -> None:
    response = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 401
    assert "WWW-Authenticate" in response.headers


def test_mcp_with_unknown_token_is_401(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        headers={"authorization": "Bearer not-a-real-token"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert response.status_code == 401


def test_wrong_host_is_421(client: TestClient) -> None:
    """The SDK's Host allowlist rejects anything but the configured names."""
    response = client.post(
        "/mcp",
        headers={"authorization": f"Bearer {OWUI_TOKEN}", "host": "evil.example.com"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    )
    assert response.status_code == 421


def test_configured_host_is_accepted(client: TestClient) -> None:
    session_id, _ = initialize(client, OWUI_TOKEN)
    assert session_id


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "plane-mcp:8000"])
def test_default_hosts_and_port(host: str) -> None:
    with TestClient(create_app(settings()), base_url=f"http://{host}") as client:
        assert initialize(client, OWUI_TOKEN)[0]
        for wrong in ("plane-mcp:9999", "tenant.example.test", "unexpected.example.test"):
            response = client.post(
                "/mcp",
                headers={"authorization": f"Bearer {OWUI_TOKEN}", "host": wrong},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            assert response.status_code == 421


# --- tool surface ---------------------------------------------------------------


async def test_a_maintainer_sees_both_probe_tools() -> None:
    server = GuardedServer("plane-mcp", settings=app_settings())
    add_probe_tools(server)
    reset = auth._current_token.set(_token("maintainer"))
    try:
        tools = await server.list_tools()
    finally:
        auth._current_token.reset(reset)
    assert {tool.name for tool in tools} == {"list_projects", "create_work_item"}


async def test_a_token_with_one_permission_sees_one_tool() -> None:
    server = GuardedServer("plane-mcp", settings=app_settings())
    add_probe_tools(server)
    consumer = Token.model_validate({"name": "lister", "permissions": ["project:list"], "projects": [PROJECT]})
    reset = auth._current_token.set(consumer)
    try:
        tools = await server.list_tools()
    finally:
        auth._current_token.reset(reset)
    assert {tool.name for tool in tools} == {"list_projects"}


async def test_a_hidden_tool_cannot_be_called_by_name() -> None:
    """Hiding is not enough: a guessed tool name must still be refused."""
    server = GuardedServer("plane-mcp", settings=app_settings())
    add_probe_tools(server)
    token = Token.model_validate({"name": "lister", "grant": "observer", "projects": [PROJECT]})
    reset = auth._current_token.set(token)
    try:
        with pytest.raises(ToolError, match="not available to this token"):
            await server.call_tool("create_work_item", {})
    finally:
        auth._current_token.reset(reset)


async def test_a_tool_outside_the_registry_is_never_callable() -> None:
    server = GuardedServer("plane-mcp", settings=app_settings())

    @server.tool(annotations=ToolAnnotations(title="Unknown", read_only_hint=True))
    def surprise_tool() -> str:
        """A tool with no entry in TOOL_PERMISSIONS."""
        return "should not run"

    reset = auth._current_token.set(_token("maintainer"))
    try:
        assert await server.list_tools() == []
        with pytest.raises(ToolError):
            await server.call_tool("surprise_tool", {})
    finally:
        auth._current_token.reset(reset)


async def test_in_memory_client_reaches_the_guarded_server() -> None:
    """The SDK's in-memory client, with identity set around each call."""
    server = GuardedServer("plane-mcp", settings=app_settings())
    add_probe_tools(server)
    reset = auth._current_token.set(_token("maintainer"))
    try:
        async with Client(server) as c:
            names = [tool.name for tool in (await c.list_tools()).tools]
            result = await c.call_tool("list_projects", {})
    finally:
        auth._current_token.reset(reset)
    assert set(names) == {"list_projects", "create_work_item"}
    assert "read by test" in result.content[0].text  # type: ignore[union-attr]


def test_the_delete_tool_is_listed_only_for_a_token_that_holds_it(client: TestClient) -> None:
    _, headers = initialize(client, OWUI_TOKEN)
    assert "delete_work_item" in tool_names(client, headers)

    _, agent_headers = initialize(client, AGENT_TOKEN)
    assert "delete_work_item" not in tool_names(client, agent_headers)


# --- session binding over the wire ----------------------------------------------


def test_a_second_token_cannot_reuse_a_session(client: TestClient) -> None:
    session_id, rw_headers = initialize(client, OWUI_TOKEN)
    stolen = {**rw_headers, "authorization": f"Bearer {AGENT_TOKEN}"}
    response = client.post(
        "/mcp", headers=stolen, json={"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}}
    )
    assert response.status_code == 404
    assert session_id


def test_session_owners_table_tracks_creation() -> None:
    owners = SessionOwners()
    token = _token()
    assert owners.claim("s1", token)
    assert owners.claim("s1", token)
    assert owners.owner("s1") is token
