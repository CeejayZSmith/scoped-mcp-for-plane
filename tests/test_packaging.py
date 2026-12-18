"""Offline startup check; image and rendered Compose checks live in scripts/check-compose.sh."""

import builtins
import os
import sys
from typing import Any

import pytest
from conftest import settings

from app.main import create_app


def test_creating_the_app_writes_nothing_outside_tmp(monkeypatch: pytest.MonkeyPatch) -> None:
    config = settings()
    writes: list[str] = []
    real_open = builtins.open

    def traced_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(char in mode for char in "wax+") and isinstance(file, str | bytes | os.PathLike):
            resolved = os.path.realpath(os.fsdecode(file))
            if not resolved.startswith(("/tmp/", "/dev/", sys.prefix)):
                writes.append(resolved)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", traced_open)
    create_app(config)
    assert writes == [], f"startup wrote outside /tmp: {writes}"
