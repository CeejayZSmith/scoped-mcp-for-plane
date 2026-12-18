"""Shared fixtures: the test project, the standard token configuration.

Every module here pins the same two tokens so a test that needs "a token that
can do X" reads as such:

* `OWUI_TOKEN` — the `maintainer` grant (everything, including delete);
* `AGENT_TOKEN` — an explicit list with reads and comments only.

Both act as one upstream named `default`, whose state allowlist is the stock
Plane states except completion, plus the custom workflow states the tests move
into. Config files and secret references are exercised in `test_config.py`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import httpx2
import pytest

from app.config import Settings, Token, Upstream
from app.mcp.server import GuardedServer
from app.mcp.tools.registry import register_tools
from app.plane.client import PlaneClient

PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT = "aaaaaaaa-0000-0000-0000-000000000000"
MODULE = "22222222-2222-2222-2222-222222222222"
STATE_TODO = "33333333-3333-3333-3333-333333333333"
STATE_DONE = "44444444-4444-4444-4444-444444444444"
LABEL_OPS = "55555555-5555-5555-5555-555555555555"
ISSUE = "66666666-6666-6666-6666-666666666666"
MEMBER = "77777777-7777-7777-7777-777777777777"

OWUI_TOKEN = "tok_owui_" + "a" * 40
AGENT_TOKEN = "tok_agent_" + "b" * 40

AGENT_PERMISSIONS = ["project:list", "state:list", "work_item:list", "work_item:get", "comment:list", "comment:create"]

# The states the standard upstream may move work into. "Done" is absent on
# purpose: a completed state also needs `state:set-completed` on the token.
DEFAULT_STATES = ["Backlog", "Todo", "In Progress"]
OPEN_STATES = ["*"]


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--plane-lab", action="store_true", help="Enable live tests on the disposable CE lab")


def upstream(states: list[str] | None = None, *, key: str = "k-rw") -> Upstream:
    return Upstream.model_validate({"plane_key": key, "states": states or DEFAULT_STATES})


def token_entry(name: str, *, grant: str | None = "observer", **fields: Any) -> dict[str, Any]:
    """One `tokens` entry as a Settings token needs it: name, grant, projects."""
    entry: dict[str, Any] = {"name": name, "projects": [PROJECT], **fields}
    if grant is not None:
        entry.setdefault("grant", grant)
    return entry


def build_settings(
    *,
    tokens: dict[str, dict[str, Any]] | None = None,
    upstreams: dict[str, Upstream] | None = None,
    **fields: Any,
) -> Settings:
    """A `Settings` built directly from resolved values (no file, no secrets)."""
    token_map = (
        tokens
        if tokens is not None
        else {
            OWUI_TOKEN: token_entry("open-webui", grant="maintainer"),
            AGENT_TOKEN: token_entry("readonly-agent", grant=None, permissions=AGENT_PERMISSIONS),
        }
    )
    fields.setdefault("plane_base_url", "https://api.example.test")
    fields.setdefault("plane_host_header", "tenant.example.test")
    fields.setdefault("plane_workspace_slug", "demo")
    return Settings(
        upstreams=upstreams if upstreams is not None else {"default": upstream()},
        tokens={bearer: Token.model_validate(entry) for bearer, entry in token_map.items()},
        **fields,
    )


def settings(**overrides: Any) -> Settings:
    return build_settings(**overrides)


def registered_server(config: Settings) -> GuardedServer:
    server = GuardedServer("scoped-mcp-for-plane", settings=config)
    register_tools(server, config)
    return server


@pytest.fixture
def server() -> GuardedServer:
    return registered_server(settings())


PlaneHandler = Callable[[httpx2.Request], httpx2.Response | Awaitable[httpx2.Response]]
MockPlane = Callable[[PlaneHandler, list[httpx2.Request]], None]


@pytest.fixture
def mock_plane(monkeypatch: pytest.MonkeyPatch) -> MockPlane:
    def install(handler: PlaneHandler, requests: list[httpx2.Request]) -> None:
        async def record(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            response = handler(request)
            return response if isinstance(response, httpx2.Response) else await response

        def factory(settings: Settings, *, api_key: str, client_label: str, upstream_label: str) -> PlaneClient:
            return PlaneClient(
                settings,
                api_key=api_key,
                client_label=client_label,
                upstream_label=upstream_label,
                transport=httpx2.MockTransport(record),
            )

        monkeypatch.setattr("app.services.upstream.PlaneClient", factory)

    return install


def request_trace(requests: Iterable[httpx2.Request]) -> list[tuple[str, str]]:
    return [(request.method, request.url.path) for request in requests]


def mutations(requests: Iterable[httpx2.Request]) -> list[tuple[str, str]]:
    return request_trace(request for request in requests if request.method not in {"GET", "HEAD", "OPTIONS"})


PROJECTS_PATH = "/api/v1/workspaces/demo/projects/"
PROJECT_PATH = f"{PROJECTS_PATH}{PROJECT}/"
ISSUES_PATH = f"{PROJECT_PATH}issues/"
ITEM_PATH = f"{ISSUES_PATH}{ISSUE}/"
