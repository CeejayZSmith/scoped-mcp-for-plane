"""Tool registration, in one place.

The complete tool surface is defined here so that "what can this server do?"
has a single answer that a reviewer can read in ten lines. Deletion is
conspicuously absent: no delete, archive, page, cycle, intake or admin tool is
registered, imported, or defined anywhere in this package.
"""

from __future__ import annotations

from app.config import Settings
from app.mcp.server import GuardedServer
from app.mcp.tools import reads, writes


def register_tools(server: GuardedServer, settings: Settings) -> None:
    reads.register_read_tools(server, settings)
    writes.register_write_tools(server, settings)
