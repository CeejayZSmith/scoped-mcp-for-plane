"""The MCP server: tool registration and per-consumer filtering.

Business rules do not live here. Handlers parse arguments, resolve the caller's
consumer, and call one service function. Every access decision is made by
`Settings` (allowlists, state gate) or by the tool's own profile flag.

Two guarantees are structural rather than conventional:

1. **No delete tool exists.** It is not registered, not filtered out, and not
   hidden: there is simply no such function in this package.
2. **A read-only consumer cannot call a writer**, even if it guesses the name.
   `GuardedServer.call_tool` refuses any tool the caller cannot see, so hiding
   a tool from `tools/list` is not the only line of defence.
"""

from __future__ import annotations

from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.auth import current_consumer
from app.config import ConsumerProfile, Settings


class GuardedServer(MCPServer):
    """An `MCPServer` whose tool surface depends on the authenticated consumer.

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
        consumer = current_consumer()
        if consumer is None:
            # Unauthenticated requests never reach a handler, but be explicit:
            # no consumer, no tools.
            return []
        if consumer.can_write:
            return tools
        return [tool for tool in tools if _is_read_only(tool)]

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        consumer = current_consumer()
        allowed = {tool.name for tool in await self.list_tools()}
        if consumer is None or name not in allowed:
            raise ToolError(f"Tool {name!r} is not available to this consumer.")
        return await super().call_tool(name, arguments, context)


def _is_read_only(tool: Any) -> bool:
    annotations = getattr(tool, "annotations", None)
    return bool(annotations is not None and annotations.read_only_hint)


def current_user() -> ConsumerProfile:
    """The authenticated consumer, or a tool error if there is none."""
    consumer = current_consumer()
    if consumer is None:
        raise ToolError("No authenticated consumer for this request.")
    return consumer
