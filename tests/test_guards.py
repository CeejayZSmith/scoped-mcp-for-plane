"""Tests for configuration parsing and the security rules it enforces.

Everything here is offline: no network, no real Plane instance.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import ValidationError
from starlette.types import Receive, Scope, Send

from app import auth
from app.config import ConfigError, ConsumerProfile, Settings, load_settings
from app.plane.errors import ProjectNotAllowed, StateGroupForbidden, WriteNotAllowed

PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT = "ffffffff-0000-0000-0000-000000000000"

OWUI_TOKEN = "tok_owui_" + "a" * 40
AGENT_TOKEN = "tok_agent_" + "b" * 40


def env(**overrides: object) -> dict[str, object]:
    """A complete, valid environment. Override single keys to break one thing."""
    base: dict[str, object] = {
        "plane_allowed_projects": [PROJECT],
        "plane_consumers": {
            OWUI_TOKEN: {
                "name": "open-webui",
                "profile": "read-write",
                "plane_key": "plane-key-owui",
                "projects": [PROJECT],
            },
            AGENT_TOKEN: {
                "name": "readonly-agent",
                "profile": "read-only",
                "plane_key": "plane-key-agent",
                "projects": [PROJECT, OTHER_PROJECT],
            },
        },
    }
    base.update(overrides)
    return base


def make_settings(**overrides: object) -> Settings:
    # _env_file=None stops the developer's own .env leaking into tests.
    kwargs: dict[str, Any] = {"_env_file": None, **env(**overrides)}
    return Settings(**kwargs)


# --- fail closed -------------------------------------------------------------


def test_missing_allowlist_aborts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("PLANE_ALLOWED_PROJECTS", "PLANE_CONSUMERS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="plane_allowed_projects"):
        load_settings()


def test_missing_consumers_aborts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLANE_ALLOWED_PROJECTS", json.dumps([PROJECT]))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="plane_consumers"):
        load_settings()


def test_empty_allowlist_is_not_everything() -> None:
    with pytest.raises(ValidationError, match="plane_allowed_projects"):
        make_settings(plane_allowed_projects=[])


def test_withdrawn_shared_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="PLANE_API_KEY is not supported"):
        make_settings(plane_api_key="a-shared-key")


def test_short_bearer_token_is_rejected() -> None:
    with pytest.raises(ValidationError, match="shorter than 32 characters"):
        make_settings(
            plane_consumers={"shorty": {"name": "x", "profile": "read-only", "plane_key": "k", "projects": [PROJECT]}}
        )


def test_consumer_with_disjoint_projects_is_rejected() -> None:
    with pytest.raises(ValidationError, match="intersection is empty"):
        make_settings(
            plane_consumers={
                OWUI_TOKEN: {
                    "name": "x",
                    "profile": "read-only",
                    "plane_key": "k",
                    "projects": [OTHER_PROJECT],
                }
            }
        )


def test_unknown_profile_is_rejected() -> None:
    with pytest.raises(ValidationError, match="profile"):
        make_settings(
            plane_consumers={OWUI_TOKEN: {"name": "x", "profile": "admin", "plane_key": "k", "projects": [PROJECT]}}
        )


# --- project allowlist -------------------------------------------------------


def test_project_allowlist_is_the_intersection() -> None:
    s = make_settings()
    agent = s.consumer_for_token(AGENT_TOKEN)
    assert agent is not None
    # The agent names TWO projects but the global allowlist permits one.
    assert s.allowed_projects_for(agent) == {PROJECT}


def test_project_outside_allowlist_is_refused() -> None:
    s = make_settings()
    owui = s.consumer_for_token(OWUI_TOKEN)
    assert owui is not None
    s.check_project(owui, PROJECT)
    with pytest.raises(ProjectNotAllowed):
        s.check_project(owui, OTHER_PROJECT)


# --- profiles ----------------------------------------------------------------


def test_read_only_consumer_cannot_write() -> None:
    s = make_settings()
    agent = s.consumer_for_token(AGENT_TOKEN)
    assert agent is not None
    assert not agent.can_write
    with pytest.raises(WriteNotAllowed):
        s.check_can_write(agent)


def test_read_write_consumer_can_write() -> None:
    s = make_settings()
    owui = s.consumer_for_token(OWUI_TOKEN)
    assert owui is not None
    assert owui.can_write
    s.check_can_write(owui)


# --- state gate --------------------------------------------------------------


def test_forbidden_state_group_is_refused_by_default() -> None:
    s = make_settings()
    with pytest.raises(StateGroupForbidden, match="completed"):
        s.check_state_group("completed")
    s.check_state_group("unstarted")
    s.check_state_group("started")


def test_forbidden_state_groups_are_configurable() -> None:
    s = make_settings(plane_forbidden_state_groups=["completed", "cancelled"])
    with pytest.raises(StateGroupForbidden):
        s.check_state_group("cancelled")


# --- bearer verification -----------------------------------------------------


class RecordingApp:
    def __init__(self) -> None:
        self.calls = 0
        self.seen_consumer: ConsumerProfile | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
            return
        self.calls += 1
        self.seen_consumer = auth.current_consumer()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


async def call_middleware(
    app: RecordingApp,
    settings: Settings,
    headers: dict[str, str],
    session_id: str | None = None,
    sessions: auth.SessionOwners | None = None,
) -> tuple[httpx2.Response, auth.SessionOwners]:
    from starlette.testclient import TestClient

    if sessions is None:
        sessions = auth.SessionOwners()
    wrapped = auth.BearerAuthMiddleware(app, settings=settings, sessions=sessions)

    hdrs = dict(headers)
    if session_id is not None:
        hdrs["mcp-session-id"] = session_id

    with TestClient(wrapped, base_url="http://plane-mcp") as client:
        response = client.get("/mcp", headers=hdrs)
    return response, sessions


async def delete_session(
    settings: Settings, headers: dict[str, str], session_id: str, sessions: auth.SessionOwners
) -> httpx2.Response:
    from starlette.testclient import TestClient

    app = RecordingApp()
    wrapped = auth.BearerAuthMiddleware(app, settings=settings, sessions=sessions)
    with TestClient(wrapped, base_url="http://plane-mcp") as client:
        return client.delete("/mcp", headers={**headers, "mcp-session-id": session_id})


async def test_no_token_is_401() -> None:
    app = RecordingApp()
    response, _ = await call_middleware(app, make_settings(), {})
    assert response.status_code == 401
    assert app.calls == 0


async def test_unknown_token_is_401() -> None:
    app = RecordingApp()
    response, _ = await call_middleware(app, make_settings(), {"authorization": "Bearer nope"})
    assert response.status_code == 401
    assert app.calls == 0


async def test_valid_token_reaches_app_with_identity() -> None:
    app = RecordingApp()
    response, _ = await call_middleware(app, make_settings(), {"authorization": f"Bearer {AGENT_TOKEN}"})
    assert response.status_code == 200
    assert app.seen_consumer is not None
    assert app.seen_consumer.name == "readonly-agent"


async def test_identity_does_not_leak_to_the_next_request() -> None:
    app = RecordingApp()
    settings = make_settings()
    await call_middleware(app, settings, {"authorization": f"Bearer {AGENT_TOKEN}"})
    assert auth.current_consumer() is None


async def test_session_hijack_by_another_token_is_refused() -> None:
    """F2: a second consumer must not reuse the first consumer's session id."""
    app = RecordingApp()
    settings = make_settings()
    response, sessions = await call_middleware(
        app, settings, {"authorization": f"Bearer {OWUI_TOKEN}"}, session_id="session-1"
    )
    assert response.status_code == 200
    assert sessions.owner("session-1") is not None

    hijack = RecordingApp()
    response, _ = await call_middleware(
        hijack,
        settings,
        {"authorization": f"Bearer {AGENT_TOKEN}"},
        session_id="session-1",
        sessions=sessions,
    )
    assert response.status_code == 404
    assert hijack.calls == 0


async def test_deleting_a_session_releases_its_owner() -> None:
    settings = make_settings()
    _, sessions = await call_middleware(
        RecordingApp(), settings, {"authorization": f"Bearer {OWUI_TOKEN}"}, session_id="session-2"
    )
    assert sessions.owner("session-2") is not None
    await delete_session(settings, {"authorization": f"Bearer {OWUI_TOKEN}"}, "session-2", sessions)
    assert sessions.owner("session-2") is None
