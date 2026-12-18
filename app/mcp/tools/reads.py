"""Tool handlers for the seven read tools.

Handlers parse arguments and call one service function. They do not contain
business rules: the project allowlist and the state gate live in `Settings` and
the service layer. Errors the model can act on are raised as `ToolError`, so the
model reads the message and can retry with better arguments.
"""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from app.config import Settings, Token
from app.mcp.server import GuardedServer, current_user
from app.plane.errors import PlaneError, ProjectNotAllowed
from app.plane.schemas import LabelRef, MemberRef, Module, Project, StateRef, WorkItem
from app.services import reads

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)
ProjectId = Annotated[str, Field(description="Plane project UUID")]
IssueId = Annotated[str, Field(description="Work item (issue) UUID")]


def _summary_project(project: Project) -> dict[str, Any]:
    return {"id": project.id, "name": project.name, "identifier": project.identifier}


def _summary_state(state: StateRef) -> dict[str, Any]:
    return {"id": state.id, "name": state.name, "group": state.group}


def _summary_label(label: LabelRef) -> dict[str, Any]:
    return {"id": label.id, "name": label.name, "color": label.color}


def _summary_item(item: WorkItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "name": item.name,
        "sequence_id": item.sequence_id,
        "priority": item.priority,
        "state": _summary_state(item.state) if isinstance(item.state, StateRef) else item.state,
        "labels": item.label_ids,
        "assignees": item.assignee_ids,
        "modules": [{"id": module.id, "name": module.name} for module in item.modules],
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


async def _guard(settings: Settings, token: Token, call: Any) -> Any:
    """Run a service call, translating upstream and policy errors for the model."""
    try:
        return await call
    except (ProjectNotAllowed, PlaneError) as exc:
        raise ToolError(str(exc)) from exc


def register_read_tools(server: GuardedServer, settings: Settings) -> None:
    @server.tool(title="List projects", annotations=READ)
    async def list_projects() -> list[dict[str, Any]]:
        """List the Plane projects this token may access."""
        token = current_user()
        projects = await _guard(settings, token, reads.list_projects(settings, token))
        return [_summary_project(project) for project in projects]

    @server.tool(title="List modules", annotations=READ)
    async def list_modules(project_id: ProjectId) -> list[dict[str, Any]]:
        """List a project's modules."""
        token = current_user()
        modules: list[Module] = await _guard(settings, token, reads.list_modules(settings, token, project_id))
        return [
            {"id": module.id, "name": module.name, "status": module.status, "description": module.description}
            for module in modules
        ]

    @server.tool(title="List states", annotations=READ)
    async def list_states(project_id: ProjectId) -> list[dict[str, Any]]:
        """List a project's workflow states, including each state's group."""
        token = current_user()
        states: list[StateRef] = await _guard(settings, token, reads.list_states(settings, token, project_id))
        return [_summary_state(state) for state in states]

    @server.tool(title="List labels", annotations=READ)
    async def list_labels(project_id: ProjectId) -> list[dict[str, Any]]:
        """List a project's labels."""
        token = current_user()
        labels: list[LabelRef] = await _guard(settings, token, reads.list_labels(settings, token, project_id))
        return [_summary_label(label) for label in labels]

    @server.tool(title="List members", annotations=READ)
    async def list_members(project_id: ProjectId) -> list[dict[str, Any]]:
        """List the people who can be assigned work in a project."""
        token = current_user()
        members: list[MemberRef] = await _guard(settings, token, reads.list_members(settings, token, project_id))
        return [{"id": member.id, "display_name": member.display_name, "email": member.email} for member in members]

    @server.tool(title="List archived work items", annotations=READ)
    async def list_archived_work_items(project_id: ProjectId) -> list[dict[str, Any]]:
        """List a project's archived work items.

        Plane CE only archives items whose state group is completed or
        cancelled, so this is a list of finished work, not of mistakes.
        """
        token = current_user()
        items: list[WorkItem] = await _guard(settings, token, reads.list_archived(settings, token, project_id))
        return [_summary_item(item) for item in items]

    @server.tool(title="List work items", annotations=READ)
    async def list_work_items(
        project_id: ProjectId,
        module_id: Annotated[str | None, Field(description="Only items in this module")] = None,
        state_id: Annotated[str | None, Field(description="Only items in this state")] = None,
        label_id: Annotated[str | None, Field(description="Only items carrying this label")] = None,
        limit: Annotated[int | None, Field(description="Maximum items to return", ge=0, le=1000)] = None,
    ) -> list[dict[str, Any]]:
        """List a project's work items, optionally filtered by module, state or label.

        Filtering happens inside this server because Plane Community Edition
        does not filter server-side.
        """
        token = current_user()
        items: list[WorkItem] = await _guard(
            settings,
            token,
            reads.list_work_items(
                settings,
                token,
                project_id,
                module_id=module_id,
                state_id=state_id,
                label_id=label_id,
                limit=limit,
            ),
        )
        return [_summary_item(item) for item in items]

    @server.tool(title="Get work item", annotations=READ)
    async def get_work_item(project_id: ProjectId, issue_id: IssueId) -> dict[str, Any]:
        """Read one work item, including its description."""
        token = current_user()
        item: WorkItem = await _guard(settings, token, reads.get_work_item(settings, token, project_id, issue_id))
        return {**_summary_item(item), "description_html": item.description_html}

    @server.tool(title="List comments", annotations=READ)
    async def list_comments(project_id: ProjectId, issue_id: IssueId) -> list[dict[str, Any]]:
        """List a work item's comments in the order Plane returns them."""
        token = current_user()
        comments = await _guard(settings, token, reads.list_comments(settings, token, project_id, issue_id))
        return [
            {
                "id": comment.get("id"),
                "comment_html": comment.get("comment_html", ""),
                "created_at": comment.get("created_at"),
                "actor_id": _actor_id(comment),
            }
            for comment in comments
        ]


def _actor_id(comment: dict[str, Any]) -> str | None:
    actor = comment.get("actor")
    if isinstance(actor, dict):
        return actor.get("id")
    return comment.get("created_by")
