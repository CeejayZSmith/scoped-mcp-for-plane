"""Shared arguments, summaries, and service error translation for MCP tools."""

from collections.abc import Awaitable
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, ValidationError

from app.plane.errors import PlaneError, PlaneResponseError
from app.plane.schemas import ResourceId, StateRef, WorkItem

ProjectId = Annotated[ResourceId, Field(description="Project UUID from list_projects")]
IssueId = Annotated[ResourceId, Field(description="Work item UUID, not its sequence number")]


async def run_service[T](call: Awaitable[T], *, read: bool = False) -> T:
    """Keep service results typed and preserve read payload error sanitization."""
    try:
        return await call
    except PlaneError as exc:
        raise ToolError(str(exc)) from exc
    except ValidationError:
        if not read:
            raise
    message = "Plane returned an unexpected JSON payload for this read"
    raise ToolError(message) from PlaneResponseError(0, message)


def summary_state(state: StateRef) -> dict[str, str]:
    return {"id": state.id, "name": state.name, "group": state.group}


def summary_item(item: WorkItem) -> dict[str, object]:
    return {
        "id": item.id,
        "name": item.name,
        "sequence_id": item.sequence_id,
        "priority": item.priority,
        "state": summary_state(item.state) if isinstance(item.state, StateRef) else item.state,
        "labels": item.label_ids,
        "assignees": item.assignee_ids,
        "modules": [{"id": module.id, "name": module.name} for module in item.modules],
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }
