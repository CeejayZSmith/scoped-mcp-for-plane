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


def test_no_delete_route_exists_anywhere_in_the_source() -> None:
    """The structural guarantee: no delete/archive surface is even defined."""
    forbidden_calls = {"delete", "destroy", "archive"}
    offenders: list[str] = []
    for path in (ROOT / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if any(word in node.name for word in forbidden_calls):
                    offenders.append(f"{path.name}:{node.name}")
            if isinstance(node, ast.Attribute) and node.attr in {"delete", "destroy"}:
                offenders.append(f"{path.name}:attr {node.attr}")
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value in {"DELETE", "delete"} and path.name != "auth.py":
                    offenders.append(f"{path.name}: literal {node.value}")
    assert offenders == [], f"unexpected delete surface: {offenders}"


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

    kwargs: dict[str, Any] = {
        "_env_file": None,
        "plane_allowed_projects": ["11111111-1111-4111-8111-111111111111"],
        "plane_consumers": {
            "tok_" + "a" * 40: {
                "name": "owui",
                "profile": "read-write",
                "plane_key": "k",
                "projects": ["11111111-1111-4111-8111-111111111111"],
            }
        },
    }
    settings = Settings(**kwargs)
    create_app(settings)
    assert writes == [], f"startup wrote outside /tmp: {writes}"
