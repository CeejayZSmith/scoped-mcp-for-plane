"""Tool handlers for the write tools.

These are registered alongside the readers but are filtered out for a token
that does not hold the permission, and refused even if called by name (see
`GuardedServer.call_tool`). Every business rule — the permission, the project
allowlist, the state gate — is enforced in the service layer before Plane is
called.
"""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from app.config import Settings, Token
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

# Creating is not idempotent: calling twice makes two work items / two comments.
CREATE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False)
# A PATCH is idempotent: applying the same fields twice leaves the same result.
UPDATE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True)
# Archive and delete remove the item from the normal list. Archive is reversible;
# delete is not reversible through the API on CE (NOTES.md, F8).
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False)
RESTORE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True)

IssueId = Annotated[str, Field(description="Work item (issue) UUID")]
Description = Annotated[str | None, Field(description="Description as HTML", max_length=200_000)]
Priority = Annotated[str | None, Field(description="One of: " + ", ".join(PRIORITIES))]


async def _guard(settings: Settings, token: Token, call: Any) -> Any:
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
        assignee_ids: Annotated[list[str] | None, Field(description="Member ids to assign")] = None,
        priority: Priority = None,
    ) -> dict[str, Any]:
        """Create a work item in a project.

        A state, priority, labels or a module each need their own permission.
        Filing directly into a completion state additionally needs the
        completion permission and an upstream that permits it; otherwise the
        server refuses and you post a comment with evidence instead.
        """
        token = current_user()
        body = CreateWorkItem(
            name=name,
            description_html=description_html,
            state_id=state_id,
            labels=label_ids,
            assignees=assignee_ids,
            priority=priority,  # type: ignore[arg-type]
        )
        item: WorkItem = await _guard(
            settings, token, writes.create_work_item(settings, token, project_id, body, module_id=module_id)
        )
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
        assignee_ids: Annotated[list[str] | None, Field(description="Replace assignees with these member ids")]
        | None = None,
        priority: Priority = None,
    ) -> dict[str, Any]:
        """Update a work item's name, description, state, module, labels or priority.

        Only the fields supplied are changed. Each field beyond name and
        description needs its own permission; a token without it is refused
        rather than silently skipped.
        """
        token = current_user()
        body = UpdateWorkItem(
            name=name,
            description_html=description_html,
            state_id=state_id,
            labels=label_ids,
            assignees=assignee_ids,
            priority=priority,  # type: ignore[arg-type]
        )
        item: WorkItem = await _guard(
            settings,
            token,
            writes.update_work_item(settings, token, project_id, issue_id, body, module_id=module_id),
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
        token = current_user()
        body = CreateComment(comment_html=comment_html)
        created = await _guard(settings, token, writes.create_comment(settings, token, project_id, issue_id, body))
        return {
            "id": created.get("id"),
            "comment_html": created.get("comment_html", comment_html),
            "created_at": created.get("created_at"),
        }

    @server.tool(title="Archive work item", annotations=DESTRUCTIVE)
    async def archive_work_item(project_id: ProjectId, issue_id: IssueId) -> dict[str, Any]:
        """Move a work item to the project's archive.

        Plane CE only archives work items whose state is completed or
        cancelled; anything else is refused by Plane with a clear error.
        Archiving is reversible with `restore_archived_work_item`.
        """
        token = current_user()
        item: WorkItem = await _guard(settings, token, writes.archive_work_item(settings, token, project_id, issue_id))
        return _summary_item(item)

    @server.tool(title="Restore archived work item", annotations=RESTORE)
    async def restore_archived_work_item(project_id: ProjectId, issue_id: IssueId) -> dict[str, Any]:
        """Return an archived work item to the project."""
        token = current_user()
        item: WorkItem = await _guard(
            settings, token, writes.restore_archived_work_item(settings, token, project_id, issue_id)
        )
        return _summary_item(item)

    @server.tool(title="Delete work item", annotations=DESTRUCTIVE)
    async def delete_work_item(project_id: ProjectId, issue_id: IssueId) -> dict[str, Any]:
        """Delete a work item.

        This is irreversible through the Plane API. On Plane Community
        Edition the item disappears from every API list and cannot be restored
        by this server; only an operator can recover it.
        """
        token = current_user()
        await _guard(settings, token, writes.delete_work_item(settings, token, project_id, issue_id))
        return {"id": issue_id, "deleted": True}
