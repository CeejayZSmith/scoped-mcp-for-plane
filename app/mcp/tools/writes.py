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
from app.mcp.tools.reads import IssueId, ProjectId, _summary_item
from app.plane.errors import PlaneError
from app.plane.schemas import (
    CommentHtml,
    CreateComment,
    CreateWorkItem,
    Html,
    Priority,
    ResourceId,
    UpdateWorkItem,
    WorkItem,
    WorkItemTitle,
)
from app.services import writes

# No replay guarantees for writes. Updates can clear collections or remove
# memberships, and a compound move can fail after its first mutation.
ADDITIVE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True)

Description = Annotated[Html | None, Field(description="HTML description; an empty string clears the text")]
PriorityInput = Annotated[Priority | None, Field(description="Plane priority; use 'none' for no priority")]
StateId = Annotated[ResourceId | None, Field(description="Target state UUID; completion requires explicit permission")]


async def _guard(settings: Settings, token: Token, call: Any) -> Any:
    try:
        return await call
    except PlaneError as exc:
        raise ToolError(str(exc)) from exc


def register_write_tools(server: GuardedServer, settings: Settings) -> None:
    @server.tool(title="Create work item", annotations=ADDITIVE)
    async def create_work_item(
        project_id: ProjectId,
        name: Annotated[WorkItemTitle, Field(description="Work item title")],
        description_html: Description = None,
        module_id: Annotated[ResourceId | None, Field(description="Module UUID to file the new item in")] = None,
        state_id: StateId = None,
        label_ids: Annotated[list[ResourceId] | None, Field(description="Label UUIDs; [] requests no labels")] = None,
        assignee_ids: Annotated[
            list[ResourceId] | None, Field(description="Member UUIDs; [] requests no assignees")
        ] = None,
        priority: PriorityInput = None,
    ) -> dict[str, Any]:
        """Create a new work item. Omitted or null fields use Plane defaults.

        State, priority, labels, assignment and module each require a field permission.
        Filing in a module uses a separate request. Check the result before retrying a failed create.
        """
        token = current_user()
        body = CreateWorkItem(
            name=name,
            description_html=description_html,
            state_id=state_id,
            labels=label_ids,
            assignees=assignee_ids,
            priority=priority,
        )
        item: WorkItem = await _guard(
            settings, token, writes.create_work_item(settings, token, project_id, body, module_id=module_id)
        )
        return _summary_item(item)

    @server.tool(title="Update work item", annotations=DESTRUCTIVE)
    async def update_work_item(
        project_id: ProjectId,
        issue_id: IssueId,
        name: Annotated[WorkItemTitle | None, Field(description="Replacement title")] = None,
        description_html: Description = None,
        state_id: StateId = None,
        module_id: Annotated[
            ResourceId | None, Field(description="Move to this module UUID, replacing all others")
        ] = None,
        label_ids: Annotated[
            list[ResourceId] | None, Field(description="Replace labels by UUID; [] clears all labels")
        ] = None,
        assignee_ids: Annotated[
            list[ResourceId] | None, Field(description="Replace members by UUID; [] clears all assignees")
        ] = None,
        priority: PriorityInput = None,
    ) -> dict[str, Any]:
        """Change at least one work item field. Omitted or null fields stay unchanged.

        Label and assignee lists replace existing values; [] clears the list. A module move
        replaces all prior memberships and uses multiple requests that can partially succeed.
        Fields other than title and description require separate permissions.
        """
        token = current_user()
        body = UpdateWorkItem(
            name=name,
            description_html=description_html,
            state_id=state_id,
            labels=label_ids,
            assignees=assignee_ids,
            priority=priority,
        )
        item: WorkItem = await _guard(
            settings,
            token,
            writes.update_work_item(settings, token, project_id, issue_id, body, module_id=module_id),
        )
        return _summary_item(item)

    @server.tool(title="Create comment", annotations=ADDITIVE)
    async def create_comment(
        project_id: ProjectId,
        issue_id: IssueId,
        comment_html: Annotated[CommentHtml, Field(description="Comment body as HTML")],
    ) -> dict[str, Any]:
        """Append a new HTML comment to a work item. Repeating the call creates another comment."""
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
        """Remove a work item from the active list by archiving it, where supported by the Plane API."""
        token = current_user()
        item: WorkItem = await _guard(settings, token, writes.archive_work_item(settings, token, project_id, issue_id))
        return {**_summary_item(item), "archived_at": item.archived_at}

    @server.tool(title="Restore archived work item", annotations=ADDITIVE)
    async def restore_archived_work_item(project_id: ProjectId, issue_id: IssueId) -> dict[str, Any]:
        """Return an archived item to the active list where supported. This cannot recover a deleted item."""
        token = current_user()
        item: WorkItem = await _guard(
            settings, token, writes.restore_archived_work_item(settings, token, project_id, issue_id)
        )
        return {**_summary_item(item), "archived_at": item.archived_at}

    @server.tool(title="Delete work item", annotations=DESTRUCTIVE)
    async def delete_work_item(project_id: ProjectId, issue_id: IssueId) -> dict[str, Any]:
        """Delete a work item and check it is no longer readable. This server cannot undo deletion."""
        token = current_user()
        await _guard(settings, token, writes.delete_work_item(settings, token, project_id, issue_id))
        return {"id": issue_id, "deleted": True}
