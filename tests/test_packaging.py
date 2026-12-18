"""Static packaging checks.

Docker itself is not available in CI, so these assert the properties the image
depends on. The `read_only` filesystem behaviour was verified separately by
running the app under a write-denying shim; the import-time property that makes
that safe is asserted here so it cannot regress unnoticed.
"""

from __future__ import annotations

import ast
import builtins
import os
import pathlib
import sys
from typing import Any

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent

from mcp import Client  # noqa: E402

from app import auth  # noqa: E402
from app.mcp.server import TOOL_PERMISSIONS  # noqa: E402


def test_dockerfile_installs_source_before_pip_install() -> None:
    """PLAN.md section 7: copying only pyproject.toml first fails the build."""
    text = (ROOT / "Dockerfile").read_text()
    copy_app = text.index("COPY app ./app")
    pip_install = text.index("/opt/venv/bin/pip install")
    assert copy_app < pip_install, "the package must exist before it is installed"


def test_dockerfile_runs_as_non_root() -> None:
    text = (ROOT / "Dockerfile").read_text()
    assert "USER 10001" in text
    assert "PYTHONDONTWRITEBYTECODE=1" in text


def test_compose_keeps_hardening_and_publishes_no_ports() -> None:
    text = (ROOT / "compose.yaml").read_text()
    assert "read_only: true" in text
    assert "no-new-privileges:true" in text
    assert "cap_drop:" in text and "- ALL" in text
    assert "ports:" not in text, "the service must not publish ports"


def test_compose_uses_both_internal_networks() -> None:
    text = (ROOT / "compose.yaml").read_text()
    assert "example-client-network" in text
    assert "proxy-plane" in text
    assert "external: true" in text


# The complete destructive surface of this server. Anything that deletes,
# archives or purges must be named here or the build fails, so a new delete path
# can never be added silently.
#
# This list is the review point for the whole feature: adding a new way to
# destroy data means editing it, which never happens by accident in a diff.
DESTRUCTIVE_PERMISSIONS: frozenset[str] = frozenset({"work_item:delete", "workitem:archive", "workitem:restore"})
DESTRUCTIVE_TOOLS: frozenset[str] = frozenset({"delete_work_item", "archive_work_item", "restore_archived_work_item"})
# (file, function or literal) pairs. Directory prefix is not part of the key,
# so moving a module keeps the guarantee but the entry must still exist.
DESTRUCTIVE_SURFACE: frozenset[str] = frozenset(
    {
        "writes.py:delete_work_item",  # app/services/writes.py - permission + confirmation
        "writes.py:archive_work_item",  # app/services/writes.py
        "writes.py:restore_archived_work_item",  # app/services/writes.py
        "client.py:delete_work_item",  # app/plane/client.py - one DELETE, one path
        "client.py:archive_work_item",  # app/plane/client.py
        "client.py:restore_archived_work_item",  # app/plane/client.py - un-archive
        "auth.py: literal DELETE",  # MCP session teardown, not Plane
        "writes.py: literal DELETE",  # app/mcp/tools/writes.py - nothing; tools call services
        "client.py: literal DELETE",  # app/plane/client.py
    }
)


def test_no_delete_surface_exists_outside_the_allowlist() -> None:
    """Every destructive function or HTTP verb must be one we know about."""
    # "archived" is a Plane list name, not an action: only an archiving verb counts.
    forbidden_words = ("delete", "destroy", "archive", "purge", "trash")
    offenders: list[str] = []
    for path in (ROOT / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                name = node.name
                if any(word in name for word in forbidden_words) and not name.startswith(("list_", "get_")):
                    offenders.append(f"{path.name}:{node.name}")
            if isinstance(node, ast.Attribute) and node.attr in {"delete", "destroy"}:
                offenders.append(f"{path.name}:attr {node.attr}")
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value == "DELETE":
                offenders.append(f"{path.name}: literal DELETE")
    unexpected = sorted(set(offenders) - DESTRUCTIVE_SURFACE)
    assert unexpected == [], f"unexpected delete surface: {unexpected}"


def test_the_destructive_tools_are_the_ones_we_allow() -> None:
    """The registered tool surface must not grow a destructive tool silently."""
    destructive = {name for name, permission in TOOL_PERMISSIONS.items() if permission in DESTRUCTIVE_PERMISSIONS}
    assert destructive == DESTRUCTIVE_TOOLS


def test_the_destructive_tools_are_marked_destructive() -> None:
    """`tools/list` must tell a client that these remove data."""
    import asyncio

    from conftest import PROJECT, settings

    from app.config import Token
    from app.mcp.server import GuardedServer
    from app.mcp.tools.registry import register_tools

    s = GuardedServer("plane-mcp", settings=settings())
    register_tools(s, settings())
    reset = auth._current_token.set(Token.model_validate({"name": "t", "grant": "maintainer", "projects": [PROJECT]}))
    try:

        async def _tools() -> dict[str, Any]:
            async with Client(s) as c:
                return {tool.name: tool for tool in (await c.list_tools()).tools}

        tools = asyncio.run(_tools())
    finally:
        auth._current_token.reset(reset)
    for name in ("delete_work_item", "archive_work_item"):
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.destructive_hint is True, name
    restore = tools["restore_archived_work_item"].annotations
    assert restore is not None and restore.destructive_hint is False


async def test_importing_the_app_writes_nothing_outside_tmp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Why `read_only: true` is safe: startup performs no filesystem writes."""
    writes: list[str] = []
    real_open = builtins.open

    def traced_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(char in mode for char in "wax+") and isinstance(file, str | bytes | os.PathLike):
            resolved = os.path.realpath(str(file))
            if not resolved.startswith(("/tmp/", "/dev/", sys.prefix)):
                writes.append(resolved)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", traced_open)
    for key in list(os.environ):
        if key.startswith("PLANE_"):
            monkeypatch.delenv(key, raising=False)

    from app.config import Settings
    from app.main import create_app

    project = "11111111-1111-4111-8111-111111111111"
    kwargs: dict[str, Any] = {
        "_env_file": None,
        "plane_allowed_projects": [project],
        "plane_tokens": {
            "upstreams": {"default": {"plane_key": "k"}},
            "tokens": {"tok_" + "a" * 40: {"name": "owui", "grant": "maintainer", "projects": [project]}},
        },
    }
    settings = Settings(**kwargs)
    create_app(settings)
    assert writes == [], f"startup wrote outside /tmp: {writes}"
