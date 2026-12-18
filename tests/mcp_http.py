"""Drive the checkout's ASGI application using MCP Streamable HTTP."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp import Client
from mcp.types import CallToolResult, Tool
from starlette.testclient import TestClient

from app import auth
from app.config import Token
from app.mcp.server import GuardedServer


@asynccontextmanager
async def sdk_client(server: GuardedServer, token: Token) -> AsyncIterator[Client]:
    reset = auth._current_token.set(token)
    try:
        async with Client(server) as client:
            yield client
    finally:
        auth._current_token.reset(reset)


async def sdk_tools(server: GuardedServer, token: Token) -> dict[str, Tool]:
    async with sdk_client(server, token) as client:
        return {tool.name: tool for tool in (await client.list_tools()).tools}


async def sdk_call(server: GuardedServer, token: Token, name: str, args: dict[str, Any]) -> CallToolResult:
    async with sdk_client(server, token) as client:
        return await client.call_tool(name, args)


def initialize(client: TestClient, token: str) -> tuple[str, dict[str, str]]:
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


def rpc(client: TestClient, headers: dict[str, str], method: str, **params: Any) -> dict[str, Any]:
    response = client.post(
        "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params}
    )
    assert response.status_code == 200, response.text
    if response.headers.get("content-type", "").startswith("application/json"):
        return dict(response.json())
    for line in response.text.splitlines():
        if line.startswith("data:"):
            return dict(json.loads(line[5:].strip()))
    raise AssertionError("No JSON-RPC payload")


def tool_names(client: TestClient, headers: dict[str, str]) -> list[str]:
    payload = rpc(client, headers, "tools/list")
    return [tool["name"] for tool in payload["result"]["tools"]]
