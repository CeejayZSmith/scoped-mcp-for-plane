"""Tests for configuration parsing and the security rules it enforces.

Everything here is offline: no network, no real Plane instance. The file and
secret loading path is covered in `test_config.py`; this module covers the rules
themselves against directly-built `Settings`.
"""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from conftest import AGENT_TOKEN, OTHER_PROJECT, OWUI_TOKEN, PROJECT, build_settings, upstream
from pydantic import ValidationError
from starlette.types import Receive, Scope, Send

from app import auth
from app.config import GRANTS, PERMISSIONS, Settings, Token, Upstream
from app.plane.errors import PermissionDenied, ProjectNotAllowed, StateNotInAllowlist

WILDCARD_TOKEN = "tok_wild_" + "c" * 40


def make_token(**overrides: object) -> Token:
    fields: dict[str, Any] = {"name": "x", "projects": [PROJECT]}
    fields.update(overrides)
    # A grant is the default; passing `permissions` replaces it rather than
    # relying on "exactly one of" to reject the helper's own default.
    if "permissions" not in fields and "grant" not in fields:
        fields["grant"] = "observer"
    elif "permissions" in fields and "grant" not in overrides:
        fields.pop("grant", None)
    return Token.model_validate(fields)


def make_upstream(**overrides: object) -> Upstream:
    fields: dict[str, Any] = {"plane_key": "k", "states": ["Todo"]}
    fields.update(overrides)
    return Upstream.model_validate(fields)


def make_settings(**overrides: Any) -> Settings:
    return build_settings(**overrides)


# --- fail closed -------------------------------------------------------------


def test_blank_plane_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="plane_key must not be blank"):
        make_upstream(plane_key="  ")


def test_upstream_with_no_states_is_rejected() -> None:
    with pytest.raises(ValidationError, match="at least 1 item"):
        make_upstream(states=[])


def test_wildcard_state_mixed_with_names_is_rejected() -> None:
    with pytest.raises(ValidationError, match=r"mixes '\*'"):
        make_upstream(states=["*", "Todo"])


def test_a_lone_wildcard_state_is_allowed() -> None:
    up = make_upstream(states=["*"])
    assert up.allows_state("Done")
    assert up.allows_state("anything at all")


def test_short_bearer_token_is_rejected() -> None:
    with pytest.raises(ValidationError, match="shorter than 32 characters"):
        make_settings(tokens={"shorty": {"name": "x", "grant": "observer", "projects": [PROJECT]}})


def test_token_with_no_projects_is_rejected() -> None:
    with pytest.raises(ValidationError, match="at least 1 item"):
        make_token(projects=[])


def test_wildcard_project_mixed_with_uuids_is_rejected() -> None:
    with pytest.raises(ValidationError, match=r"mixes '\*'"):
        make_token(projects=["*", PROJECT])


def test_unknown_permission_is_rejected() -> None:
    with pytest.raises(ValidationError, match="Input should be 'project:list'"):
        make_token(permissions=["work_item:fly"])


def test_unknown_grant_is_rejected() -> None:
    with pytest.raises(ValidationError, match="grant"):
        make_token(grant="admin")


def test_empty_permission_list_is_rejected() -> None:
    with pytest.raises(ValidationError, match="empty permission list"):
        make_token(permissions=[])


def test_grant_and_permissions_together_are_rejected() -> None:
    """No role + custom-permissions combination logic exists."""
    with pytest.raises(ValidationError, match="exactly one of 'grant' or 'permissions'"):
        make_token(grant="observer", permissions=["work_item:list"])


def test_token_with_neither_grant_nor_permissions_is_rejected() -> None:
    with pytest.raises(ValidationError, match="exactly one of 'grant' or 'permissions'"):
        make_token(grant=None)


def test_no_upstreams_is_rejected() -> None:
    with pytest.raises(ValidationError, match="at least 1 item"):
        make_settings(upstreams={})


def test_no_tokens_is_rejected() -> None:
    with pytest.raises(ValidationError, match="at least 1 item"):
        make_settings(tokens={})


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


def test_project_outside_allowlist_is_refused() -> None:
    s = make_settings()
    owui = s.token_for(OWUI_TOKEN)
    assert owui is not None
    s.check_project(owui, PROJECT)
    with pytest.raises(ProjectNotAllowed):
        s.check_project(owui, OTHER_PROJECT)


def test_wildcard_project_allows_any_and_defers_to_plane() -> None:
    s = make_settings(tokens={WILDCARD_TOKEN: {"name": "anywhere", "grant": "observer", "projects": ["*"]}})
    token = s.token_for(WILDCARD_TOKEN)
    assert token is not None
    s.check_project(token, PROJECT)
    s.check_project(token, OTHER_PROJECT)  # deferred: Plane's key is the boundary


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


# --- state allowlist ---------------------------------------------------------


def test_state_outside_the_upstream_list_is_refused_with_the_list() -> None:
    s = make_settings()
    owui = s.token_for(OWUI_TOKEN)
    assert owui is not None
    state_gate = s.upstream_for(owui)
    s.check_state(state_gate, "Todo")
    s.check_state(state_gate, "In Progress")
    with pytest.raises(StateNotInAllowlist, match="allowed: Backlog, Todo, In Progress"):
        s.check_state(state_gate, "Done")


def test_the_state_list_is_per_upstream() -> None:
    s = make_settings(
        upstreams={"default": upstream(["Backlog", "Todo"]), "review": upstream(["*"])},
        tokens={
            OWUI_TOKEN: {"name": "dev", "grant": "developer", "projects": [PROJECT]},
            AGENT_TOKEN: {"name": "reviewer", "grant": "reviewer", "upstream": "review", "projects": [PROJECT]},
        },
    )
    dev = s.token_for(OWUI_TOKEN)
    reviewer = s.token_for(AGENT_TOKEN)
    assert dev is not None and reviewer is not None
    with pytest.raises(StateNotInAllowlist):
        s.check_state(s.upstream_for(dev), "Done")
    s.check_state(s.upstream_for(reviewer), "Done")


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


async def test_deleting_a_session_releases_it() -> None:
    app = RecordingApp()
    settings = make_settings()
    headers = {"authorization": f"Bearer {OWUI_TOKEN}"}
    _, sessions = await call_middleware(app, settings, headers, session_id="session-2")
    response = await delete_session(settings, headers, "session-2", sessions)
    assert response.status_code == 200
    assert sessions.owner("session-2") is None
