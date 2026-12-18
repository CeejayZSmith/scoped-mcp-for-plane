"""Bearer authentication, request identity, and session binding.

Three things live here, and they are deliberately separate:

1. `Settings.token_for()` resolves a bearer credential to a `Token`. Constant-
   time, fail-closed.
2. A Starlette middleware that *requires* a credential on the MCP endpoint and
   puts the resolved token in a context variable for the duration of the request.
3. An opaque principal per credential. The SDK binds that principal to the
   transport it creates and owns the entire session lifecycle.

The identity context variable survives into tool calls: the SDK copies the
request context into the session task, which a probe verified (NOTES.md, F3).
"""

from __future__ import annotations

import contextvars
import hmac
import logging
import secrets

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings, Token

logger = logging.getLogger(__name__)

# The token resolved from the bearer credential for the current request.
_current_token: contextvars.ContextVar[Token | None] = contextvars.ContextVar("plane_mcp_token", default=None)


def current_token() -> Token | None:
    """The token authenticated for the current request, if any."""
    return _current_token.get()


def _bearer_token(headers: Headers) -> str | None:
    values = headers.getlist("authorization")
    if len(values) != 1:
        return None
    scheme, _, token = values[0].partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _unauthorized(message: str) -> Response:
    return JSONResponse(
        {"error": "invalid_token", "error_description": message},
        status_code=401,
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
    )


def _omit_session_details(record: logging.LogRecord) -> bool:
    # These two SDK transports interpolate session IDs, including untrusted
    # request headers, in both informational messages and warnings.
    if "session" not in record.getMessage().lower():
        return True
    if record.levelno < logging.WARNING:
        return False
    # Keep a diagnostic for rejections, capacity limits and crashed sessions.
    record.msg = "MCP session error" if record.levelno >= logging.ERROR else "MCP session request rejected"
    record.args = ()
    return True


def protect_transport_logs() -> None:
    for name in ("mcp.server.streamable_http", "mcp.server.streamable_http_manager"):
        logging.getLogger(name).addFilter(_omit_session_details)


class BearerAuthMiddleware:
    """Require a known bearer token on the MCP endpoint and bind sessions to it.

    Deliberately a raw ASGI middleware rather than `BaseHTTPMiddleware`, so the
    context variable is set directly on the task that receives the request.
    """

    def __init__(self, app: ASGIApp, *, settings: Settings) -> None:
        self.app = app
        self.settings = settings
        self._identity_key = secrets.token_bytes(32)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        bearer = _bearer_token(headers)
        if bearer is None:
            await _unauthorized("Authentication required")(scope, receive, send)
            return

        token = self.settings.token_for(bearer)
        if token is None:
            logger.warning("rejected unknown bearer token on %s %s", scope["method"], scope["path"])
            await _unauthorized("Authentication required")(scope, receive, send)
            return

        if len(headers.getlist("mcp-session-id")) > 1:
            await Response(status_code=400)(scope, receive, send)
            return

        # The SDK compares client_id, not token contents. Names, grants and
        # upstreams need not uniquely identify the presenting credential.
        principal = hmac.digest(self._identity_key, bearer.encode(), "sha256").hex()
        user = AuthenticatedUser(AccessToken(token="", client_id=principal, scopes=sorted(token.effective_permissions)))
        reset = _current_token.set(token)
        try:
            await self.app({**scope, "user": user}, receive, send)
        finally:
            _current_token.reset(reset)
