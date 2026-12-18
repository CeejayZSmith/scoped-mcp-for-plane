"""Tool handlers for the nine read tools.

Handlers parse arguments and call one service function. They do not contain
business rules: the project allowlist and the state gate live in `Settings` and
the service layer. Errors the model can act on are raised as `ToolError`, so the
model reads the message and can retry with better arguments.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

from mcp.types import ToolAnnotations
from pydantic import Field

from app.config import Settings
from app.mcp.server import GuardedServer, current_user
from app.mcp.tools.common import IssueId, ProjectId, run_service, summary_item, summary_state
from app.plane.schemas import ResourceId
from app.services import reads

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
Limit = Annotated[int, Field(strict=True, ge=0, le=1000)]


def register_read_tools(server: GuardedServer, settings: Settings) -> None:
    @server.tool(title="List projects", annotations=READ)
    async def list_projects() -> list[dict[str, Any]]:
        """List projects visible to both this client and its Plane identity, with their UUIDs and identifiers."""
        projects = await run_service(reads.list_projects(settings, current_user()), read=True)
        return [{"id": project.id, "name": project.name, "identifier": project.identifier} for project in projects]

    @server.tool(title="List modules", annotations=READ)
    async def list_modules(project_id: ProjectId) -> list[dict[str, Any]]:
        """List project modules with their UUIDs, names, status and description."""
        modules = await run_service(reads.list_modules(settings, current_user(), project_id), read=True)
        return [
            {"id": module.id, "name": module.name, "status": module.status, "description": module.description}
            for module in modules
        ]

    @server.tool(title="List states", annotations=READ)
    async def list_states(project_id: ProjectId) -> list[dict[str, Any]]:
        """List workflow state UUIDs, names and groups. A visible state may still be restricted for writes."""
        states = await run_service(reads.list_states(settings, current_user(), project_id), read=True)
        return [summary_state(state) for state in states]

    @server.tool(title="List labels", annotations=READ)
    async def list_labels(project_id: ProjectId) -> list[dict[str, Any]]:
        """List the project's label UUIDs, names and colors for filtering or tagging work items."""
        labels = await run_service(reads.list_labels(settings, current_user(), project_id), read=True)
        return [{"id": label.id, "name": label.name, "color": label.color} for label in labels]

    @server.tool(title="List members", annotations=READ)
    async def list_members(project_id: ProjectId) -> list[dict[str, Any]]:
        """List project members with UUIDs, display names and available email addresses for assignment."""
        members = await run_service(reads.list_members(settings, current_user(), project_id), read=True)
        return [{"id": member.id, "display_name": member.display_name, "email": member.email} for member in members]

    @server.tool(title="List archived work items", annotations=READ)
    async def list_archived_work_items(project_id: ProjectId) -> list[dict[str, Any]]:
        """List archived work items if the connected Plane API exposes the project archive."""
        items = await run_service(reads.list_archived(settings, current_user(), project_id), read=True)
        return [summary_item(item) for item in items]

    @server.tool(title="List work items", annotations=READ)
    async def list_work_items(
        project_id: ProjectId,
        module_id: Annotated[ResourceId | None, Field(description="Filter by module UUID")] = None,
        state_id: Annotated[ResourceId | None, Field(description="Filter by workflow state UUID")] = None,
        label_id: Annotated[ResourceId | None, Field(description="Filter by label UUID")] = None,
        limit: Annotated[Limit | None, Field(description="Maximum matches to return; omit for all, 0 for none")] = None,
    ) -> list[dict[str, Any]]:
        """List work item summaries matching all supplied filters. The limit applies after filtering."""
        items = await run_service(
            reads.list_work_items(
                settings,
                current_user(),
                project_id,
                module_id=module_id,
                state_id=state_id,
                label_id=label_id,
                limit=limit,
            ),
            read=True,
        )
        return [summary_item(item) for item in items]

    @server.tool(title="Get work item", annotations=READ)
    async def get_work_item(project_id: ProjectId, issue_id: IssueId) -> dict[str, Any]:
        """Read a work item with its HTML description, state, labels, assignees and module memberships."""
        item = await run_service(reads.get_work_item(settings, current_user(), project_id, issue_id), read=True)
        return {**summary_item(item), "description_html": item.description_html}

    @server.tool(title="List comments", annotations=READ)
    async def list_comments(project_id: ProjectId, issue_id: IssueId) -> list[dict[str, Any]]:
        """List a work item's HTML comments, authors and timestamps in the order Plane returns them."""
        comments = await run_service(reads.list_comments(settings, current_user(), project_id, issue_id), read=True)
        return [
            {
                "id": comment.get("id"),
                "comment_html": comment.get("comment_html", ""),
                "created_at": comment.get("created_at"),
                "actor_id": _actor_id(comment),
            }
            for comment in comments
        ]


def _actor_id(comment: Mapping[str, object]) -> object:
    # List rows are not model-validated; preserve the upstream fallback value.
    actor = comment.get("actor")
    if isinstance(actor, dict):
        actor = actor.get("id")
    return actor if isinstance(actor, str) and actor else comment.get("created_by")
