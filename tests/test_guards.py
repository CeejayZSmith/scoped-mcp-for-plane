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
from app.config import GRANTS, PERMISSIONS, ConfigError, Settings, Token, load_settings
from app.plane.errors import PermissionDenied, ProjectNotAllowed, StateGroupForbidden

PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT = "ffffffff-0000-0000-0000-000000000000"

OWUI_TOKEN = "tok_owui_" + "a" * 40
AGENT_TOKEN = "tok_agent_" + "b" * 40


def tokens(**overrides: object) -> dict[str, Any]:
    """A complete, valid PLANE_TOKENS object. Override pieces to break one thing."""
    base: dict[str, Any] = {
        "upstreams": {"default": {"plane_key": "plane-key"}, "review": {"plane_key": "review-key"}},
        "tokens": {
            OWUI_TOKEN: {"name": "open-webui", "grant": "maintainer", "projects": [PROJECT]},
            AGENT_TOKEN: {"name": "readonly-agent", "grant": "observer", "projects": [PROJECT, OTHER_PROJECT]},
        },
    }
    base.update(overrides)
    return base


def env(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "plane_allowed_projects": [PROJECT],
        "plane_tokens": tokens(),
    }
    base.update(overrides)
    return base


def make_settings(**overrides: object) -> Settings:
    # _env_file=None stops the developer's own .env leaking into tests.
    kwargs: dict[str, Any] = {"_env_file": None, **env(**overrides)}
    return Settings(**kwargs)


def make_token(**overrides: object) -> Token:
    fields: dict[str, Any] = {"name": "x", "projects": [PROJECT]}
    fields.update(overrides)
    # A grant is the default; passing `permissions` replaces it rather than
    # relying on "exactly one of" to reject the helper's own default.
    if "permissions" not in fields and "grant" not in fields:
        fields["grant"] = "observer"
    elif "permissions" in fields:
        fields.pop("grant", None)
    return Token.model_validate(fields)


# --- fail closed -------------------------------------------------------------


def test_missing_allowlist_aborts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("PLANE_ALLOWED_PROJECTS", "PLANE_TOKENS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="plane_allowed_projects"):
        load_settings()


def test_missing_tokens_aborts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLANE_ALLOWED_PROJECTS", json.dumps([PROJECT]))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="plane_tokens"):
        load_settings()


def test_empty_allowlist_is_not_everything() -> None:
    with pytest.raises(ValidationError, match="plane_allowed_projects"):
        make_settings(plane_allowed_projects=[])


def test_withdrawn_shared_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="PLANE_API_KEY is not supported"):
        make_settings(plane_api_key="a-shared-key")


def test_short_bearer_token_is_rejected() -> None:
    with pytest.raises(ValidationError, match="shorter than 32 characters"):
        make_settings(plane_tokens=tokens(tokens={"shorty": {"name": "x", "grant": "observer", "projects": [PROJECT]}}))


def test_token_with_disjoint_projects_is_rejected() -> None:
    with pytest.raises(ValidationError, match="intersection is empty"):
        make_settings(
            plane_tokens=tokens(tokens={OWUI_TOKEN: {"name": "x", "grant": "observer", "projects": [OTHER_PROJECT]}})
        )


def test_flat_consumer_table_is_a_hard_break() -> None:
    """The withdrawn `{token: {profile, plane_key}}` shape must not be translated."""
    flat = {OWUI_TOKEN: {"name": "x", "profile": "read-write", "plane_key": "k", "projects": [PROJECT]}}
    with pytest.raises(ValidationError, match="no longer supported"):
        make_settings(plane_tokens=flat)


def test_unknown_permission_is_rejected() -> None:
    with pytest.raises(ValidationError, match="Input should be 'project:list'"):
        make_settings(
            plane_tokens=tokens(
                tokens={OWUI_TOKEN: {"name": "x", "permissions": ["work_item:fly"], "projects": [PROJECT]}}
            )
        )


def test_unknown_grant_is_rejected() -> None:
    with pytest.raises(ValidationError, match="grant"):
        make_settings(plane_tokens=tokens(tokens={OWUI_TOKEN: {"name": "x", "grant": "admin", "projects": [PROJECT]}}))


def test_empty_permission_list_is_rejected() -> None:
    with pytest.raises(ValidationError, match="empty permission list"):
        make_settings(plane_tokens=tokens(tokens={OWUI_TOKEN: {"name": "x", "permissions": [], "projects": [PROJECT]}}))


def test_grant_and_permissions_together_are_rejected() -> None:
    """No role + custom-permissions combination logic exists."""
    with pytest.raises(ValidationError, match="exactly one of 'grant' or 'permissions'"):
        make_settings(
            plane_tokens=tokens(
                tokens={
                    OWUI_TOKEN: {
                        "name": "x",
                        "grant": "observer",
                        "permissions": ["work_item:list"],
                        "projects": [PROJECT],
                    }
                }
            )
        )


def test_token_with_neither_grant_nor_permissions_is_rejected() -> None:
    with pytest.raises(ValidationError, match="exactly one of 'grant' or 'permissions'"):
        make_settings(plane_tokens=tokens(tokens={OWUI_TOKEN: {"name": "x", "projects": [PROJECT]}}))


def test_token_without_upstream_needs_a_default_upstream() -> None:
    with pytest.raises(ValidationError, match="named 'default'"):
        make_settings(
            plane_tokens=tokens(
                upstreams={"owui": {"plane_key": "k"}},
                tokens={OWUI_TOKEN: {"name": "x", "grant": "observer", "projects": [PROJECT]}},
            )
        )


def test_undefined_upstream_reference_is_rejected() -> None:
    with pytest.raises(ValidationError, match="undefined upstreams: nope"):
        make_settings(
            plane_tokens=tokens(
                tokens={OWUI_TOKEN: {"name": "x", "grant": "observer", "upstream": "nope", "projects": [PROJECT]}}
            )
        )


def test_blank_plane_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="plane_key must not be blank"):
        make_settings(plane_tokens=tokens(upstreams={"default": {"plane_key": "  "}}))


def test_no_upstreams_is_rejected() -> None:
    with pytest.raises(ValidationError, match="upstreams"):
        make_settings(
            plane_tokens=tokens(
                upstreams={},
                tokens={OWUI_TOKEN: {"name": "x", "grant": "observer", "upstream": "default", "projects": [PROJECT]}},
            )
        )


def test_no_tokens_is_rejected() -> None:
    with pytest.raises(ValidationError, match="tokens"):
        make_settings(plane_tokens=tokens(tokens={}))


# --- permission dependencies -------------------------------------------------


@pytest.mark.parametrize(
    ("permission", "missing"),
    [
        ("work_item:update:state", "work_item:update"),
        ("work_item:update:priority", "work_item:update"),
        ("work_item:update:labels", "work_item:update"),
        ("work_item:update:module", "work_item:update"),
        ("state:set-completed", "work_item:update:state"),
        ("work_item:assign", "work_item:create"),
    ],
)
def test_a_dependent_permission_without_its_base_is_rejected(permission: str, missing: str) -> None:
    with pytest.raises(ValidationError, match=missing):
        make_token(permissions=[permission])


def test_every_grant_is_internally_consistent_and_known() -> None:
    for name, permissions in GRANTS.items():
        assert permissions, name
        assert permissions <= PERMISSIONS, name
        make_token(grant=name)  # raises if a dependency is broken


def test_planner_cannot_start_or_close_work() -> None:
    planner = GRANTS["planner"]
    assert "work_item:create" in planner
    assert "work_item:assign" in planner
    assert "work_item:update:state" not in planner
    assert "work_item:delete" not in planner


def test_reviewer_can_complete_but_cannot_create_or_delete() -> None:
    reviewer = GRANTS["reviewer"]
    assert "state:set-completed" in reviewer
    assert "work_item:create" not in reviewer
    assert "work_item:delete" not in reviewer


def test_only_maintainer_deletes() -> None:
    assert {name for name, permissions in GRANTS.items() if "work_item:delete" in permissions} == {"maintainer"}


# --- resolution --------------------------------------------------------------


def test_grant_resolves_to_its_permission_set() -> None:
    token = make_token(grant="developer")
    assert token.effective_permissions == GRANTS["developer"]
    assert token.can("work_item:update")
    assert not token.can("work_item:delete")


def test_explicit_permissions_are_taken_verbatim() -> None:
    token = make_token(permissions=["project:list", "work_item:list"])
    assert token.effective_permissions == frozenset({"project:list", "work_item:list"})
    assert not token.can("work_item:get")


def test_tokens_share_an_upstream() -> None:
    s = make_settings()
    owui = s.token_for(OWUI_TOKEN)
    agent = s.token_for(AGENT_TOKEN)
    assert owui is not None and agent is not None
    assert s.upstream_for(owui) is s.upstream_for(agent)


def test_unknown_bearer_is_none() -> None:
    assert make_settings().token_for("not-a-token") is None


# --- project allowlist -------------------------------------------------------


def test_project_allowlist_is_the_intersection() -> None:
    s = make_settings()
    agent = s.token_for(AGENT_TOKEN)
    assert agent is not None
    # The agent names TWO projects but the global allowlist permits one.
    assert s.allowed_projects_for(agent) == {PROJECT}


def test_project_outside_allowlist_is_refused() -> None:
    s = make_settings()
    owui = s.token_for(OWUI_TOKEN)
    assert owui is not None
    s.check_project(owui, PROJECT)
    with pytest.raises(ProjectNotAllowed):
        s.check_project(owui, OTHER_PROJECT)


# --- permissions -------------------------------------------------------------


def test_missing_permission_is_refused() -> None:
    s = make_settings()
    agent = s.token_for(AGENT_TOKEN)
    assert agent is not None
    with pytest.raises(PermissionDenied, match="work_item:create"):
        s.check_can(agent, "work_item:create")


def test_held_permission_passes() -> None:
    s = make_settings()
    owui = s.token_for(OWUI_TOKEN)
    assert owui is not None
    s.check_can(owui, "work_item:create")


# --- state gate --------------------------------------------------------------


def test_forbidden_state_group_is_refused_by_default() -> None:
    s = make_settings()
    owui = s.token_for(OWUI_TOKEN)
    assert owui is not None
    upstream = s.upstream_for(owui)
    with pytest.raises(StateGroupForbidden, match="completed"):
        s.check_state_group(upstream, "completed")
    s.check_state_group(upstream, "unstarted")
    s.check_state_group(upstream, "started")


def test_a_forbidden_group_list_is_per_upstream() -> None:
    s = make_settings(
        plane_tokens=tokens(
            upstreams={
                "default": {"plane_key": "k"},
                "review": {"plane_key": "k2", "forbidden_state_groups": []},
            },
            tokens={
                OWUI_TOKEN: {"name": "agent", "grant": "developer", "projects": [PROJECT]},
                AGENT_TOKEN: {"name": "reviewer", "grant": "reviewer", "upstream": "review", "projects": [PROJECT]},
            },
        )
    )
    agent = s.token_for(OWUI_TOKEN)
    reviewer = s.token_for(AGENT_TOKEN)
    assert agent is not None and reviewer is not None
    with pytest.raises(StateGroupForbidden):
        s.check_state_group(s.upstream_for(agent), "completed")
    s.check_state_group(s.upstream_for(reviewer), "completed")


# --- bearer verification -----------------------------------------------------


class RecordingApp:
    def __init__(self) -> None:
        self.calls = 0
        self.seen_token: Token | None = None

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
        self.seen_token = auth.current_token()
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
    assert app.seen_token is not None
    assert app.seen_token.name == "readonly-agent"


async def test_identity_does_not_leak_to_the_next_request() -> None:
    app = RecordingApp()
    settings = make_settings()
    await call_middleware(app, settings, {"authorization": f"Bearer {AGENT_TOKEN}"})
    assert auth.current_token() is None


async def test_session_hijack_by_another_token_is_refused() -> None:
    """F2: a second token must not reuse the first token's session id."""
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
