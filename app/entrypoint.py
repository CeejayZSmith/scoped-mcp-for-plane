"""Entrypoint helper so `uvicorn app.entrypoint:factory` works.

The app needs `Settings` resolved before construction, which is done here and
nowhere else, so that a misconfigured config file or a missing secret fails at
startup rather than on the first request.
"""

from __future__ import annotations

import logging

from starlette.applications import Starlette

from app.config import ConfigError, Settings, load_settings
from app.main import create_app


def _settings_or_exit() -> Settings:
    try:
        return load_settings()
    except ConfigError as exc:
        # Log and re-raise: uvicorn exits non-zero, and the reason is visible.
        logging.basicConfig(level=logging.ERROR)
        logging.getLogger("plane-mcp").critical("refusing to start: %s", exc)
        raise


def factory() -> Starlette:
    settings = _settings_or_exit()
    logging.basicConfig(level=settings.log_level)
    return create_app(settings)


def main() -> None:
    import uvicorn

    settings = _settings_or_exit()
    logging.basicConfig(level=settings.log_level)
    uvicorn.run(create_app(settings), host="0.0.0.0", port=8000)


if __name__ == "__main__":  # pragma: no cover
    main()
