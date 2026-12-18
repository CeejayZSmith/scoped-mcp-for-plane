"""Capture operator logs and MCP errors over the real ASGI entry point."""

import json
import logging
from pathlib import Path

import httpx2
import pytest
from conftest import AGENT_TOKEN, ISSUE, OTHER_PROJECT, OWUI_TOKEN, PROJECT, MockPlane
from mcp_http import initialize, rpc
from starlette.testclient import TestClient
from test_config import minimal_config, resolver, write_config

from app import entrypoint
from app.config import ConfigError, load_settings

KEY = "synthetic-private-plane-key"
UNKNOWN_BEARER = "unknown-synthetic-bearer"
PRIVATE_BODY = "<p>synthetic private request text</p>"
PRIVATE_UPSTREAM = "synthetic unfiltered upstream text"


def configure(
    level: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, url: str = "https://plane.example.test"
) -> None:
    config = minimal_config(grant="maintainer")
    config["plane"]["url"] = url
    config["log_level"] = logging.getLevelName(level)
    config["mcp_allowed_hosts"] = ["testserver"]
    config["tokens"]["reader"] = {
        "name": "reader",
        "token_ref": "reader",
        "grant": "observer",
        "projects": [PROJECT],
    }
    path = write_config(tmp_path, config)
    secrets = resolver(
        tmp_path, {"PLANE_KEY__AGENT": KEY, "MCP_TOKEN__open-webui": OWUI_TOKEN, "MCP_TOKEN__reader": AGENT_TOKEN}
    )
    monkeypatch.setattr(entrypoint, "load_settings", lambda: load_settings(path, resolver=secrets))


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG], ids=["info", "debug"])
def test_invalid_config_at_startup(
    level: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(level)
    configure(level, tmp_path, monkeypatch, url=f"https://{OWUI_TOKEN}:{KEY}@plane.example.test")

    with pytest.raises(ConfigError, match=r"plane\.url") as caught:
        entrypoint.factory()

    assert "action=startup outcome=invalid_config" in caplog.text
    assert any(record.levelno == logging.CRITICAL for record in caplog.records)
    for secret in (OWUI_TOKEN, AGENT_TOKEN, KEY):
        assert secret not in caplog.text + str(caught.value)


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG], ids=["info", "debug"])
def test_operator_events_and_redaction(
    level: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mock_plane: MockPlane,
) -> None:
    caplog.set_level(level)
    configure(level, tmp_path, monkeypatch)
    requests: list[httpx2.Request] = []
    mode = "write_succeeded"

    def upstream(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["X-API-Key"] == KEY
        # Mimic the dependency's DEBUG wire diagnostics with a private header.
        logging.getLogger("httpcore2.http11").debug("headers: %s", PRIVATE_UPSTREAM)
        if request.method == "GET":
            return httpx2.Response(503, text=PRIVATE_UPSTREAM, headers={"Retry-After": "0"})
        if mode == "network_failure":
            raise httpx2.ConnectError(PRIVATE_UPSTREAM, request=request)
        if mode == "write_unconfirmed":
            raise httpx2.ReadTimeout(PRIVATE_UPSTREAM, request=request)
        if mode == "plane_refused":
            return httpx2.Response(403, json={"detail": PRIVATE_UPSTREAM, "echo": request.content.decode()})
        return httpx2.Response(201, json={"id": ISSUE, "comment_html": PRIVATE_BODY})

    mock_plane(upstream, requests)
    errors: list[str] = []
    with TestClient(entrypoint.factory()) as client:
        assert client.get("/health").status_code == 200
        rejected = client.post("/mcp", headers={"authorization": f"Bearer {UNKNOWN_BEARER}"})
        assert rejected.status_code == 401
        errors.append(rejected.text)
        reader_session, reader = initialize(client, AGENT_TOKEN)
        writer_session, writer = initialize(client, OWUI_TOKEN)
        stolen = client.delete("/mcp", headers={**reader, "mcp-session-id": writer_session})
        assert stolen.status_code == 404
        errors.append(stolen.text)
        arguments = {"project_id": PROJECT, "issue_id": ISSUE, "comment_html": PRIVATE_BODY}
        denied = rpc(client, reader, "tools/call", name="create_comment", arguments=arguments)
        assert denied["result"]["isError"]
        errors.append(json.dumps(denied))
        denied = rpc(
            client, writer, "tools/call", name="create_comment", arguments={**arguments, "project_id": OTHER_PROJECT}
        )
        assert denied["result"]["isError"]
        errors.append(json.dumps(denied))
        assert not requests

        allowed = rpc(client, writer, "tools/call", name="create_comment", arguments=arguments)
        assert not allowed["result"].get("isError", False)
        for failure, message in (
            ("plane_refused", "Plane returned 403"),
            ("network_failure", "check the Plane connection"),
            ("write_unconfirmed", "The write may have succeeded"),
        ):
            mode = failure
            failed = rpc(client, writer, "tools/call", name="create_comment", arguments=arguments)
            assert failed["result"]["isError"]
            assert message in json.dumps(failed)
            errors.append(json.dumps(failed))
        failed = rpc(client, writer, "tools/call", name="list_projects", arguments={})
        assert failed["result"]["isError"]
        assert "Plane returned 503" in json.dumps(failed)
        errors.append(json.dumps(failed))
        assert client.delete("/mcp", headers=writer).status_code == 200
        assert client.delete("/mcp", headers=reader).status_code == 200

    events = [(record.levelno, record.getMessage()) for record in caplog.records if "action=" in record.getMessage()]
    expected = [
        (logging.INFO, "action=startup outcome=started"),
        (logging.WARNING, "action=authenticate outcome=denied reason='unknown_bearer'"),
        (logging.WARNING, "action=mcp_transport outcome=denied client='reader' upstream='default'"),
        (logging.WARNING, "action=create_comment outcome=denied client='reader' upstream='default'"),
        (logging.WARNING, "action=create_comment outcome=denied client='open-webui' upstream='default'"),
        (logging.INFO, "action=create_comment outcome=write_succeeded client='open-webui' upstream='default'"),
        (
            logging.WARNING,
            "action=create_comment outcome=plane_refused client='open-webui' upstream='default' status=403",
        ),
        (logging.WARNING, "action=create_comment outcome=network_failure client='open-webui' upstream='default'"),
        (logging.WARNING, "action=create_comment outcome=write_unconfirmed client='open-webui' upstream='default'"),
    ]
    if level == logging.DEBUG:
        expected.extend(
            (
                logging.DEBUG,
                "action=plane_read outcome=retrying client='open-webui' upstream='default' "
                f"status=503 reason='upstream_failure' attempt={attempt} delay_seconds=0.0",
            )
            for attempt in (1, 2)
        )
    expected.append(
        (
            logging.WARNING,
            "action=list_projects outcome=upstream_failure client='open-webui' upstream='default' status=503",
        )
    )
    assert events == expected
    assert not any(record.name == "mcp.server.mcpserver.server" for record in caplog.records)
    assert [request.method for request in requests] == ["POST"] * 4 + ["GET"] * 3
    combined = caplog.text + "\n".join(errors)
    for private in (
        OWUI_TOKEN,
        AGENT_TOKEN,
        UNKNOWN_BEARER,
        KEY,
        reader_session,
        writer_session,
        PRIVATE_BODY,
        PRIVATE_UPSTREAM,
    ):
        assert private not in combined
