"""The MCP server: tool registration and per-token filtering.

Handlers parse arguments, resolve the caller's token, and call service
functions. Discovery and dispatch use the permission catalogue, and services
enforce permissions and scope independently.

Two guarantees are structural rather than conventional:

1. **A tool a token lacks is not listed.** `tools/list` is built per request
   from the token's permission set.
2. **A tool a token lacks cannot be called by name.** `GuardedServer.call_tool`
   refuses anything outside that same set, so hiding is not the only line of
   defence.
"""

from __future__ import annotations

import logging
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import Tool

from app import DISPLAY_NAME, __version__
from app.auth import current_token
from app.config import Settings, Token
from app.diagnostics import event, plane_outcome
from app.permissions import READ_PERMISSIONS, may_use_tool
from app.permissions import TOOL_PERMISSIONS as TOOL_PERMISSIONS
from app.plane.errors import PlaneError, PlaneUpstreamError

logger = logging.getLogger(__name__)


class GuardedServer(MCPServer):
    """An `MCPServer` whose tool surface depends on the authenticated token.

    The SDK builds `tools/list` and dispatches `tools/call` through
    `list_tools`/`call_tool`, so overriding those two methods is enough, and is
    supported surface rather than the SDK's provisional middleware hook.
    """

    def __init__(self, name: str, *, settings: Settings) -> None:
        super().__init__(name, title=DISPLAY_NAME, version=__version__)
        # NOT `self.settings`: the SDK uses that name for its own transport options.
        self.app_settings = settings

    async def list_tools(self) -> list[Tool]:
        token = current_token()
        if token is None:
            # Unauthenticated requests never reach a handler, but be explicit:
            # no token, no tools.
            return []
        return [
            tool.model_copy(update={"input_schema": {**tool.input_schema, "additionalProperties": False}})
            for tool in await super().list_tools()
            if may_use(token, tool.name)
        ]

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        token = current_token()
        client = token.name if token else None
        upstream = token.upstream_name if token else None
        permission = TOOL_PERMISSIONS.get(name)
        action = name if permission is not None else "unknown_tool"
        tool = next((item for item in await self.list_tools() if item.name == name), None)
        if tool is None:
            logger.warning(event(action, "denied", client=client, upstream=upstream))
            raise ToolError(f"Tool {name!r} is not available to this token.")
        # SDK argument models ignore extras by default. Never silently discard
        # a misspelled filter or field and then execute a different operation.
        unknown = arguments.keys() - tool.input_schema.get("properties", {}).keys()
        if unknown:
            logger.warning(event(action, "invalid_arguments", client=client, upstream=upstream))
            raise ToolError(f"Unknown arguments for {name}: {', '.join(sorted(unknown))}")
        try:
            result = await super().call_tool(name, arguments, context)
        except UnexpectedToolError:
            logger.error(event(action, "error", client=client, upstream=upstream))
            raise
        except ToolError as exc:
            # The SDK wraps deliberate ToolErrors. run_service preserves the
            # typed Plane failure one level below that wrapper.
            error = exc.__cause__
            if isinstance(error, ToolError):
                error = error.__cause__
            outcome = plane_outcome(error) if isinstance(error, PlaneError) else "invalid_arguments"
            upstream_error = error if isinstance(error, PlaneUpstreamError) else getattr(error, "__cause__", None)
            status = upstream_error.status_code if isinstance(upstream_error, PlaneUpstreamError) else 0
            logger.warning(event(action, outcome, client=client, upstream=upstream, status=status))
            raise
        if permission not in READ_PERMISSIONS:
            logger.info(event(action, "write_succeeded", client=client, upstream=upstream))
        return result


def may_use(token: Token, tool_name: str) -> bool:
    """Whether `token` holds the permission that gates `tool_name`."""
    return may_use_tool(token.effective_permissions, tool_name)


def current_user() -> Token:
    """The authenticated token, or a tool error if there is none."""
    token = current_token()
    if token is None:
        raise ToolError("No authenticated token for this request.")
    return token
