"""Bearer authentication, request identity, and session binding.

The middleware authenticates each HTTP request to the MCP mount and sets the
resolved token in a context variable. The SDK starts the session task in the
opening request's context, so discovery and tool calls can read that token.

The middleware also passes an opaque, credential-specific principal in the ASGI
scope. The SDK manages sessions in-process and checks that each request's
principal matches the one that opened the session.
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
from app.diagnostics import event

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
    # Transport logs can include session/event IDs, SSE payloads and exceptions.
    if record.levelno < logging.WARNING:
        return False
    token = current_token()
    record.msg = event(
        "mcp_transport",
        "error" if record.levelno >= logging.ERROR else "denied",
        client=token.name if token else None,
        upstream=token.upstream_name if token else None,
    )
    record.args = ()
    record.exc_info = record.exc_text = record.stack_info = None
    return True


def _omit_tool_details(record: logging.LogRecord) -> bool:
    # GuardedServer records the outcome. The SDK repeats tool names, error
    # text and exception chains that may contain peer data.
    return not isinstance(record.msg, str) or not record.msg.startswith("Tool %r ")


def protect_transport_logs() -> None:
    for name in (
        "mcp.server.streamable_http",
        "mcp.server.streamable_http_manager",
        "mcp.server.transport_security",
        "mcp.server.runner",
        "mcp.shared.jsonrpc_dispatcher",
        "sse_starlette.sse",
    ):
        logging.getLogger(name).addFilter(_omit_session_details)
    logging.getLogger("mcp.server.mcpserver.server").addFilter(_omit_tool_details)


class BearerAuthMiddleware:
    """Require a known bearer and supply the principal for SDK session binding.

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
            logger.warning(event("authenticate", "denied", reason="missing_or_malformed_bearer"))
            await _unauthorized("Authentication required")(scope, receive, send)
            return

        token = self.settings.token_for(bearer)
        if token is None:
            logger.warning(event("authenticate", "denied", reason="unknown_bearer"))
            await _unauthorized("Authentication required")(scope, receive, send)
            return

        if len(headers.getlist("mcp-session-id")) > 1:
            logger.warning(
                event(
                    "mcp_transport",
                    "denied",
                    client=token.name,
                    upstream=token.upstream_name,
                    reason="duplicate_session_header",
                )
            )
            await Response(status_code=400)(scope, receive, send)
            return

        # In this wiring, client_id identifies the credential to the SDK.
        # Names, grants and upstreams can be shared by distinct credentials.
        principal = hmac.digest(self._identity_key, bearer.encode(), "sha256").hex()
        user = AuthenticatedUser(AccessToken(token="", client_id=principal, scopes=sorted(token.effective_permissions)))
        reset = _current_token.set(token)
        try:
            await self.app({**scope, "user": user}, receive, send)
        finally:
            _current_token.reset(reset)
