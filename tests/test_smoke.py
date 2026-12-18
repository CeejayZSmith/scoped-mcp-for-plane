"""Smoke tests for the package itself."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import app


def test_version_is_declared() -> None:
    assert app.__version__ == "0.2.0"


def test_configuration_aborts_on_a_missing_allowlist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A misconfigured server must not start, rather than start unscoped."""
    from app.config import ConfigError, load_settings

    for key in list(os.environ):
        if key.startswith("PLANE_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    try:
        load_settings()
    except ConfigError:
        return
    raise AssertionError("startup should have been refused")
