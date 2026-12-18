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

from app.auth import current_token
from app.config import Settings, Token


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

    async def list_tools(self) -> list[Any]:
        tools = await super().list_tools()
        token = current_token()
        if token is None:
            # Unauthenticated requests never reach a handler, but be explicit:
            # no token, no tools.
            return []
        return [tool for tool in tools if may_use(token, tool.name)]

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        token = current_token()
        allowed = {tool.name for tool in await self.list_tools()}
        if token is None or name not in allowed:
            raise ToolError(f"Tool {name!r} is not available to this token.")
        return await super().call_tool(name, arguments, context)


# Every registered tool and the single permission it needs. Kept here, next to
# the dispatcher, so "what can be called?" has one answer.
TOOL_PERMISSIONS: dict[str, str] = {
    "list_projects": "project:list",
    "list_modules": "module:list",
    "list_states": "state:list",
    "list_labels": "label:list",
    "list_members": "member:list",
    "list_work_items": "work_item:list",
    "list_archived_work_items": "archived:list",
    "get_work_item": "work_item:get",
    "list_comments": "comment:list",
    "create_work_item": "work_item:create",
    "update_work_item": "work_item:update",
    "create_comment": "comment:create",
    "archive_work_item": "workitem:archive",
    "restore_archived_work_item": "workitem:restore",
    "delete_work_item": "work_item:delete",
}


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
