"""Tool handlers for the three write tools.

These are registered alongside the readers but are filtered out for a
`read-only` consumer, and refused even if called by name (see
`GuardedServer.call_tool`). The state gate is enforced in the service layer.
"""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from app.config import ConsumerProfile, Settings
from app.mcp.server import GuardedServer, current_user
from app.mcp.tools.reads import ProjectId, _summary_item
from app.plane.errors import PlaneError
from app.plane.schemas import (
    PRIORITIES,
    CreateComment,
    CreateWorkItem,
    UpdateWorkItem,
    WorkItem,
)
from app.services import writes

# destructive_hint is False on purpose: a write here adds or changes, never deletes.
# Creating is not idempotent: calling twice makes two work items / two comments.
CREATE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False)
# A PATCH is idempotent: applying the same fields twice leaves the same result.
UPDATE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True)
IssueId = Annotated[str, Field(description="Work item (issue) UUID")]
Description = Annotated[str | None, Field(description="Description as HTML", max_length=200_000)]
Priority = Annotated[str | None, Field(description="One of: " + ", ".join(PRIORITIES))]


async def _guard(settings: Settings, consumer: ConsumerProfile, call: Any) -> Any:
    try:
        return await call
    except PlaneError as exc:
        raise ToolError(str(exc)) from exc


def register_write_tools(server: GuardedServer, settings: Settings) -> None:
    @server.tool(title="Create work item", annotations=CREATE)
    async def create_work_item(
        project_id: ProjectId,
        name: Annotated[str, Field(description="Work item title", min_length=1, max_length=255)],
        description_html: Description = None,
        module_id: Annotated[str | None, Field(description="Module to file it in")] = None,
        state_id: Annotated[str | None, Field(description="State to set; its group must be permitted")] = None,
        label_ids: Annotated[list[str] | None, Field(description="Label ids to attach")] = None,
        priority: Priority = None,
    ) -> dict[str, Any]:
        """Create a work item in a project.

        Completion states are refused: this server never moves work to a state
        whose group is forbidden. Post a comment with evidence instead.
        """
        consumer = current_user()
        body = CreateWorkItem(
            name=name,
            description_html=description_html,
            module_id=module_id,
            state_id=state_id,
            labels=label_ids,
            priority=priority,  # type: ignore[arg-type]
        )
        item: WorkItem = await _guard(settings, consumer, writes.create_work_item(settings, consumer, project_id, body))
        return _summary_item(item)

    @server.tool(title="Update work item", annotations=UPDATE)
    async def update_work_item(
        project_id: ProjectId,
        issue_id: IssueId,
        name: Annotated[str | None, Field(description="New title", min_length=1, max_length=255)] = None,
        description_html: Description = None,
        state_id: Annotated[str | None, Field(description="New state; its group must be permitted")] = None,
        module_id: Annotated[str | None, Field(description="Move it to this module")] = None,
        label_ids: Annotated[list[str] | None, Field(description="Replace labels with these ids")] = None,
        priority: Priority = None,
    ) -> dict[str, Any]:
        """Update a work item's name, description, state, module, labels or priority.

        Only the fields supplied are changed. Setting a completion state is
        refused; leave the state alone and post a comment with evidence instead.
        """
        consumer = current_user()
        body = UpdateWorkItem(
            name=name,
            description_html=description_html,
            module_id=module_id,
            state_id=state_id,
            labels=label_ids,
            priority=priority,  # type: ignore[arg-type]
        )
        item: WorkItem = await _guard(
            settings, consumer, writes.update_work_item(settings, consumer, project_id, issue_id, body)
        )
        return _summary_item(item)

    @server.tool(title="Create comment", annotations=CREATE)
    async def create_comment(
        project_id: ProjectId,
        issue_id: IssueId,
        comment_html: Annotated[str, Field(description="Comment body as HTML", min_length=1, max_length=200_000)],
    ) -> dict[str, Any]:
        """Post a comment on a work item.

        This is how an agent records evidence it has finished something. It is
        a new comment every time, never an edit of an existing one.
        """
        consumer = current_user()
        body = CreateComment(comment_html=comment_html)
        created = await _guard(
            settings, consumer, writes.create_comment(settings, consumer, project_id, issue_id, body)
        )
        return {
            "id": created.get("id"),
            "comment_html": created.get("comment_html", comment_html),
            "created_at": created.get("created_at"),
        }
