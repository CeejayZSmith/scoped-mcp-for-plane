"""End-to-end tests for the ASGI app.

These start the real application in-process (no external port) and speak HTTP to
it with `TestClient`, so they exercise the middleware, the Host allowlist and
the MCP transport together.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import httpx2
import pytest
from conftest import AGENT_TOKEN, ISSUE, OWUI_TOKEN, PROJECT, MockPlane, settings, token_entry, upstream
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent, ToolAnnotations
from mcp_http import initialize, rpc, tool_names
from starlette.testclient import TestClient

from app import __version__, auth
from app.config import Settings, Token
from app.main import build_mcp_app, create_app
from app.mcp.server import GuardedServer, current_user
from app.plane.client import PlaneClient


def app_settings() -> Settings:
    return settings(
        plane_mcp_allowed_hosts=["scoped-mcp-for-plane", "scoped-mcp-for-plane:*"],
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
    with TestClient(create_app(app_settings()), base_url="http://scoped-mcp-for-plane") as c:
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


def test_legacy_host_can_still_be_configured() -> None:
    config = settings(plane_mcp_allowed_hosts=["plane-mcp:8000"])
    with TestClient(create_app(config), base_url="http://plane-mcp:8000") as client:
        assert initialize(client, OWUI_TOKEN)[0]


@pytest.mark.parametrize("protocol", ["2025-03-26", "2025-06-18", "2025-11-25"])
def test_initialize_reports_project_identity(client: TestClient, protocol: str) -> None:
    response = client.post(
        "/mcp",
        headers={"authorization": f"Bearer {OWUI_TOKEN}", "accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": protocol,
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
    )
    assert response.status_code == 200
    assert response.headers["mcp-session-id"]
    if response.headers["content-type"].startswith("application/json"):
        payload = response.json()
    else:
        payload = json.loads(next(line[5:] for line in response.text.splitlines() if line.startswith("data:")))
    result = payload["result"]
    assert result["protocolVersion"] == protocol
    assert result["serverInfo"] == {
        "name": "scoped-mcp-for-plane",
        "title": "Scoped MCP for Plane",
        "version": __version__,
    }


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "scoped-mcp-for-plane:8000"])
def test_default_hosts_and_port(host: str) -> None:
    with TestClient(create_app(settings()), base_url=f"http://{host}") as client:
        assert initialize(client, OWUI_TOKEN)[0]
        for wrong in ("scoped-mcp-for-plane:9999", "plane-mcp:8000", "tenant.example.test"):
            response = client.post(
                "/mcp",
                headers={"authorization": f"Bearer {OWUI_TOKEN}", "host": wrong},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            assert response.status_code == 421


# --- tool surface ---------------------------------------------------------------


async def test_a_maintainer_sees_both_probe_tools() -> None:
    server = GuardedServer("scoped-mcp-for-plane", settings=app_settings())
    add_probe_tools(server)
    reset = auth._current_token.set(_token("maintainer"))
    try:
        tools = await server.list_tools()
    finally:
        auth._current_token.reset(reset)
    assert {tool.name for tool in tools} == {"list_projects", "create_work_item"}


async def test_a_token_with_one_permission_sees_one_tool() -> None:
    server = GuardedServer("scoped-mcp-for-plane", settings=app_settings())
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
    server = GuardedServer("scoped-mcp-for-plane", settings=app_settings())
    add_probe_tools(server)
    token = Token.model_validate({"name": "lister", "grant": "observer", "projects": [PROJECT]})
    reset = auth._current_token.set(token)
    try:
        with pytest.raises(ToolError, match="not available to this token"):
            await server.call_tool("create_work_item", {})
    finally:
        auth._current_token.reset(reset)


async def test_a_registered_tool_missing_from_the_permission_map_is_never_callable() -> None:
    server = GuardedServer("scoped-mcp-for-plane", settings=app_settings())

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
    server = GuardedServer("scoped-mcp-for-plane", settings=app_settings())
    add_probe_tools(server)
    reset = auth._current_token.set(_token("maintainer"))
    try:
        async with Client(server) as c:
            names = [tool.name for tool in (await c.list_tools()).tools]
            result = await c.call_tool("list_projects", {})
    finally:
        auth._current_token.reset(reset)
    assert set(names) == {"list_projects", "create_work_item"}
    assert isinstance(result.content[0], TextContent)
    assert "read by test" in result.content[0].text


def test_the_delete_tool_is_listed_only_for_a_token_that_holds_it(client: TestClient) -> None:
    _, headers = initialize(client, OWUI_TOKEN)
    assert "delete_work_item" in tool_names(client, headers)

    _, agent_headers = initialize(client, AGENT_TOKEN)
    assert "delete_work_item" not in tool_names(client, agent_headers)


def test_wire_tool_catalogue_describes_actual_inputs_and_effects(client: TestClient) -> None:
    _, headers = initialize(client, OWUI_TOKEN)
    tools = {tool["name"]: tool for tool in rpc(client, headers, "tools/list")["result"]["tools"]}
    assert len(tools) == 15
    assert {name for name, tool in tools.items() if tool["annotations"]["destructiveHint"]} == {
        "update_work_item",
        "archive_work_item",
        "delete_work_item",
    }
    for name, tool in tools.items():
        annotations = tool["annotations"]
        read = name.startswith(("list_", "get_"))
        assert annotations["readOnlyHint"] is read
        assert annotations["idempotentHint"] is read
        assert annotations["openWorldHint"] is True
        schema = tool["inputSchema"]
        assert schema["additionalProperties"] is False
        for field, prop in schema["properties"].items():
            if field.endswith(("_id", "_ids")):
                if field not in schema.get("required", []):
                    non_null, null = prop["anyOf"]
                    assert null == {"type": "null"}
                    prop = non_null
                assert prop.get("items", prop)["format"] == "uuid", (name, field)
    for name in ("create_work_item", "update_work_item"):
        priority = tools[name]["inputSchema"]["properties"]["priority"]
        assert priority["anyOf"] == [
            {"type": "string", "enum": ["urgent", "high", "medium", "low", "none"]},
            {"type": "null"},
        ]


# --- session binding over the wire ----------------------------------------------


def test_session_ownership_and_termination(
    client: TestClient, caplog: pytest.LogCaptureFixture, mock_plane: MockPlane
) -> None:
    seen: list[httpx2.Request] = []
    mock_plane(lambda _: httpx2.Response(403), seen)
    caplog.set_level(logging.INFO)
    session_id, rw_headers = initialize(client, OWUI_TOKEN)
    stolen = {**rw_headers, "authorization": f"Bearer {AGENT_TOKEN}"}
    message = {"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}}
    for _ in range(3):
        assert client.post("/mcp", headers=stolen, json=message).status_code == 404
        assert client.delete("/mcp", headers=stolen).status_code == 404
    assert client.delete("/mcp", headers={**rw_headers, "host": "wrong.invalid"}).status_code == 421
    assert "delete_work_item" in tool_names(client, rw_headers)
    assert client.delete("/mcp", headers=rw_headers).status_code == 200
    for headers in (rw_headers, stolen):
        assert client.post("/mcp", headers=headers, json=message).status_code == 404
    assert session_id not in caplog.text
    assert OWUI_TOKEN not in caplog.text and AGENT_TOKEN not in caplog.text
    assert seen == []  # DELETE /mcp terminates a session without contacting Plane.


def test_concurrent_clients_keep_their_scope(client: TestClient) -> None:
    def use_session(bearer: str) -> tuple[bool, str]:
        _, headers = initialize(client, bearer)
        writable = "create_work_item" in tool_names(client, headers)
        # Both outcomes are local: hidden tool or out-of-scope project.
        result = rpc(
            client,
            headers,
            "tools/call",
            name="create_work_item",
            arguments={"name": "out of scope", "project_id": "aaaaaaaa-0000-0000-0000-000000000000"},
        )
        return writable, str(result)

    with ThreadPoolExecutor(max_workers=2) as pool:
        writer, reader = pool.map(use_session, [OWUI_TOKEN, AGENT_TOKEN])
    assert writer[0] and "not in the allowlist" in writer[1]
    assert not reader[0] and "not available to this token" in reader[1]


@pytest.mark.parametrize("reject", [False, True], ids=["success", "upstream-error"])
def test_clients_use_their_own_upstream_key_and_close_transports(monkeypatch: pytest.MonkeyPatch, reject: bool) -> None:
    config = settings(
        plane_mcp_allowed_hosts=["scoped-mcp-for-plane"],
        tokens={
            OWUI_TOKEN: token_entry("open-webui", grant="maintainer", upstream="webui"),
            AGENT_TOKEN: token_entry("agent", grant="maintainer", upstream="agent"),
        },
        upstreams={"webui": upstream(key="webui-key"), "agent": upstream(key="agent-key")},
    )
    transports: list[RecordingTransport] = []

    class RecordingTransport(httpx2.MockTransport):
        def __init__(self) -> None:
            super().__init__(self.reply)
            self.requests: list[httpx2.Request] = []
            self.closes = 0

        def reply(self, request: httpx2.Request) -> httpx2.Response:
            self.requests.append(request)
            if reject:
                return httpx2.Response(403, json={"detail": "private upstream data"})
            if request.method == "GET":
                return httpx2.Response(200, json={"results": [{"id": PROJECT}]})
            return httpx2.Response(201, json={"id": "comment-1"})

        async def aclose(self) -> None:
            self.closes += 1
            await super().aclose()

    def factory(settings: Settings, *, api_key: str, client_label: str, upstream_label: str) -> PlaneClient:
        transport = RecordingTransport()
        transports.append(transport)
        return PlaneClient(
            settings, api_key=api_key, transport=transport, client_label=client_label, upstream_label=upstream_label
        )

    monkeypatch.setattr("app.services.upstream.PlaneClient", factory)
    with TestClient(create_app(config), base_url="http://scoped-mcp-for-plane") as client:
        sessions = [
            (initialize(client, bearer)[1], key)
            for bearer, key in ((OWUI_TOKEN, "webui-key"), (AGENT_TOKEN, "agent-key"))
        ]
        for tool, method, arguments in (
            ("list_projects", "GET", {}),
            ("create_comment", "POST", {"project_id": PROJECT, "issue_id": ISSUE, "comment_html": "<p>test</p>"}),
        ):
            for headers, key in sessions:
                result = rpc(client, headers, "tools/call", name=tool, arguments=arguments)["result"]
                assert result.get("isError", False) is reject
                assert "private upstream data" not in str(result)
                (request,) = transports[-1].requests
                assert (request.method, request.headers["x-api-key"]) == (method, key)
                assert transports[-1].closes == 1
    assert len(transports) == 4


def test_duplicate_identity_headers_do_not_change_an_existing_session(client: TestClient) -> None:
    _, headers = initialize(client, OWUI_TOKEN)
    for name, value, status in (("authorization", f"Bearer {AGENT_TOKEN}", 401), ("mcp-session-id", "other", 400)):
        assert client.delete("/mcp", headers=[*headers.items(), (name, value)]).status_code == status
    assert client.delete("/mcp", headers=headers).status_code == 200


def test_refused_open_and_unknown_ids_do_not_consume_the_only_slot() -> None:
    config = app_settings()
    server, app = build_mcp_app(config, session_idle_timeout=1800)
    server.session_manager.max_sessions = 1
    with TestClient(auth.BearerAuthMiddleware(app, settings=config), base_url="http://scoped-mcp-for-plane") as client:
        headers = {"authorization": f"Bearer {OWUI_TOKEN}"}
        assert client.post("/mcp", headers={**headers, "host": "wrong.invalid"}, json={}).status_code == 421
        assert client.delete("/mcp", headers={**headers, "mcp-session-id": "unknown"}).status_code == 404
        _, owner = initialize(client, OWUI_TOKEN)
        assert client.post("/mcp", headers=headers, json={}).status_code == 503
        assert client.delete("/mcp", headers=owner).status_code == 200
        _, other = initialize(client, AGENT_TOKEN)
        assert "create_work_item" not in tool_names(client, other)
    with TestClient(create_app(config), base_url="http://scoped-mcp-for-plane") as restarted:
        assert restarted.delete("/mcp", headers=other).status_code == 404


def test_unknown_sessions_and_idle_expiry() -> None:
    with TestClient(
        create_app(app_settings(), session_idle_timeout=0.1), base_url="http://scoped-mcp-for-plane"
    ) as client:
        _, headers = initialize(client, OWUI_TOKEN)
        for index in range(5):
            bad = {**headers, "mcp-session-id": f"unknown-{index}"}
            assert client.delete("/mcp", headers=bad).status_code == 404
        time.sleep(0.25)
        assert client.delete("/mcp", headers=headers).status_code == 404
        assert initialize(client, OWUI_TOKEN)[0] != headers["mcp-session-id"]
