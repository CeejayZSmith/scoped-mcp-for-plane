"""Load policy and resolve secrets before constructing the ASGI app.

Invalid policy and missing secrets fail startup. Plane connectivity is checked
separately with `python -m app.check`.
"""

from __future__ import annotations

import logging

from starlette.applications import Starlette

from app.config import ConfigError, Settings, load_settings
from app.diagnostics import event
from app.main import create_app

logger = logging.getLogger(__name__)


def _settings_or_exit() -> Settings:
    try:
        return load_settings()
    except ConfigError as exc:
        # Log and re-raise: uvicorn exits non-zero, and the reason is visible.
        logging.basicConfig(level=logging.ERROR)
        logger.critical(event("startup", "invalid_config", reason=str(exc)))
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
