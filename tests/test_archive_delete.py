"""Verify the REST route and read-back for each work-item lifecycle operation."""

from typing import Any

import httpx2
import pytest
from conftest import ISSUE, ITEM_PATH, OWUI_TOKEN, PROJECT, PROJECT_PATH, MockPlane, request_trace, settings
from mcp_http import initialize, rpc
from starlette.testclient import TestClient

from app.main import create_app

ARCHIVE_PATH = f"{ITEM_PATH}archive/"


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(settings()), base_url="http://localhost:8000")


@pytest.mark.parametrize(
    ("tool", "method", "path", "stored", "expected"),
    [
        ("archive_work_item", "POST", ARCHIVE_PATH, {"archived_at": "2026-12-10"}, {"archived_at": "2026-12-10"}),
        ("restore_archived_work_item", "DELETE", ARCHIVE_PATH, {"archived_at": None}, {"archived_at": None}),
        ("delete_work_item", "DELETE", ITEM_PATH, None, {"deleted": True}),
    ],
)
def test_lifecycle_tool_sends_one_exact_mutation_and_confirms_the_item(
    client: TestClient,
    mock_plane: MockPlane,
    tool: str,
    method: str,
    path: str,
    stored: dict[str, Any] | None,
    expected: dict[str, Any],
) -> None:
    seen: list[httpx2.Request] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        if request.method != "GET":
            return httpx2.Response(204)
        if stored is None:
            return httpx2.Response(404)
        return httpx2.Response(200, json={"id": ISSUE, **stored})

    mock_plane(reply, seen)
    with client:
        _, headers = initialize(client, OWUI_TOKEN)
        result = rpc(client, headers, "tools/call", name=tool, arguments={"project_id": PROJECT, "issue_id": ISSUE})
    assert not result["result"].get("isError"), result
    body = result["result"]["structuredContent"]
    assert body["id"] == ISSUE
    assert {key: body[key] for key in expected} == expected
    assert request_trace(seen) == [(method, path), ("GET", ITEM_PATH)]


@pytest.mark.parametrize(
    ("tool", "method", "path", "status", "stored", "message"),
    [
        ("delete_work_item", "DELETE", ITEM_PATH, 200, {}, "still readable"),
        ("archive_work_item", "POST", ARCHIVE_PATH, 200, {"archived_at": None}, "still active"),
        ("restore_archived_work_item", "DELETE", ARCHIVE_PATH, 200, {"archived_at": "2026-12-10"}, "still archived"),
        ("restore_archived_work_item", "DELETE", ARCHIVE_PATH, 200, {}, "did not establish its archive status"),
        ("archive_work_item", "POST", ARCHIVE_PATH, 200, {"archived_at": " "}, "did not establish its archive status"),
        ("archive_work_item", "POST", ARCHIVE_PATH, 404, {}, "verification failed"),
    ],
)
def test_lifecycle_read_back_must_establish_the_requested_outcome(
    client: TestClient,
    mock_plane: MockPlane,
    tool: str,
    method: str,
    path: str,
    status: int,
    stored: dict[str, Any],
    message: str,
) -> None:
    seen: list[httpx2.Request] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        if request.method != "GET":
            return httpx2.Response(204)
        return httpx2.Response(status, json={"id": ISSUE, **stored})

    mock_plane(reply, seen)
    with client:
        _, headers = initialize(client, OWUI_TOKEN)
        result = rpc(client, headers, "tools/call", name=tool, arguments={"project_id": PROJECT, "issue_id": ISSUE})
    assert result["result"]["isError"]
    text = result["result"]["content"][0]["text"]
    assert ISSUE in text and message in text
    assert request_trace(seen) == [(method, path), ("GET", ITEM_PATH)]


@pytest.mark.parametrize(
    ("tool", "method", "path", "status", "message"),
    [
        ("archive_work_item", "POST", ARCHIVE_PATH, 400, "completed or cancelled"),
        *[
            (tool, method, path, status, "does not expose work item archive operations in REST v1")
            for tool, method, path in (
                ("list_archived_work_items", "GET", f"{PROJECT_PATH}archived-issues/"),
                ("archive_work_item", "POST", ARCHIVE_PATH),
                ("restore_archived_work_item", "DELETE", ARCHIVE_PATH),
            )
            for status in (404, 405)
        ],
    ],
)
def test_archive_rejection_has_no_fallback_and_redacts_upstream_body(
    client: TestClient,
    mock_plane: MockPlane,
    tool: str,
    method: str,
    path: str,
    status: int,
    message: str,
) -> None:
    seen: list[httpx2.Request] = []
    private = "private upstream details"

    def reply(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"error": private})

    mock_plane(reply, seen)
    arguments = {"project_id": PROJECT}
    if method != "GET":
        arguments["issue_id"] = ISSUE
    with client:
        _, headers = initialize(client, OWUI_TOKEN)
        result = rpc(client, headers, "tools/call", name=tool, arguments=arguments)
    assert result["result"]["isError"]
    text = result["result"]["content"][0]["text"]
    assert str(status) in text and message in text
    assert private not in str(result)
    assert request_trace(seen) == [(method, path)]
