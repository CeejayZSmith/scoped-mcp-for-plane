"""End-to-end tests for the ASGI app.

These start the real application in-process (no external port) and speak HTTP to
it with `TestClient`, so they exercise the middleware, the Host allowlist and
the MCP transport together.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.testclient import TestClient

from app import auth
from app.auth import SessionOwners
from app.config import ConsumerProfile, Settings
from app.main import create_app
from app.mcp.server import GuardedServer, current_user

PROJECT = "11111111-1111-4111-8111-111111111111"
RW_TOKEN = "tok_owui_" + "a" * 40
RO_TOKEN = "tok_agent_" + "b" * 40


def settings() -> Settings:
    kwargs: dict[str, Any] = {
        "_env_file": None,
        "plane_allowed_projects": [PROJECT],
        "plane_consumers": {
            RW_TOKEN: {
                "name": "open-webui",
                "profile": "read-write",
                "plane_key": "k-owui",
                "projects": [PROJECT],
            },
            RO_TOKEN: {
                "name": "readonly-agent",
                "profile": "read-only",
                "plane_key": "k-agent",
                "projects": [PROJECT],
            },
        },
        "plane_mcp_allowed_hosts": ["plane-mcp", "plane-mcp:*"],
    }
    return Settings(**kwargs)


def add_probe_tools(server: GuardedServer) -> None:
    """Two tools standing in for the real read/write handlers."""

    @server.tool(annotations=ToolAnnotations(title="Read probe", read_only_hint=True))
    def read_probe() -> str:
        """A read-only probe."""
        return f"read by {current_user().name}"

    @server.tool(
        annotations=ToolAnnotations(
            title="Write probe", read_only_hint=False, destructive_hint=False, idempotent_hint=False
        )
    )
    def write_probe() -> str:
        """A write probe."""
        return f"write by {current_user().name}"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(settings()), base_url="http://plane-mcp") as c:
        yield c


def _initialize(client: TestClient, token: str) -> tuple[str, dict[str, str]]:
    headers = {"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream"}
    response = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
    )
    assert response.status_code == 200, response.text
    session_id = response.headers.get("mcp-session-id")
    assert session_id
    follow_up = {**headers, "mcp-session-id": session_id, "mcp-protocol-version": "2025-11-25"}
    client.post("/mcp", headers=follow_up, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    return session_id, follow_up


def _tool_names(client: TestClient, headers: dict[str, str]) -> list[str]:
    response = client.post(
        "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    )
    assert response.status_code == 200, response.text
    payload = _rpc_payload(response)
    return [tool["name"] for tool in payload["result"]["tools"]]


def _rpc_payload(response: Any) -> dict[str, Any]:
    text = response.text
    if response.headers.get("content-type", "").startswith("application/json"):
        return dict(json.loads(text))
    # Streamable HTTP answers as SSE: take the `data:` line.
    for line in text.splitlines():
        if line.startswith("data:"):
            data = json.loads(line[5:].strip())
            return dict(data)
    raise AssertionError(f"no JSON-RPC payload in {text!r}")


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
        headers={"authorization": f"Bearer {RW_TOKEN}", "host": "evil.example.com"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    )
    assert response.status_code == 421


def test_configured_host_is_accepted(client: TestClient) -> None:
    session_id, _ = _initialize(client, RW_TOKEN)
    assert session_id


# --- tool surface ---------------------------------------------------------------


async def test_read_write_consumer_sees_both_probe_tools() -> None:
    server = GuardedServer("plane-mcp", settings=settings())
    add_probe_tools(server)
    consumer = ConsumerProfile.model_validate(
        {"name": "open-webui", "profile": "read-write", "plane_key": "k", "projects": [PROJECT]}
    )
    token = auth._current_consumer.set(consumer)
    try:
        tools = await server.list_tools()
    finally:
        auth._current_consumer.reset(token)
    assert {tool.name for tool in tools} == {"read_probe", "write_probe"}


async def test_read_only_consumer_sees_only_read_tools() -> None:
    server = GuardedServer("plane-mcp", settings=settings())
    add_probe_tools(server)
    consumer = ConsumerProfile.model_validate(
        {"name": "readonly-agent", "profile": "read-only", "plane_key": "k", "projects": [PROJECT]}
    )
    token = auth._current_consumer.set(consumer)
    try:
        tools = await server.list_tools()
    finally:
        auth._current_consumer.reset(token)
    assert {tool.name for tool in tools} == {"read_probe"}


async def test_read_only_consumer_cannot_call_a_hidden_writer() -> None:
    """Hiding is not enough: a guessed tool name must still be refused."""
    server = GuardedServer("plane-mcp", settings=settings())
    add_probe_tools(server)
    consumer = ConsumerProfile.model_validate(
        {"name": "readonly-agent", "profile": "read-only", "plane_key": "k", "projects": [PROJECT]}
    )
    token = auth._current_consumer.set(consumer)
    try:
        with pytest.raises(ToolError, match="not available to this consumer"):
            await server.call_tool("write_probe", {})
    finally:
        auth._current_consumer.reset(token)


async def test_in_memory_client_reaches_the_guarded_server() -> None:
    """The SDK's in-memory client, with identity set around each call."""
    server = GuardedServer("plane-mcp", settings=settings())
    add_probe_tools(server)
    consumer = ConsumerProfile.model_validate(
        {"name": "open-webui", "profile": "read-write", "plane_key": "k", "projects": [PROJECT]}
    )
    token = auth._current_consumer.set(consumer)
    try:
        async with Client(server) as c:
            names = [tool.name for tool in (await c.list_tools()).tools]
            result = await c.call_tool("read_probe", {})
    finally:
        auth._current_consumer.reset(token)
    assert set(names) == {"read_probe", "write_probe"}
    assert "read by open-webui" in result.content[0].text  # type: ignore[union-attr]


def test_no_delete_tool_can_be_listed(client: TestClient) -> None:
    _, headers = _initialize(client, RW_TOKEN)
    names = _tool_names(client, headers)
    assert not any(name.startswith(("delete", "archive")) for name in names)


# --- session binding over the wire ----------------------------------------------


def test_a_second_consumer_cannot_reuse_a_session(client: TestClient) -> None:
    session_id, rw_headers = _initialize(client, RW_TOKEN)
    stolen = {**rw_headers, "authorization": f"Bearer {RO_TOKEN}"}
    response = client.post(
        "/mcp", headers=stolen, json={"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}}
    )
    assert response.status_code == 404
    assert session_id


def test_session_owners_table_tracks_creation() -> None:
    owners = SessionOwners()
    consumer = ConsumerProfile.model_validate(
        {"name": "x", "profile": "read-only", "plane_key": "k", "projects": [PROJECT]}
    )
    assert owners.claim("s1", consumer)
    assert owners.claim("s1", consumer)
    assert owners.owner("s1") is consumer
