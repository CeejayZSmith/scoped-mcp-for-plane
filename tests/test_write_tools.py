"""Write tool tests.

The critical property is that the guards run *before* Plane is called: a refused
write must leave no request behind. The upstream is a MockTransport that records
every request, so "refused" means "Plane never saw it".
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from conftest import ISSUE, LABEL_OPS, MEMBER, MODULE, OTHER_PROJECT, PROJECT, STATE_DONE, STATE_TODO, settings
from mcp import Client
from mcp.types import TextContent

from app import auth
from app.config import Settings, Token
from app.mcp.server import GuardedServer
from app.mcp.tools.registry import register_tools

STATES = [
    {"id": STATE_TODO, "name": "Todo", "group": "unstarted"},
    {"id": STATE_DONE, "name": "Done", "group": "completed"},
]
OLD_MODULE = "99999999-9999-9999-9999-999999999999"


class Upstream:
    """A scripted Plane that records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        # Work item id → set of module ids it is a member of. The write tests
        # drive this so a module assignment can be read back.
        self.membership: dict[str, set[str]] = {}
        self.item = {"id": ISSUE, "name": "existing", "state": STATES[0], "labels": [], "assignees": []}
        self.comment = {"id": "comment-1", "comment_html": "<p>ok</p>"}
        # Modules the project has; tests shrink/extend this.
        self.modules: list[dict[str, Any]] = [{"id": MODULE, "name": "Q4 Hardening"}]
        # When False, an add-to-module call answers success but changes nothing,
        # modelling a Plane that ignores the relation write.
        self.module_write_sticks = True

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/states/"):
            return httpx2.Response(200, json={"results": STATES, "next_page_results": False})
        if request.method == "POST" and path.endswith("/comments/"):
            return httpx2.Response(201, json=self.comment)
        if path.endswith("/modules/"):
            return httpx2.Response(200, json={"results": self.modules, "next_page_results": False})
        if "/module-issues/" in path:
            return self._module_issues(request, path)
        if (request.method == "POST" and path.endswith("/issues/")) or (
            request.method == "PATCH" and path.endswith(f"/issues/{ISSUE}/")
        ):
            sent = json.loads(request.content)
            sent.pop("state_id", None)
            if "state" in sent:
                sent["state"] = next(state for state in STATES if state["id"] == sent["state"])
            self.item.update(sent)
            return httpx2.Response(201 if request.method == "POST" else 200, json=self.item)
        if request.method == "GET" and path.endswith(f"/issues/{ISSUE}/"):
            return httpx2.Response(200, json=self.item)
        return httpx2.Response(404, json={"detail": f"no route {request.method} {path}"})

    def _module_issues(self, request: httpx2.Request, path: str) -> httpx2.Response:
        parts = path.rstrip("/").split("/")
        module_id = parts[parts.index("modules") + 1]
        if request.method == "GET":
            # Plane's list endpoint returns the *work items* themselves, not
            # relation rows: {"id": <issue id>, "name": ...}. Modelling that here
            # is what catches an extractor that only reads an `issue` key.
            rows = [{"id": item, "name": f"item {item}"} for item, mods in self.membership.items() if module_id in mods]
            return httpx2.Response(200, json={"results": rows, "next_page_results": False})
        if request.method == "POST":
            issues = json.loads(request.content)["issues"]
            if self.module_write_sticks:
                for issue in issues:
                    self.membership.setdefault(issue, set()).add(module_id)
            return httpx2.Response(201, json={"ok": True})
        if request.method == "DELETE":
            issue_id = parts[-1]
            self.membership.get(issue_id, set()).discard(module_id)
            return httpx2.Response(204)
        return httpx2.Response(405)

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    up = Upstream()

    def client_factory(settings: Settings, *, api_key: str, transport: Any = None) -> Any:
        from app.plane.client import PlaneClient

        return PlaneClient(settings, api_key=api_key, transport=up.transport())

    monkeypatch.setattr("app.services.upstream.PlaneClient", client_factory)
    return up


@pytest.fixture
async def server() -> AsyncIterator[GuardedServer]:
    s = GuardedServer("plane-mcp", settings=settings())
    register_tools(s, settings())
    yield s


def as_grant(grant: str = "maintainer") -> Any:
    return auth._current_token.set(Token.model_validate({"name": "test", "grant": grant, "projects": [PROJECT]}))


async def call(server: GuardedServer, grant: str, name: str, args: dict[str, Any]) -> Any:
    token = as_grant(grant)
    try:
        async with Client(server) as c:
            return await c.call_tool(name, args)
    finally:
        auth._current_token.reset(token)


def wrote(upstream: Upstream) -> list[httpx2.Request]:
    return [r for r in upstream.requests if r.method != "GET"]


# --- the state gate -----------------------------------------------------------


async def test_create_with_a_completed_state_is_refused_before_plane(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(
        server,
        "maintainer",
        "create_work_item",
        {"project_id": PROJECT, "name": "x", "state_id": STATE_DONE},
    )
    assert result.is_error
    assert "not in the allowlist for this upstream" in (result.content[0].text or "")
    assert wrote(upstream) == []


async def test_update_to_a_completed_state_is_refused(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(
        server,
        "maintainer",
        "update_work_item",
        {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_DONE},
    )
    assert result.is_error
    assert "not in the allowlist for this upstream" in (result.content[0].text or "")
    assert wrote(upstream) == []


async def test_unknown_state_is_refused(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(
        server,
        "maintainer",
        "update_work_item",
        {"project_id": PROJECT, "issue_id": ISSUE, "state_id": "99999999-9999-9999-9999-999999999999"},
    )
    assert result.is_error
    assert "no state" in (result.content[0].text or "")
    assert wrote(upstream) == []


async def test_a_refused_state_names_the_allowlist_not_plane(server: GuardedServer, upstream: Upstream) -> None:
    """The 'state exists but is not allowed' error is distinct from 'no such state'."""
    result = await call(
        server,
        "maintainer",
        "update_work_item",
        {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_DONE},
    )
    text = result.content[0].text or ""
    assert result.is_error
    assert "state 'Done'" in text
    assert "allowed: Backlog, Todo, In Progress" in text
    assert "no state" not in text
    assert wrote(upstream) == []


# --- profiles ------------------------------------------------------------------


async def test_an_observer_does_not_see_writers(server: GuardedServer) -> None:
    token = as_grant("observer")
    try:
        async with Client(server) as c:
            names = {tool.name for tool in (await c.list_tools()).tools}
    finally:
        auth._current_token.reset(token)
    assert names.isdisjoint({"create_work_item", "update_work_item", "create_comment"})


async def test_a_token_without_the_permission_cannot_call_a_writer_by_name(
    server: GuardedServer, upstream: Upstream
) -> None:
    result = await call(server, "observer", "create_work_item", {"project_id": PROJECT, "name": "sneaky"})
    assert result.is_error
    assert "not available" in (result.content[0].text or "")
    assert wrote(upstream) == []


async def test_write_to_a_project_outside_the_allowlist_is_refused(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(server, "maintainer", "create_work_item", {"project_id": OTHER_PROJECT, "name": "x"})
    assert result.is_error
    assert wrote(upstream) == []


# --- happy paths -----------------------------------------------------------------


async def test_create_work_item_happy_path(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(
        server,
        "maintainer",
        "create_work_item",
        {"project_id": PROJECT, "name": "Switch to Caddy", "state_id": STATE_TODO, "priority": "high"},
    )
    assert not result.is_error, result.content
    assert result.structured_content is not None
    assert result.structured_content["name"] == "Switch to Caddy"
    sent = wrote(upstream)
    assert len(sent) == 1
    assert sent[0].method == "POST"


@pytest.mark.parametrize(
    ("tool", "base"), [("create_work_item", "work_item:create"), ("update_work_item", "work_item:update")]
)
@pytest.mark.parametrize(
    ("field", "value", "right", "key"),
    [
        ("state_id", STATE_TODO, "work_item:update:state", "state_id"),
        ("priority", "high", "work_item:update:priority", "priority"),
        ("module_id", MODULE, "work_item:update:module", None),
        ("label_ids", [LABEL_OPS], "work_item:update:labels", "labels"),
        ("assignee_ids", [MEMBER], "work_item:assign", "assignees"),
    ],
)
async def test_field_grants_work_with_only_one_base_operation(
    server: GuardedServer, upstream: Upstream, tool: str, base: str, field: str, value: Any, right: str, key: str | None
) -> None:
    import json

    who = Token.model_validate({"name": "limited", "permissions": [base, right], "projects": [PROJECT]})
    reset = auth._current_token.set(who)
    try:
        async with Client(server) as client:
            assert [t.name for t in (await client.list_tools()).tools] == [tool]
            args = {"name": "created"} if tool == "create_work_item" else {"issue_id": ISSUE}
            result = await client.call_tool(tool, {"project_id": PROJECT, **args, field: value})
    finally:
        auth._current_token.reset(reset)
    assert not result.is_error, result.content
    if key is None:
        assert upstream.membership[ISSUE] == {MODULE}
    else:
        assert json.loads(wrote(upstream)[0].content)[key] == value


async def test_update_work_item_sends_only_supplied_fields(server: GuardedServer, upstream: Upstream) -> None:
    import json

    result = await call(
        server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "name": "renamed"}
    )
    assert not result.is_error, result.content
    body = json.loads(wrote(upstream)[0].content)
    assert body == {"name": "renamed"}


async def test_update_with_nothing_to_change_is_refused(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE})
    assert result.is_error
    assert wrote(upstream) == []


@pytest.mark.parametrize(
    ("reply_fields", "expected_html"),
    [({"comment_html": "<p>ok</p>"}, "<p>ok</p>"), ({"comment_html": ""}, ""), ({}, "<p>done, evidence: logs</p>")],
)
async def test_create_comment_happy_path(
    server: GuardedServer, upstream: Upstream, reply_fields: dict[str, str], expected_html: str
) -> None:
    upstream.comment = {"id": "comment-1", **reply_fields}
    result = await call(
        server,
        "maintainer",
        "create_comment",
        {"project_id": PROJECT, "issue_id": ISSUE, "comment_html": "<p>done, evidence: logs</p>"},
    )
    assert not result.is_error, result.content
    assert result.structured_content == {"id": "comment-1", "comment_html": expected_html, "created_at": None}


async def test_all_writers_are_marked_non_read_only(server: GuardedServer) -> None:
    token = as_grant("maintainer")
    try:
        async with Client(server) as c:
            tools = {tool.name: tool for tool in (await c.list_tools()).tools}
    finally:
        auth._current_token.reset(token)
    for name in ("create_work_item", "update_work_item", "create_comment"):
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.read_only_hint is False
        assert annotations.destructive_hint is (name == "update_work_item")


def test_the_whole_surface_is_the_registered_tools() -> None:
    """Every tool the server has, seen by the one token that holds everything."""
    from asyncio import run

    from app.mcp.server import TOOL_PERMISSIONS

    s = GuardedServer("plane-mcp", settings=settings())
    register_tools(s, settings())
    token = as_grant("maintainer")
    try:

        async def _names() -> set[str]:
            async with Client(s) as c:
                return {tool.name for tool in (await c.list_tools()).tools}

        names = run(_names())
    finally:
        auth._current_token.reset(token)
    assert names == set(TOOL_PERMISSIONS)


async def test_the_delete_tool_is_marked_destructive(server: GuardedServer) -> None:
    token = as_grant("maintainer")
    try:
        async with Client(server) as c:
            tools = {tool.name: tool for tool in (await c.list_tools()).tools}
    finally:
        auth._current_token.reset(token)
    annotations = tools["delete_work_item"].annotations
    assert annotations is not None
    assert annotations.read_only_hint is False
    assert annotations.destructive_hint is True


# --- the state actually reaches Plane -------------------------------------------
#
# CE v1.5.1 accepts `state`; the service also sends `state_id` for older
# deployments and uses a separate GET to verify what actually stuck.


async def test_update_work_item_sends_the_state_id_to_plane(server: GuardedServer, upstream: Upstream) -> None:
    import json

    result = await call(
        server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_TODO}
    )
    assert not result.is_error, result.content
    body = json.loads(wrote(upstream)[-1].content)
    assert body["state_id"] == STATE_TODO
    assert body["state"] == STATE_TODO


async def test_create_work_item_sends_the_state_id_to_plane(server: GuardedServer, upstream: Upstream) -> None:
    import json

    result = await call(
        server, "maintainer", "create_work_item", {"project_id": PROJECT, "name": "x", "state_id": STATE_TODO}
    )
    assert not result.is_error, result.content
    body = json.loads(wrote(upstream)[-1].content)
    assert body["state_id"] == STATE_TODO
    assert body["state"] == STATE_TODO


async def test_state_is_not_sent_when_it_was_not_asked_for(server: GuardedServer, upstream: Upstream) -> None:
    import json

    await call(server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "name": "x"})
    body = json.loads(wrote(upstream)[-1].content)
    assert "state_id" not in body and "state" not in body


async def test_update_reports_the_state_plane_actually_set(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(
        server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_TODO}
    )
    assert not result.is_error, result.content
    assert result.structured_content is not None
    assert result.structured_content["state"]["id"] == STATE_TODO


async def test_a_move_that_plane_ignores_is_an_error_not_a_success(
    server: GuardedServer, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The response is the ground truth: a different state back means failure."""
    import json

    from app.plane.client import PlaneClient

    # We do ask for Todo, but this Plane lands the item on Done regardless.
    done = {"id": ISSUE, "name": "updated", "state": {"id": STATE_DONE, "name": "Done", "group": "completed"}}
    original = upstream.handle

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PATCH":
            assert json.loads(request.content)["state_id"] == STATE_TODO
            return httpx2.Response(200, json=done)
        if request.method == "POST" and request.url.path.endswith("/issues/"):
            return httpx2.Response(
                201, json={**done, "state": {"id": STATE_TODO, "name": "Todo", "group": "unstarted"}}
            )
        if request.method == "GET" and request.url.path.endswith(f"/issues/{ISSUE}/"):
            return httpx2.Response(200, json=done)
        return await original(request)

    def factory(settings: Settings, *, api_key: str, transport: Any = None) -> Any:
        return PlaneClient(settings, api_key=api_key, transport=httpx2.MockTransport(handler))

    monkeypatch.setattr("app.services.upstream.PlaneClient", factory)

    result = await call(
        server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_TODO}
    )
    assert result.is_error
    text = result.content[0].text or ""
    assert STATE_TODO in text and STATE_DONE in text


async def test_a_create_whose_state_did_not_stick_is_an_error(
    server: GuardedServer, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The create response can echo the state back; the read-back is the truth."""
    from app.plane.client import PlaneClient

    original = upstream.handle

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST" and request.url.path.endswith("/issues/"):
            return httpx2.Response(201, json={"id": ISSUE, "name": "x", "state": {"id": STATE_TODO}})
        if request.method == "GET" and request.url.path.endswith(f"/issues/{ISSUE}/"):
            return httpx2.Response(200, json={"id": ISSUE, "name": "x", "state": {"id": STATE_DONE}})
        return await original(request)

    def factory(settings: Settings, *, api_key: str, transport: Any = None) -> Any:
        return PlaneClient(settings, api_key=api_key, transport=httpx2.MockTransport(handler))

    monkeypatch.setattr("app.services.upstream.PlaneClient", factory)

    result = await call(
        server, "maintainer", "create_work_item", {"project_id": PROJECT, "name": "x", "state_id": STATE_TODO}
    )
    assert result.is_error
    assert STATE_TODO in (result.content[0].text or "")


# --- module membership ---------------------------------------------------------
#
# Module membership is a relation on the module's own endpoint, not an issue
# field; Plane ignores a `module_id` in the issue body (NOTES.md F10). The tests
# below prove the second call is made, that the item is moved rather than left
# in two modules, and that a write Plane ignored is an error, not a success.


async def test_create_work_item_files_the_item_in_the_module(server: GuardedServer, upstream: Upstream) -> None:
    import json

    result = await call(
        server, "maintainer", "create_work_item", {"project_id": PROJECT, "name": "x", "module_id": MODULE}
    )
    assert not result.is_error, result.content
    assert result.structured_content is not None
    # The module is on the item the model reads back, by id and name.
    assert result.structured_content["modules"] == [{"id": MODULE, "name": "Q4 Hardening"}]
    # module_id was never sent in the issue body, only as the relation call.
    posts = [r for r in upstream.requests if r.method == "POST"]
    issue_post = next(r for r in posts if r.url.path.endswith("/issues/"))
    assert "module_id" not in json.loads(issue_post.content)
    relation_posts = [r for r in posts if "/module-issues/" in r.url.path]
    assert len(relation_posts) == 1
    assert json.loads(relation_posts[0].content) == {"issues": [ISSUE]}
    assert upstream.membership[ISSUE] == {MODULE}


async def test_update_work_item_moves_the_item_into_the_module(server: GuardedServer, upstream: Upstream) -> None:
    upstream.membership[ISSUE] = set()
    result = await call(
        server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "module_id": MODULE}
    )
    assert not result.is_error, result.content
    assert result.structured_content is not None
    assert result.structured_content["modules"] == [{"id": MODULE, "name": "Q4 Hardening"}]
    assert upstream.membership[ISSUE] == {MODULE}


async def test_update_moves_the_item_out_of_its_old_module(server: GuardedServer, upstream: Upstream) -> None:
    upstream.modules.append({"id": OLD_MODULE, "name": "Next"})
    upstream.membership[ISSUE] = {OLD_MODULE}
    for _ in range(2):
        result = await call(
            server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "module_id": MODULE}
        )
        assert not result.is_error, result.content
        assert result.structured_content["modules"] == [{"id": MODULE, "name": "Q4 Hardening"}]
    assert upstream.membership[ISSUE] == {MODULE}
    assert [request.method for request in wrote(upstream)] == ["POST", "DELETE"]


async def test_update_with_only_a_module_is_not_nothing_to_update(server: GuardedServer, upstream: Upstream) -> None:
    result = await call(
        server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "module_id": MODULE}
    )
    assert not result.is_error, result.content


async def test_a_state_only_update_still_reports_the_retained_module(server: GuardedServer, upstream: Upstream) -> None:
    """An update that does not mention the module must not look like it removed it.

    The PATCH response carries no module data; a response that echoes `modules: []`
    for an item that is in a module is the same silent lie this finding is about.
    """
    upstream.membership[ISSUE] = {MODULE}
    result = await call(
        server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "state_id": STATE_TODO}
    )
    assert not result.is_error, result.content
    assert result.structured_content is not None
    assert result.structured_content["modules"] == [{"id": MODULE, "name": "Q4 Hardening"}]
    assert upstream.membership[ISSUE] == {MODULE}


async def test_a_module_assignment_plane_ignores_is_an_error(server: GuardedServer, upstream: Upstream) -> None:
    upstream.modules.append({"id": OLD_MODULE, "name": "Next"})
    upstream.membership[ISSUE] = {OLD_MODULE}
    upstream.module_write_sticks = False
    result = await call(
        server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "module_id": MODULE}
    )
    assert result.is_error
    assert MODULE in (result.content[0].text or "")
    assert upstream.membership[ISSUE] == {OLD_MODULE}
    assert [request.method for request in wrote(upstream)] == ["POST"]


async def test_module_assignment_needs_its_own_permission(server: GuardedServer, upstream: Upstream) -> None:
    # `developer` holds work_item:update:module; a hand-built token that only
    # updates work items must be refused before Plane sees the call.
    from app.config import Token

    token = auth._current_token.set(
        Token.model_validate({"name": "editor", "permissions": ["work_item:update"], "projects": [PROJECT]})
    )
    try:
        async with Client(server) as c:
            result = await c.call_tool(
                "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "module_id": MODULE}
            )
    finally:
        auth._current_token.reset(token)
    assert result.is_error
    assert isinstance(result.content[0], TextContent)
    assert "work_item:update:module" in result.content[0].text
    assert wrote(upstream) == []


async def test_create_into_an_unknown_module_is_refused_before_creating(
    server: GuardedServer, upstream: Upstream
) -> None:
    """A bad module id must fail before the item exists, leaving no orphan."""
    unknown = "99999999-9999-9999-9999-999999999999"
    result = await call(
        server, "maintainer", "create_work_item", {"project_id": PROJECT, "name": "x", "module_id": unknown}
    )
    assert result.is_error
    assert unknown in (result.content[0].text or "")
    # Nothing was created: no POST to the issues collection.
    assert wrote(upstream) == []


async def test_update_to_an_unknown_module_refuses_the_patch_and_removals(
    server: GuardedServer, upstream: Upstream
) -> None:
    upstream.membership[ISSUE] = {MODULE}
    result = await call(
        server,
        "maintainer",
        "update_work_item",
        {"project_id": PROJECT, "issue_id": ISSUE, "module_id": OLD_MODULE, "name": "new title"},
    )
    assert result.is_error
    assert OLD_MODULE in result.content[0].text
    assert upstream.membership[ISSUE] == {MODULE}
    assert wrote(upstream) == []


@pytest.mark.parametrize("removal_status", [204, 400])
async def test_partial_move_reports_confirmed_fields_and_both_memberships(
    server: GuardedServer, upstream: Upstream, monkeypatch: pytest.MonkeyPatch, removal_status: int
) -> None:
    upstream.modules.append({"id": OLD_MODULE, "name": "Old"})
    upstream.membership[ISSUE] = {OLD_MODULE}
    original = upstream.handle

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "DELETE":
            upstream.requests.append(request)
            assert upstream.membership[ISSUE] == {MODULE, OLD_MODULE}
            return httpx2.Response(removal_status)
        return await original(request)

    monkeypatch.setattr(upstream, "handle", handler)
    result = await call(
        server,
        "maintainer",
        "update_work_item",
        {"project_id": PROJECT, "issue_id": ISSUE, "module_id": MODULE, "label_ids": [LABEL_OPS]},
    )
    assert result.is_error
    text = result.content[0].text
    assert all(
        value in text
        for value in (ISSUE, MODULE, OLD_MODULE, f"Confirmed fields: labels=['{LABEL_OPS}']", "Stored modules")
    )
    assert [request.method for request in wrote(upstream)] == ["PATCH", "POST", "DELETE"]


async def test_duplicate_membership_rows_do_not_cause_duplicate_mutations(
    server: GuardedServer, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream.modules.append({"id": OLD_MODULE, "name": "Old"})
    upstream.membership[ISSUE] = {MODULE, OLD_MODULE}
    original = upstream.handle

    async def handler(request: httpx2.Request) -> httpx2.Response:
        response = await original(request)
        if request.method == "GET" and "/module-issues/" in request.url.path:
            rows = response.json()["results"]
            return httpx2.Response(200, json=rows + rows)
        return response

    monkeypatch.setattr(upstream, "handle", handler)
    result = await call(
        server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "module_id": MODULE}
    )
    assert not result.is_error, result.content
    assert result.structured_content["modules"] == [{"id": MODULE, "name": "Q4 Hardening"}]
    assert [request.method for request in wrote(upstream)] == ["DELETE"]


@pytest.mark.parametrize(
    ("status", "message"), [(400, "Assignment"), (500, "before retrying"), (201, "verification failed")]
)
async def test_unconfirmed_destination_never_triggers_removal(
    server: GuardedServer, upstream: Upstream, monkeypatch: pytest.MonkeyPatch, status: int, message: str
) -> None:
    upstream.modules.append({"id": OLD_MODULE, "name": "Old"})
    upstream.membership[ISSUE] = {OLD_MODULE}
    original = upstream.handle
    attempted = False

    async def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempted
        if "/module-issues/" in request.url.path:
            if request.method == "POST":
                attempted = True
                upstream.requests.append(request)
                return httpx2.Response(status)
            if attempted and request.method == "GET":
                upstream.requests.append(request)
                return httpx2.Response(403)
        return await original(request)

    monkeypatch.setattr(upstream, "handle", handler)
    result = await call(
        server, "maintainer", "update_work_item", {"project_id": PROJECT, "issue_id": ISSUE, "module_id": MODULE}
    )
    assert result.is_error
    assert OLD_MODULE in result.content[0].text and message in result.content[0].text
    assert upstream.membership[ISSUE] == {OLD_MODULE}
    assert [request.method for request in wrote(upstream)] == ["POST"]


@pytest.mark.parametrize(("tool", "method"), [("create_work_item", "POST"), ("update_work_item", "PATCH")])
@pytest.mark.parametrize("missing", [False, True])
async def test_write_checks_labels_and_assignees_in_stored_item(
    server: GuardedServer, upstream: Upstream, monkeypatch: pytest.MonkeyPatch, tool: str, method: str, missing: bool
) -> None:
    original = upstream.handle

    async def handler(request: httpx2.Request) -> httpx2.Response:
        response = await original(request)
        if request.method == "GET" and request.url.path.endswith(f"/issues/{ISSUE}/"):
            row = response.json()
            row["assignees"] = [{"id": MEMBER}]
            if missing:
                del row["labels"]
            else:
                row["labels"] = []
            return httpx2.Response(200, json=row)
        return response

    monkeypatch.setattr(upstream, "handle", handler)
    result = await call(
        server,
        "maintainer",
        tool,
        {
            "project_id": PROJECT,
            "module_id": MODULE,
            "label_ids": [LABEL_OPS],
            "assignee_ids": [],
            **({"name": "file"} if method == "POST" else {"issue_id": ISSUE}),
        },
    )
    assert result.is_error
    text = result.content[0].text
    assert ISSUE in text and "assignees: stored" in text and MEMBER in text
    assert ("read-back omitted labels" if missing else f"labels: stored [], requested ['{LABEL_OPS}']") in text
    assert [request.method for request in wrote(upstream)] == [method]


@pytest.mark.parametrize(
    ("grant", "status", "delete_status", "read_status", "message"),
    [
        ("maintainer", 400, 204, 404, "Cleanup confirmed"),
        ("developer", 400, None, 200, "work_item:delete"),
        ("maintainer", 500, None, 200, "before retrying"),
        ("maintainer", 400, 403, 200, "Cleanup failed: Plane returned 403"),
        ("maintainer", 400, 204, 200, "still readable"),
        ("maintainer", 400, 204, 403, "verification failed"),
        ("maintainer", 400, 500, 404, "Cleanup confirmed"),
        ("maintainer", 400, 500, 403, "Delete verification failed"),
    ],
)
async def test_cleanup_of_a_partial_create_requires_delete_permission(
    server: GuardedServer,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
    grant: str,
    status: int,
    delete_status: int | None,
    read_status: int,
    message: str,
) -> None:
    """Recovery cannot exercise a permission the caller does not have."""
    from app.plane.client import PlaneClient

    created: list[str] = []
    deleted: list[str] = []
    original = upstream.handle

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST" and request.url.path.endswith("/issues/"):
            upstream.requests.append(request)
            created.append(ISSUE)
            return httpx2.Response(201, json={"id": ISSUE, "name": "x"})
        if "/module-issues/" in request.url.path and request.method == "POST":
            upstream.requests.append(request)
            return httpx2.Response(status, json={"detail": "relation write failed"})
        if request.method == "DELETE" and request.url.path.endswith(f"/issues/{ISSUE}/"):
            upstream.requests.append(request)
            deleted.append(ISSUE)
            assert delete_status is not None
            return httpx2.Response(delete_status)
        if request.method == "GET" and request.url.path.endswith(f"/issues/{ISSUE}/"):
            upstream.requests.append(request)
            if ISSUE in deleted:
                return httpx2.Response(read_status, json={"id": ISSUE, "name": "x"})
            return httpx2.Response(200, json={"id": ISSUE, "name": "x"})
        return await original(request)

    def factory(settings: Settings, *, api_key: str, transport: Any = None) -> Any:
        return PlaneClient(settings, api_key=api_key, transport=httpx2.MockTransport(handler))

    monkeypatch.setattr("app.services.upstream.PlaneClient", factory)
    result = await call(server, grant, "create_work_item", {"project_id": PROJECT, "name": "x", "module_id": MODULE})
    assert result.is_error
    assert created == [ISSUE]
    assert deleted == ([ISSUE] if delete_status is not None else [])
    assert ISSUE in result.content[0].text and message in result.content[0].text
    assert [request.method for request in wrote(upstream)] == ["POST", "POST"] + ["DELETE"] * len(deleted)
    if delete_status in (204, 500):
        assert [request.method for request in upstream.requests[-2:]] == ["DELETE", "GET"]


@pytest.mark.parametrize("tool", ["create_work_item", "create_comment"])
@pytest.mark.parametrize("failure", ["timeout", "503", "429", "malformed", "empty", "invalid object", "redirect"])
async def test_failed_write_is_sent_once_and_returns_a_safe_mcp_error(
    server: GuardedServer, upstream: Upstream, monkeypatch: pytest.MonkeyPatch, tool: str, failure: str
) -> None:
    private = "private upstream data"
    replies = {
        "503": httpx2.Response(503, text=private),
        "429": httpx2.Response(429, json={"detail": private}),
        "malformed": httpx2.Response(201, text=private),
        "empty": httpx2.Response(204),
        "invalid object": httpx2.Response(201, json={"name": private}),
        "redirect": httpx2.Response(307, headers={"Location": "https://private.example.test"}),
    }

    async def handler(request: httpx2.Request) -> httpx2.Response:
        upstream.requests.append(request)
        if failure == "timeout":
            raise httpx2.ReadTimeout(private)
        return replies[failure]

    monkeypatch.setattr(upstream, "handle", handler)
    args = {"project_id": PROJECT}
    if tool == "create_work_item":
        args["name"] = "Created exactly once"
    else:
        args.update(issue_id=ISSUE, comment_html="<p>Posted exactly once</p>")
    result = await call(server, "maintainer", tool, args)
    assert result.is_error
    text = result.content[0].text
    assert "private" not in text
    if failure == "429":
        assert "rate limit" in text
    else:
        assert "write may have succeeded" in text
        assert "Check Plane" in text and "before retrying" in text
    (request,) = upstream.requests
    assert request.method == "POST"
