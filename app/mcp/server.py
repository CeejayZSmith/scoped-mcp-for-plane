"""The MCP server: tool registration and per-token filtering.

Business rules do not live here. Handlers parse arguments, resolve the caller's
token, and call one service function. Every access decision is made by
`Settings` (allowlists, state gate, permissions).

Two guarantees are structural rather than conventional:

1. **A tool a token lacks is not listed.** `tools/list` is built per request
   from the token's permission set.
2. **A tool a token lacks cannot be called by name.** `GuardedServer.call_tool`
   refuses anything outside that same set, so hiding is not the only line of
   defence.
"""

from __future__ import annotations

from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import Tool

from app.auth import current_token
from app.config import Settings, Token
from app.permissions import TOOL_PERMISSIONS as TOOL_PERMISSIONS


class GuardedServer(MCPServer):
    """An `MCPServer` whose tool surface depends on the authenticated token.

    The SDK builds `tools/list` and dispatches `tools/call` through
    `list_tools`/`call_tool`, so overriding those two methods is enough, and is
    supported surface rather than the SDK's provisional middleware hook.
    """

    def __init__(self, name: str, *, settings: Settings) -> None:
        super().__init__(name)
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
        tool = next((item for item in await self.list_tools() if item.name == name), None)
        if tool is None:
            raise ToolError(f"Tool {name!r} is not available to this token.")
        # SDK argument models ignore extras by default. Never silently discard
        # a misspelled filter or field and then execute a different operation.
        unknown = arguments.keys() - tool.input_schema.get("properties", {}).keys()
        if unknown:
            raise ToolError(f"Unknown arguments for {name}: {', '.join(sorted(unknown))}")
        return await super().call_tool(name, arguments, context)


def may_use(token: Token, tool_name: str) -> bool:
    """Whether `token` holds the permission that gates `tool_name`."""
    permission = TOOL_PERMISSIONS.get(tool_name)
    if permission is None:
        # An unregistered tool is never callable. Fail closed.
        return False
    return token.can(permission)


def current_user() -> Token:
    """The authenticated token, or a tool error if there is none."""
    token = current_token()
    if token is None:
        raise ToolError("No authenticated token for this request.")
    return token
