"""Smoke tests for the package itself."""

from __future__ import annotations

from pathlib import Path

import pytest

import app


def test_version_is_declared() -> None:
    assert app.__version__ == "0.3.0"


def test_startup_is_refused_with_no_config_and_no_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A misconfigured server must not start, rather than start unscoped.

    With neither `config.json` nor a constraining secret present, the default
    config names a token reference the resolver cannot find, so startup aborts
    instead of running with no token or an open project list.
    """
    from app.config import ConfigError, load_settings
    from app.secrets import SecretResolver

    monkeypatch.chdir(tmp_path)
    empty = SecretResolver({}, secret_dirs=(tmp_path / "none",))
    with pytest.raises(ConfigError):
        load_settings(environ={}, resolver=empty)
