"""Client tests against `httpx2.MockTransport`.

These prove the wire format: the `Host` header Plane's proxy routes on, the
per-consumer API key, the endpoint path chosen in one place, cursor continuation,
retry behaviour and error mapping. No network.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from pydantic import ValidationError

from app.config import ConsumerProfile, Settings
from app.plane.client import PROJECTS, WORK_ITEMS, PlaneClient
from app.plane.errors import PlaneAuthError, PlaneNotFound, PlaneRateLimited, PlaneUpstreamError

PROJECT = "11111111-1111-4111-8111-111111111111"
TOKEN = "tok_owui_" + "a" * 40


def settings(**overrides: Any) -> Settings:
    kwargs: dict[str, Any] = {
        "_env_file": None,
        "plane_allowed_projects": [PROJECT],
        "plane_consumers": {
            TOKEN: {
                "name": "open-webui",
                "profile": "read-write",
                "plane_key": "plane-key-owui",
                "projects": [PROJECT],
            }
        },
        "request_retries": 2,
        **overrides,
    }
    return Settings(**kwargs)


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


async def test_host_header_and_api_key_are_sent() -> None:
    plane, recorder = client(lambda i, req: json_response(200, {"results": [], "next_page_results": False}))
    await plane.list_projects()
    await plane.aclose()
    request = recorder.requests[0]
    assert request.headers["host"] == "plane.example.com"
    assert request.headers["x-api-key"] == "plane-key-owui"


async def test_path_uses_the_single_documented_spelling() -> None:
    plane, recorder = client(lambda i, req: json_response(200, {"results": [], "next_page_results": False}))
    await plane.list_projects()
    await plane.aclose()
    assert PROJECTS == "/projects/"
    assert recorder.requests[0].url.path == "/api/v1/workspaces/example/projects/"


async def test_work_items_path() -> None:
    plane, recorder = client(lambda i, req: json_response(200, {"results": [], "next_page_results": False}))
    await plane.list_work_items(PROJECT)
    await plane.aclose()
    assert WORK_ITEMS == "/projects/{project_id}/issues/"
    assert recorder.requests[0].url.path == f"/api/v1/workspaces/example/projects/{PROJECT}/issues/"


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


def test_consumer_profile_is_frozen() -> None:
    consumer = ConsumerProfile.model_validate(
        {"name": "x", "profile": "read-only", "plane_key": "k", "projects": [PROJECT]}
    )
    with pytest.raises(ValidationError):
        consumer.profile = "read-write"
