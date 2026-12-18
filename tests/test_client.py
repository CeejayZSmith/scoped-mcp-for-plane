"""Client tests against `httpx2.MockTransport`.

These prove the wire format: the `Host` header Plane's proxy routes on, the
per-upstream API key, the endpoint path chosen in one place, cursor continuation,
retry behaviour and error mapping. No network.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from conftest import PROJECT
from conftest import settings as base_settings
from pydantic import ValidationError

from app.config import Settings, Token
from app.plane.client import PROJECTS, WORK_ITEMS, PlaneClient
from app.plane.errors import PlaneAuthError, PlaneNotFound, PlaneRateLimited, PlaneUpstreamError


def settings(**overrides: Any) -> Settings:
    """Client settings sharing the common token table, with a known key."""
    table = {"tok_owui_" + "a" * 40: {"name": "open-webui", "grant": "maintainer", "projects": [PROJECT]}}
    return base_settings(tokens=table, **{"request_retries": 2, **overrides})


class Recorder(httpx2.AsyncBaseTransport):
    """An httpx2 transport that records requests and replies from a handler."""

    def __init__(self, handler: Any) -> None:
        self.requests: list[httpx2.Request] = []
        self._handler = handler

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        request.read()
        self.requests.append(request)
        response: httpx2.Response = self._handler(len(self.requests) - 1, request)
        await response.aread()
        return response


def json_response(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx2.Response:
    return httpx2.Response(status, json=body, headers=headers)


def client(handler: Any, *, retries: int = 2) -> tuple[PlaneClient, Recorder]:
    recorder = Recorder(handler)
    return (
        PlaneClient(settings(request_retries=retries), api_key="plane-key-owui", transport=recorder),
        recorder,
    )


# --- wire format -------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "override", "host"),
    [
        ("https://api.plane.so/", None, "api.plane.so"),
        ("https://plane.example.test:8443", None, "plane.example.test:8443"),
        ("http://[::1]:8080/", None, "[::1]:8080"),
        ("http://gateway:8080", "plane.example.test:9443", "plane.example.test:9443"),
    ],
)
async def test_origin_and_virtual_host(url: str, override: str | None, host: str) -> None:
    config = settings(plane_base_url=url, plane_workspace_slug="team-1", plane_host_header=override)
    recorder = Recorder(lambda *_: json_response(200, {"results": [], "next_page_results": False}))
    async with PlaneClient(config, api_key="test-key", transport=recorder) as plane:
        await plane.list_projects()
    (request,) = recorder.requests
    assert str(request.url).split("?")[0] == url.rstrip("/") + "/api/v1/workspaces/team-1/projects/"
    assert request.headers["host"] == host
    assert host not in config.plane_mcp_allowed_hosts


async def test_host_header_and_api_key_are_sent() -> None:
    plane, recorder = client(lambda i, req: json_response(200, {"results": [], "next_page_results": False}))
    await plane.list_projects()
    await plane.aclose()
    request = recorder.requests[0]
    assert request.url.host == "api.example.test"
    assert request.headers["host"] == "tenant.example.test"
    assert request.headers["x-api-key"] == "plane-key-owui"


@pytest.mark.parametrize("status", [200, 403, 503])
async def test_connection_check_is_bounded_and_redacts_failures(
    status: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app import check

    body = {"results": [], "next_page_results": True, "error": "private"}
    recorder = Recorder(lambda *_: json_response(status, body))
    monkeypatch.setattr(
        check, "PlaneClient", lambda cfg, api_key: PlaneClient(cfg, api_key=api_key, transport=recorder)
    )
    assert await check.check(settings()) is (status == 200)
    (request,) = recorder.requests
    assert request.url.params["per_page"] == "1"
    captured = capsys.readouterr()
    assert "private" not in captured.err + captured.out
    if status != 200:
        assert str(status) in captured.err


async def test_path_uses_the_single_documented_spelling() -> None:
    plane, recorder = client(lambda i, req: json_response(200, {"results": [], "next_page_results": False}))
    await plane.list_projects()
    await plane.aclose()
    assert PROJECTS == "/projects/"
    assert recorder.requests[0].url.path == "/api/v1/workspaces/demo/projects/"


async def test_work_items_path() -> None:
    plane, recorder = client(lambda i, req: json_response(200, {"results": [], "next_page_results": False}))
    await plane.list_work_items(PROJECT)
    await plane.aclose()
    assert WORK_ITEMS == "/projects/{project_id}/issues/"
    assert recorder.requests[0].url.path == f"/api/v1/workspaces/demo/projects/{PROJECT}/issues/"


async def test_list_follows_cursors_over_the_wire() -> None:
    pages = [
        {"results": [{"id": "a"}], "next_cursor": "2:1:0", "next_page_results": True},
        {"results": [{"id": "b"}], "next_cursor": "", "next_page_results": False},
    ]
    plane, recorder = client(lambda i, req: json_response(200, pages[i]))
    rows = await plane.list_projects()
    await plane.aclose()
    assert [row["id"] for row in rows] == ["a", "b"]
    assert recorder.requests[0].url.params.get("cursor") is None
    assert recorder.requests[1].url.params.get("cursor") == "2:1:0"


async def test_per_page_never_exceeds_the_maximum() -> None:
    plane, recorder = client(lambda i, req: json_response(200, {"results": [], "next_page_results": False}))
    await plane.list_projects()
    await plane.aclose()
    assert recorder.requests[0].url.params.get("per_page") == "100"


# --- error mapping ------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, PlaneAuthError),
        (403, PlaneAuthError),
        (404, PlaneNotFound),
        (429, PlaneRateLimited),
        (418, PlaneUpstreamError),
    ],
)
async def test_status_codes_map_to_typed_errors(status: int, expected: type[PlaneUpstreamError]) -> None:
    plane, _ = client(lambda i, req: json_response(status, {"detail": "nope"}), retries=0)
    with pytest.raises(expected):
        await plane.list_projects()
    await plane.aclose()


async def test_error_message_prefers_detail() -> None:
    plane, _ = client(lambda i, req: json_response(400, {"detail": "bad thing"}), retries=0)
    with pytest.raises(PlaneUpstreamError, match="bad thing"):
        await plane.list_projects()
    await plane.aclose()


async def test_transient_errors_are_retried_then_succeed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr("app.plane.client.asyncio.sleep", no_sleep)

    def handler(index: int, request: httpx2.Request) -> httpx2.Response:
        if index == 0:
            return json_response(503, {"detail": "starting"})
        return json_response(200, {"results": [{"id": "a"}], "next_page_results": False})

    plane, recorder = client(handler)
    rows = await plane.list_projects()
    await plane.aclose()
    assert [row["id"] for row in rows] == ["a"]
    assert len(recorder.requests) == 2


async def test_retry_budget_is_respected(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr("app.plane.client.asyncio.sleep", no_sleep)
    plane, recorder = client(lambda i, req: json_response(502, {"detail": "bad gateway"}))
    with pytest.raises(PlaneUpstreamError):
        await plane.list_projects()
    await plane.aclose()
    # initial attempt + request_retries (2)
    assert len(recorder.requests) == 3


async def test_retry_after_header_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("app.plane.client.asyncio.sleep", fake_sleep)

    def handler(index: int, request: httpx2.Request) -> httpx2.Response:
        if index == 0:
            return json_response(429, {"detail": "slow down"}, headers={"retry-after": "3"})
        return json_response(200, {"results": [], "next_page_results": False})

    plane, _ = client(handler)
    await plane.list_projects()
    await plane.aclose()
    assert slept == [3.0]


# --- writes -------------------------------------------------------------------


async def test_create_work_item_posts_json() -> None:
    def handler(index: int, request: httpx2.Request) -> httpx2.Response:
        return json_response(201, {"id": "new-id", "name": json.loads(request.content)["name"]})

    plane, recorder = client(handler)
    result = await plane.create_work_item(PROJECT, {"name": "Switch to Caddy"})
    await plane.aclose()
    assert recorder.requests[0].method == "POST"
    assert result["id"] == "new-id"


async def test_update_work_item_patches() -> None:
    plane, recorder = client(lambda i, req: json_response(200, {"id": "i1"}))
    await plane.update_work_item(PROJECT, "i1", {"name": "renamed"})
    await plane.aclose()
    assert recorder.requests[0].method == "PATCH"
    assert recorder.requests[0].url.path.endswith(f"/projects/{PROJECT}/issues/i1/")


async def test_create_comment_posts() -> None:
    plane, recorder = client(lambda i, req: json_response(201, {"id": "c1"}))
    await plane.create_comment(PROJECT, "i1", {"comment_html": "<p>done</p>"})
    await plane.aclose()
    assert recorder.requests[0].method == "POST"
    assert recorder.requests[0].url.path.endswith(f"/projects/{PROJECT}/issues/i1/comments/")


def test_token_is_frozen() -> None:
    token = Token.model_validate({"name": "x", "grant": "observer", "projects": [PROJECT]})
    with pytest.raises(ValidationError):
        token.grant = "maintainer"


# --- module membership rows ----------------------------------------------------
#
# Plane's module-issues list has been seen in two shapes: relation rows that
# carry the issue under `issue`, and work-item rows whose own `id` is the issue.
# Reading only the first makes a working write look broken (NOTES.md F10).


async def test_module_member_ids_are_read_from_relation_rows() -> None:
    body = {"results": [{"id": "rel-1", "module": "m", "issue": "i1"}], "next_page_results": False}
    plane, _ = client(lambda i, req: json_response(200, body))
    ids = await plane.list_module_work_item_ids(PROJECT, "m")
    await plane.aclose()
    assert ids == ["i1"]


async def test_module_member_ids_are_read_from_work_item_rows() -> None:
    body = {"results": [{"id": "i1", "name": "item"}], "next_page_results": False}
    plane, _ = client(lambda i, req: json_response(200, body))
    ids = await plane.list_module_work_item_ids(PROJECT, "m")
    await plane.aclose()
    assert ids == ["i1"]


async def test_module_member_ids_accept_an_expanded_issue_object() -> None:
    body = {"results": [{"id": "rel-1", "issue": {"id": "i1", "name": "item"}}], "next_page_results": False}
    plane, _ = client(lambda i, req: json_response(200, body))
    ids = await plane.list_module_work_item_ids(PROJECT, "m")
    await plane.aclose()
    assert ids == ["i1"]
