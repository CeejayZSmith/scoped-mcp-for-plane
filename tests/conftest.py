"""Shared fixtures: the test project, the standard token configuration.

Every module here pins the same two tokens so a test that needs "a token that
can do X" reads as such:

* `OWUI_TOKEN` — the `maintainer` grant (everything, including delete);
* `AGENT_TOKEN` — an explicit list with reads and comments only.
"""

from __future__ import annotations

from typing import Any

from app.config import Settings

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


def token_table(**overrides: Any) -> dict[str, Any]:
    table: dict[str, Any] = {
        "upstreams": {"default": {"plane_key": "k-rw"}},
        "tokens": {
            OWUI_TOKEN: {"name": "open-webui", "grant": "maintainer", "projects": [PROJECT]},
            AGENT_TOKEN: {"name": "readonly-agent", "permissions": AGENT_PERMISSIONS, "projects": [PROJECT]},
        },
    }
    table.update(overrides)
    return table


def settings(**overrides: Any) -> Settings:
    kwargs: dict[str, Any] = {
        "_env_file": None,
        "plane_allowed_projects": [PROJECT],
        "plane_tokens": token_table(),
    }
    kwargs.update(overrides)
    return Settings(**kwargs)
