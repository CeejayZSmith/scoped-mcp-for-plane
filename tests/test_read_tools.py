"""Read tool tests.

Driven through the SDK's in-memory `Client`, so the test exercises the real
tool schemas and dispatch. The Plane upstream is a `MockTransport`, so the suite
stays offline.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import pytest
from conftest import LABEL_OPS, MODULE, OTHER_PROJECT, PROJECT, STATE_DONE, STATE_TODO, settings
from mcp import Client
from mcp.types import TextContent

from app import auth
from app.config import Settings, Token
from app.mcp.server import GuardedServer
from app.mcp.tools.registry import register_tools


def page(rows: list[dict[str, Any]], *, cursor: str | None = None, more: bool = False) -> dict[str, Any]:
    return {
        "results": rows,
        "next_cursor": cursor or "",
        "next_page_results": more,
        "count": len(rows),
    }


class Upstream:
    """A scripted Plane, keyed by (method, path)."""

    def __init__(self, routes: dict[tuple[str, str], Any]) -> None:
        self.routes = routes
        self.requests: list[httpx2.Request] = []

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        key = (request.method, request.url.path)
        handler = self.routes.get(key)
        if handler is None:
            return httpx2.Response(404, json={"detail": f"no route {key}"})
        body = handler(request) if callable(handler) else handler
        return httpx2.Response(200, json=body)

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)


@pytest.fixture
def patched(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[tuple[str, str], Any]], Upstream]:
    """Point PlaneClient at a scripted upstream."""

    def install(routes: dict[tuple[str, str], Any]) -> Upstream:
        # Every read of a work item now consults its module membership, so the
        # module list must always be answerable. Tests add members below.
        routes = {
            ("GET", f"/api/v1/workspaces/demo/projects/{PROJECT}/modules/"): page([]),
            **routes,
        }
        upstream = Upstream(routes)

        def client_factory(settings: Settings, *, api_key: str, transport: Any = None) -> Any:
            from app.plane.client import PlaneClient

            return PlaneClient(settings, api_key=api_key, transport=upstream.transport())

        monkeypatch.setattr("app.services.upstream.PlaneClient", client_factory)
        return upstream

    return install


@pytest.fixture
async def server() -> AsyncIterator[GuardedServer]:
    s = GuardedServer("plane-mcp", settings=settings())
    register_tools(s, settings())
    yield s


def as_token(grant: str = "maintainer", **overrides: Any) -> Any:
    fields: dict[str, Any] = {"name": "test", "grant": grant, "projects": [PROJECT]}
    fields.update(overrides)
    return auth._current_token.set(Token.model_validate(fields))


def reset(token: Any) -> None:
    auth._current_token.reset(token)


WORK_ITEM = {
    "id": "66666666-6666-6666-6666-666666666666",
    "name": "Move Caddy config",
    "description_html": "<p>do it</p>",
    "priority": "high",
    "sequence_id": 7,
    "state": {"id": STATE_TODO, "name": "Todo", "group": "unstarted"},
    "labels": [{"id": LABEL_OPS, "name": "ops"}],
}


async def test_list_projects_is_intersected_with_the_allowlist(server: GuardedServer, patched: Any) -> None:
    patched(
        {
            ("GET", "/api/v1/workspaces/demo/projects/"): page(
                [
                    {"id": PROJECT, "name": "Demo Product", "identifier": "DEMO"},
                    {"id": OTHER_PROJECT, "name": "Secret", "identifier": "SEC"},
                ]
            )
        }
    )
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("list_projects", {})
    finally:
        reset(token)
    assert result.structured_content is not None
    names = [project["name"] for project in result.structured_content["result"]]
    assert names == ["Demo Product"]


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        (["private upstream data"], "expected an array of objects"),
        ([{"id": PROJECT, "name": ["private upstream data"]}], "unexpected JSON payload"),
    ],
)
async def test_list_projects_rejects_invalid_upstream_rows(
    server: GuardedServer, patched: Any, rows: list[Any], message: str
) -> None:
    upstream = patched({("GET", "/api/v1/workspaces/demo/projects/"): page(rows)})
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("list_projects", {})
    finally:
        reset(token)
    assert result.is_error
    assert message in result.content[0].text
    assert "private upstream data" not in result.content[0].text
    assert len(upstream.requests) == 1


async def test_list_projects_refuses_a_project_outside_the_allowlist(server: GuardedServer, patched: Any) -> None:
    upstream = patched({("GET", f"/api/v1/workspaces/demo/projects/{OTHER_PROJECT}/modules/"): page([])})
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("list_modules", {"project_id": OTHER_PROJECT})
    finally:
        reset(token)
    # The model reads the refusal; Plane is never asked.
    assert result.is_error
    assert isinstance(result.content[0], TextContent)
    assert "allowlist" in result.content[0].text
    assert upstream.requests == []


@pytest.mark.parametrize(
    ("tool", "route", "row", "expected"),
    [
        (
            "list_modules",
            "modules/",
            {"id": MODULE, "name": "Integration", "status": "started", "description": "", "project": PROJECT},
            {"id": MODULE, "name": "Integration", "status": "started", "description": ""},
        ),
        (
            "list_states",
            "states/",
            {"id": STATE_TODO, "name": "Todo", "group": "unstarted", "sequence": 10.0, "project": PROJECT},
            {"id": STATE_TODO, "name": "Todo", "group": "unstarted"},
        ),
        (
            "list_labels",
            "labels/",
            {"id": LABEL_OPS, "name": "Synthetic", "color": "#AAAAAA", "parent": None, "project": PROJECT},
            {"id": LABEL_OPS, "name": "Synthetic", "color": "#AAAAAA"},
        ),
    ],
)
async def test_list_project_catalogue(
    server: GuardedServer, patched: Any, tool: str, route: str, row: dict[str, Any], expected: dict[str, Any]
) -> None:
    path = f"/api/v1/workspaces/demo/projects/{PROJECT}/{route}"
    upstream = patched({("GET", path): page([row])})
    token = as_token("observer")
    try:
        async with Client(server) as c:
            result = await c.call_tool(tool, {"project_id": PROJECT})
    finally:
        reset(token)
    assert result.structured_content == {"result": [expected]}
    (request,) = upstream.requests
    assert request.method == "GET" and request.url.path == path
    assert request.headers["X-API-Key"]


async def test_list_work_items_paginates_across_pages(server: GuardedServer, patched: Any) -> None:
    first = dict(WORK_ITEM)
    second = {**WORK_ITEM, "id": "77777777-7777-7777-7777-777777777777", "name": "Second"}

    def handler(request: httpx2.Request) -> dict[str, Any]:
        if request.url.params.get("cursor") == "100:1:0":
            return page([second])
        return page([first], cursor="100:1:0", more=True)

    patched({("GET", f"/api/v1/workspaces/demo/projects/{PROJECT}/issues/"): handler})
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("list_work_items", {"project_id": PROJECT})
    finally:
        reset(token)
    assert result.structured_content is not None
    assert [item["name"] for item in result.structured_content["result"]] == ["Move Caddy config", "Second"]


async def test_list_work_items_filters_state_client_side(server: GuardedServer, patched: Any) -> None:
    other = {
        **WORK_ITEM,
        "id": "88888888-8888-8888-8888-888888888888",
        "state": {"id": STATE_DONE, "name": "Done", "group": "completed"},
    }
    patched({("GET", f"/api/v1/workspaces/demo/projects/{PROJECT}/issues/"): page([WORK_ITEM, other])})
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("list_work_items", {"project_id": PROJECT, "state_id": STATE_DONE})
    finally:
        reset(token)
    assert result.structured_content is not None
    assert [item["id"] for item in result.structured_content["result"]] == [other["id"]]


@pytest.mark.parametrize("shape", ["work_item", "relation_id", "relation_object"])
async def test_list_work_items_filters_module_through_module_endpoint(
    server: GuardedServer, patched: Any, shape: str
) -> None:
    issue = WORK_ITEM["id"]
    rows = [WORK_ITEM]
    if shape != "work_item":
        row = {"id": "relation-1", "module": MODULE, "issue": issue if shape == "relation_id" else {"id": issue}}
        rows = [row, {**row, "id": "relation-2"}]
    root = f"/api/v1/workspaces/demo/projects/{PROJECT}"
    upstream = patched(
        {
            ("GET", f"{root}/modules/{MODULE}/"): {"id": MODULE, "name": "Q4 Hardening"},
            ("GET", f"{root}/modules/{MODULE}/module-issues/"): page(rows),
            ("GET", f"{root}/issues/{issue}/"): WORK_ITEM,
        }
    )
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool(
                "list_work_items",
                {"project_id": PROJECT, "module_id": MODULE, "state_id": STATE_TODO, "label_id": LABEL_OPS},
            )
    finally:
        reset(token)
    assert result.structured_content is not None
    items = result.structured_content["result"]
    assert [item["id"] for item in items] == [issue]
    # The item now reports the module it is in, by id and name.
    assert items[0]["modules"] == [{"id": MODULE, "name": "Q4 Hardening"}]
    paths = [f"{root}/modules/{MODULE}/module-issues/"]
    if shape != "work_item":
        paths.append(f"{root}/issues/{issue}/")
    paths.append(f"{root}/modules/{MODULE}/")
    assert [request.url.path for request in upstream.requests] == paths


async def test_list_work_items_stops_after_enough_late_matches(server: GuardedServer, patched: Any) -> None:
    rows = [{**WORK_ITEM, "id": f"{i}" * 8 + "-0000-0000-0000-000000000000"} for i in range(1, 4)]
    root = f"/api/v1/workspaces/demo/projects/{PROJECT}"

    def handler(request: httpx2.Request) -> dict[str, Any]:
        match request.url.params.get("cursor"):
            case None:
                return page([{**WORK_ITEM, "labels": []}], cursor="1", more=True)
            case "1":
                return page(rows, cursor="2", more=True)
            case _:
                pytest.fail("requested another page after finding enough matching items")

    upstream = patched(
        {
            ("GET", f"{root}/issues/"): handler,
            ("GET", f"{root}/modules/"): page([{"id": MODULE, "name": "Integration"}]),
            ("GET", f"{root}/modules/{MODULE}/module-issues/"): page(rows[:2], cursor="1", more=True),
        }
    )
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("list_work_items", {"project_id": PROJECT, "label_id": LABEL_OPS, "limit": 2})
    finally:
        reset(token)
    assert result.structured_content is not None
    items = result.structured_content["result"]
    assert [item["id"] for item in items] == [row["id"] for row in rows[:2]]
    assert all(item["modules"] == [{"id": MODULE, "name": "Integration"}] for item in items)
    assert [request.url.path for request in upstream.requests] == [
        f"{root}/issues/",
        f"{root}/issues/",
        f"{root}/modules/",
        f"{root}/modules/{MODULE}/module-issues/",
    ]


@pytest.mark.parametrize("case", ["zero", "empty", "no_match", "denied"])
async def test_list_work_items_skips_enrichment_without_results(server: GuardedServer, patched: Any, case: str) -> None:
    collection = f"/api/v1/workspaces/demo/projects/{PROJECT}/modules/{MODULE}/module-issues/"
    upstream = patched({("GET", collection): page([] if case == "empty" else [WORK_ITEM])})
    args = {"project_id": PROJECT, "module_id": MODULE}
    if case in {"zero", "denied"}:
        args["limit"] = 0
    if case == "denied":
        args["project_id"] = OTHER_PROJECT
    if case == "no_match":
        args["state_id"] = STATE_DONE
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("list_work_items", args)
    finally:
        reset(token)
    if case == "denied":
        assert result.is_error
    else:
        assert result.structured_content == {"result": []}
    paths = [collection] if case in {"empty", "no_match"} else []
    assert [request.url.path for request in upstream.requests] == paths


async def test_get_work_item_exposes_its_module_and_assignees(server: GuardedServer, patched: Any) -> None:
    issue = WORK_ITEM["id"]
    root = f"/api/v1/workspaces/demo/projects/{PROJECT}"
    collection = f"{root}/modules/{MODULE}/module-issues/"

    def membership(request: httpx2.Request) -> dict[str, Any]:
        assert "cursor" not in request.url.params
        return page([{"id": issue, "name": "Move Caddy config"}], cursor="1", more=True)

    upstream = patched(
        {
            ("GET", f"/api/v1/workspaces/demo/projects/{PROJECT}/issues/{issue}/"): {
                **WORK_ITEM,
                "assignees": [{"id": "77777777-7777-7777-7777-777777777777", "display_name": "Test User"}],
            },
            ("GET", f"/api/v1/workspaces/demo/projects/{PROJECT}/modules/"): page(
                [{"id": MODULE, "name": "Q4 Hardening"}]
            ),
            # Membership lives in the relation; Plane's list endpoint returns the
            # work items, not relation rows, so the row's own `id` is the issue.
            ("GET", collection): membership,
        }
    )
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("get_work_item", {"project_id": PROJECT, "issue_id": issue})
    finally:
        reset(token)
    assert result.structured_content is not None
    assert result.structured_content["description_html"] == "<p>do it</p>"
    assert result.structured_content["modules"] == [{"id": MODULE, "name": "Q4 Hardening"}]
    assert result.structured_content["assignees"] == ["77777777-7777-7777-7777-777777777777"]
    assert [request.url.path for request in upstream.requests] == [
        f"{root}/issues/{issue}/",
        f"{root}/modules/",
        collection,
    ]


async def test_get_work_item_with_no_module_reports_an_empty_list(server: GuardedServer, patched: Any) -> None:
    issue = WORK_ITEM["id"]
    patched({("GET", f"/api/v1/workspaces/demo/projects/{PROJECT}/issues/{issue}/"): WORK_ITEM})
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("get_work_item", {"project_id": PROJECT, "issue_id": issue})
    finally:
        reset(token)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    assert result.structured_content["modules"] == []


@pytest.mark.parametrize(
    "author",
    [
        {"actor": {"id": "user-1"}},
        {"actor": "user-1", "created_by": "other-user"},
        {"created_by": "user-1"},
        {"actor": {"id": ""}, "created_by": "user-1"},
    ],
)
async def test_list_comments(server: GuardedServer, patched: Any, author: dict[str, Any]) -> None:
    issue = WORK_ITEM["id"]
    patched(
        {
            ("GET", f"/api/v1/workspaces/demo/projects/{PROJECT}/issues/{issue}/comments/"): page(
                [{"id": "c1", "comment_html": "<p>hi</p>", **author}, {}]
            )
        }
    )
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("list_comments", {"project_id": PROJECT, "issue_id": issue})
    finally:
        reset(token)
    assert result.structured_content is not None
    assert result.structured_content["result"] == [
        {"id": "c1", "comment_html": "<p>hi</p>", "created_at": None, "actor_id": "user-1"},
        {"id": None, "comment_html": "", "created_at": None, "actor_id": None},
    ]


async def test_observers_see_only_the_readers(server: GuardedServer) -> None:
    token = as_token("observer")
    try:
        async with Client(server) as c:
            tools = (await c.list_tools()).tools
    finally:
        reset(token)
    assert {tool.name for tool in tools} == {
        "list_projects",
        "list_modules",
        "list_states",
        "list_labels",
        "list_members",
        "list_work_items",
        "list_archived_work_items",
        "get_work_item",
        "list_comments",
    }
    assert all(tool.annotations is not None and tool.annotations.read_only_hint for tool in tools)
    assert all(tool.annotations is not None and tool.annotations.destructive_hint is False for tool in tools)
    # The human-readable title is a separate field, not an annotation.
    assert all(tool.title for tool in tools)


# --- members and the archive ---------------------------------------------------
#
# CE v1.5.1 returns member rows directly. The archived collection success
# fixture below is conditional; CE v1.5.1 has no public archive route.


@pytest.fixture
def member_rows() -> list[dict[str, Any]]:
    """Reduced, synthetic reproduction of the CE v1.5.1 member payload."""
    return [
        {
            "id": "77777777-7777-7777-7777-777777777777",
            "first_name": "Test",
            "last_name": "User",
            "display_name": "Test User",
            "email": "c@example.test",
            "avatar": "",
            "avatar_url": None,
        }
    ]


@pytest.mark.parametrize("paged", [False, True])
async def test_list_members_returns_assignable_people(
    server: GuardedServer, patched: Any, member_rows: list[dict[str, Any]], paged: bool
) -> None:
    upstream = patched(
        {("GET", f"/api/v1/workspaces/demo/projects/{PROJECT}/members/"): page(member_rows) if paged else member_rows}
    )
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("list_members", {"project_id": PROJECT})
    finally:
        reset(token)
    assert result.structured_content is not None
    assert result.structured_content["result"] == [
        {"id": "77777777-7777-7777-7777-777777777777", "display_name": "Test User", "email": "c@example.test"}
    ]
    assert len(upstream.requests) == 1


async def test_list_members_refuses_a_project_outside_the_allowlist(server: GuardedServer, patched: Any) -> None:
    upstream = patched({})
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("list_members", {"project_id": OTHER_PROJECT})
    finally:
        reset(token)
    assert result.is_error
    assert upstream.requests == []


async def test_list_archived_work_items_uses_the_archive_collection(server: GuardedServer, patched: Any) -> None:
    archived = {
        **WORK_ITEM,
        "state": {"id": STATE_DONE, "name": "Done", "group": "completed"},
        "archived_at": "2026-12-10",
    }
    upstream = patched({("GET", f"/api/v1/workspaces/demo/projects/{PROJECT}/archived-issues/"): page([archived])})
    token = as_token()
    try:
        async with Client(server) as c:
            result = await c.call_tool("list_archived_work_items", {"project_id": PROJECT})
    finally:
        reset(token)
    assert result.structured_content is not None
    assert [item["name"] for item in result.structured_content["result"]] == ["Move Caddy config"]
    assert result.structured_content["result"][0]["state"]["group"] == "completed"
    assert len(upstream.requests) == 1
