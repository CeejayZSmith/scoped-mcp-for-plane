"""Probe the Plane projects endpoint once per configured upstream.

This checks connectivity and API key access to that endpoint. The container's
`/health` liveness probe does not contact Plane.
"""

import asyncio
import sys

from app.config import ConfigError, Settings, load_settings
from app.diagnostics import event, plane_outcome
from app.plane.client import PlaneClient
from app.plane.errors import PlaneUpstreamError


async def check(settings: Settings) -> bool:
    ok = True
    probe = settings.model_copy(update={"request_retries": 0, "request_timeout_seconds": 10.0})
    for name, upstream in settings.upstreams.items():
        try:
            async with PlaneClient(probe, api_key=upstream.plane_key.get_secret_value()) as client:
                await client.check_connection()
        except PlaneUpstreamError as exc:
            print(event("probe_projects", plane_outcome(exc), upstream=name, status=exc.status_code), file=sys.stderr)
            ok = False
        except ValueError:
            print(event("probe_projects", "invalid_http_configuration", upstream=name), file=sys.stderr)
            ok = False
        else:
            print(event("probe_projects", "reachable", upstream=name))
    return ok


if __name__ == "__main__":
    try:
        raise SystemExit(0 if asyncio.run(check(load_settings())) else 1)
    except ConfigError as exc:
        raise SystemExit(event("probe_projects", "invalid_config", reason=str(exc))) from None
