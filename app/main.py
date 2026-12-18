"""The ASGI application: MCP endpoint, health check, auth and lifecycle.

Layering, outermost first:

    Starlette (lifespan enters the MCP session manager)
      └─ /health                     unauthenticated liveness probe
      └─ BearerAuthMiddleware        every other route; 401 without a known token
           └─ Mount("/")             the SDK's Streamable HTTP app at /mcp
                └─ transport_security  Host allowlist (421 on mismatch)

The Host allowlist lives *inside* our middleware, not outside it, so a request
with an unexpected Host is rejected with the SDK's 421 before any tool is
considered — but only after the token has been checked. That ordering means an
attacker cannot learn the allowlist by probing Host values without a token.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from app.auth import BearerAuthMiddleware, protect_transport_logs
from app.config import Settings
from app.mcp.server import GuardedServer
from app.mcp.tools.registry import register_tools


def transport_security(settings: Settings) -> TransportSecuritySettings:
    """Allow the configured MCP client hosts, including the Compose service."""
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(settings.plane_mcp_allowed_hosts),
        # Server-side clients send no browser Origin.
        allowed_origins=[],
    )


async def health(request: Request) -> Response:
    """Unauthenticated liveness probe. Deliberately reveals nothing."""
    return JSONResponse({"status": "ok"})


def build_mcp_app(settings: Settings, *, session_idle_timeout: float) -> tuple[GuardedServer, Starlette]:
    """The MCP server object and its ASGI app, before auth is wrapped around it."""
    mcp = GuardedServer("plane-mcp", settings=settings)
    register_tools(mcp, settings)
    app = mcp.streamable_http_app(
        transport_security=transport_security(settings), session_idle_timeout=session_idle_timeout
    )
    return mcp, app


def create_app(settings: Settings, *, session_idle_timeout: float = 1800) -> Starlette:
    """Build the full application."""
    protect_transport_logs()
    mcp, mcp_app = build_mcp_app(settings, session_idle_timeout=session_idle_timeout)

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        # A mounted sub-app's lifespan never runs, so the host app must start
        # the session manager (NOTES.md F1).
        async with mcp.session_manager.run():
            yield

    # Only the MCP mount sits behind bearer auth; /health must stay reachable
    # without a token for liveness probes.
    authenticated = Starlette(
        routes=[Mount("/", app=mcp_app)],
        middleware=[
            Middleware(BearerAuthMiddleware, settings=settings),
        ],
    )

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Mount("/", app=authenticated),
        ],
        lifespan=lifespan,
    )
