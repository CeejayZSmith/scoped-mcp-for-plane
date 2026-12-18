"""Register the read and write handlers, including archive, restore and delete.

`app.permissions.TOOL_PERMISSIONS` controls discovery and dispatch per token.
Archive operations also depend on the connected Plane API exposing those routes.
"""

from __future__ import annotations

from app.config import Settings
from app.mcp.server import GuardedServer
from app.mcp.tools import reads, writes


def register_tools(server: GuardedServer, settings: Settings) -> None:
    reads.register_read_tools(server, settings)
    writes.register_write_tools(server, settings)
