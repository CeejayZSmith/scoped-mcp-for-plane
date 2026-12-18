"""Smoke tests for the package itself."""

from __future__ import annotations

import tomllib
from importlib.metadata import distribution
from pathlib import Path

import pytest

import app


def test_distribution_identity() -> None:
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    installed = distribution("scoped-mcp-for-plane")
    assert installed.name == "scoped-mcp-for-plane"
    assert installed.version == app.__version__ == project["version"]
    assert installed.metadata["License-Expression"] == "MIT"
    assert installed.metadata["License-File"] == "LICENCE"


def test_startup_is_refused_with_no_config_and_no_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty working directory must never start an unscoped server."""
    from app.config import ConfigError, load_settings
    from app.secrets import SecretResolver

    monkeypatch.chdir(tmp_path)
    empty = SecretResolver({}, secret_dirs=(tmp_path / "none",))
    with pytest.raises(ConfigError):
        load_settings(environ={}, resolver=empty)
