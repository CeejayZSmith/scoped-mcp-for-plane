"""Bearer authentication, request identity, and session binding.

Three things live here, and they are deliberately separate:

1. `identify()` resolves a bearer token to a `ConsumerProfile`. Constant-time,
   fail-closed.
2. A Starlette middleware that *requires* a token on the MCP endpoint and puts
   the resolved consumer in a context variable for the duration of the request.
3. A session→consumer table. The SDK only binds a session to the credential
   that created it when it owns authentication; because we authenticate in our
   own middleware, we must do the binding ourselves. Without it any valid token
   could attach to another consumer's `Mcp-Session-Id` and have tools run as
   that consumer. See NOTES.md, finding F2.

The identity context variable survives into tool calls: the SDK copies the
request context into the session task, which a probe verified (NOTES.md, F3).
"""

from __future__ import annotations

import contextvars
import logging
from dataclasses import dataclass, field

from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import ConsumerProfile, Settings

logger = logging.getLogger(__name__)

SESSION_HEADER = "mcp-session-id"

# The consumer resolved from the bearer token for the current request.
_current_consumer: contextvars.ContextVar[ConsumerProfile | None] = contextvars.ContextVar(
    "plane_mcp_consumer", default=None
)


def current_consumer() -> ConsumerProfile | None:
    """The consumer authenticated for the current request, if any."""
    return _current_consumer.get()


def _bearer_token(headers: Headers) -> str | None:
    value = headers.get("authorization")
    if value is None:
        return None
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _unauthorized(message: str) -> Response:
    return JSONResponse(
        {"error": "invalid_token", "error_description": message},
        status_code=401,
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
    )


@dataclass
class SessionOwners:
    """Maps `Mcp-Session-Id` to the consumer that opened it.

    In-memory and per-process, which matches the SDK's own stateful sessions: a
    session lives in one process and is discarded when it ends. Single worker is
    the documented deployment (NOTES.md, F4).
    """

    owners: dict[str, ConsumerProfile] = field(default_factory=dict)

    def claim(self, session_id: str, consumer: ConsumerProfile) -> bool:
        """Register `consumer` as owner, or confirm it already is. False means someone else owns it."""
        existing = self.owners.get(session_id)
        if existing is None:
            self.owners[session_id] = consumer
            return True
        return existing is consumer

    def owner(self, session_id: str) -> ConsumerProfile | None:
        return self.owners.get(session_id)

    def release(self, session_id: str) -> None:
        self.owners.pop(session_id, None)


class BearerAuthMiddleware:
    """Require a known bearer token on the MCP endpoint and bind sessions to it.

    Deliberately a raw ASGI middleware rather than `BaseHTTPMiddleware`, so the
    context variable is set directly on the task that receives the request.
    """

    def __init__(self, app: ASGIApp, *, settings: Settings, sessions: SessionOwners) -> None:
        self.app = app
        self.settings = settings
        self.sessions = sessions

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        token = _bearer_token(headers)
        if token is None:
            await _unauthorized("Authentication required")(scope, receive, send)
            return

        consumer = self.settings.consumer_for_token(token)
        if consumer is None:
            logger.warning("rejected unknown bearer token on %s %s", scope["method"], scope["path"])
            await _unauthorized("Authentication required")(scope, receive, send)
            return

        session_id = headers.get(SESSION_HEADER)
        if session_id is not None and not self.sessions.claim(session_id, consumer):
            # Answer exactly as if the session did not exist, as the SDK does.
            logger.warning(
                "rejected request for session %s: credential belongs to a different consumer", session_id[:64]
            )
            self.sessions.release(session_id)
            await JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Session not found"}},
                status_code=404,
            )(scope, receive, send)
            return

        reset = _current_consumer.set(consumer)
        try:
            await self.app(scope, receive, send)
        finally:
            _current_consumer.reset(reset)
            # DELETE ends an MCP session; forget its owner so the table cannot grow without bound.
            if session_id is not None and scope["method"] == "DELETE":
                self.sessions.release(session_id)
