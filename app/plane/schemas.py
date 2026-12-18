"""Pydantic models for Plane's v1 payloads.

Response models tolerate extra fields from different Plane versions.
Requests use the same UUID, priority and text constraints as the MCP tools.

Work item state, labels and assignees can be returned as UUIDs or expanded
objects. See the payload variants in `docs/plane-rest-v1.md`.
"""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def _resource_id(value: str) -> str:
    try:
        canonical = str(UUID(value))
    except ValueError:
        raise ValueError("expected a UUID in 8-4-4-4-12 format") from None
    if value.lower() != canonical:
        raise ValueError("expected a UUID in 8-4-4-4-12 format")
    return canonical


# Inputs have a stricter contract than IDs returned by different Plane versions.
ResourceId = Annotated[str, AfterValidator(_resource_id), Field(json_schema_extra={"format": "uuid"})]
ResponseId = Annotated[str, Field(min_length=1)]
Html = Annotated[str, Field(max_length=200_000)]
WorkItemTitle = Annotated[str, Field(min_length=1, max_length=255, pattern=r"\S")]
CommentHtml = Annotated[str, Field(min_length=1, max_length=200_000, pattern=r"\S")]

Priority = Literal["urgent", "high", "medium", "low", "none"]
StateGroup = Literal["backlog", "unstarted", "started", "completed", "cancelled"]


class PlaneModel(BaseModel):
    """Base: tolerate unknown fields, since Plane adds them between releases."""

    model_config = ConfigDict(extra="ignore", frozen=True)


class Project(PlaneModel):
    id: ResponseId
    name: str = ""
    identifier: str = ""
    description: str = ""


class Module(PlaneModel):
    id: ResponseId
    name: str = ""
    description: str = ""
    status: str | None = None
    project_id: ResponseId | None = None


class StateRef(PlaneModel):
    """A state, possibly nested inside a work item."""

    id: ResponseId
    name: str = ""
    group: str = ""
    color: str | None = None
    sequence: float | None = None


class LabelRef(PlaneModel):
    id: ResponseId
    name: str = ""
    color: str | None = None
    parent: str | None = None


class MemberRef(PlaneModel):
    id: ResponseId
    display_name: str = ""
    email: str | None = None


class ModuleRef(PlaneModel):
    """A module reference used to summarize work-item membership."""

    id: ResponseId
    name: str = ""


class WorkItem(PlaneModel):
    id: ResponseId
    name: str = ""
    description_html: str = ""
    description_stripped: str | None = None
    priority: str = "none"
    sequence_id: int | None = None
    project_id: ResponseId | None = None
    # Nested when expanded, an id string when not.
    state: StateRef | str | None = None
    labels: list[LabelRef | str] = Field(default_factory=list)
    assignees: list[MemberRef | str] = Field(default_factory=list)
    # Services populate membership from each module's relation endpoint when
    # returning enriched work items.
    modules: list[ModuleRef] = Field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None
    archived_at: str | None = None

    @property
    def state_id(self) -> str | None:
        if isinstance(self.state, StateRef):
            return self.state.id
        return self.state

    @property
    def label_ids(self) -> list[str]:
        return [label.id if isinstance(label, LabelRef) else label for label in self.labels]

    @property
    def assignee_ids(self) -> list[str]:
        return [member.id if isinstance(member, MemberRef) else member for member in self.assignees]

    def with_modules(self, modules: list[ModuleRef]) -> WorkItem:
        """Attach validated module references without revalidating the item."""
        return self.model_copy(update={"modules": modules})


class Comment(PlaneModel):
    id: ResponseId
    comment_html: str = ""
    comment_stripped: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    # Plane reports the author as a nested `actor` or as an id.
    actor: object = None
    created_by: str | None = None


def _state_fields(state_id: str | None) -> dict[str, str]:
    """Send both state field spellings in one write.

    CE v1.5.1 applies `state` and can accept a PATCH with only `state_id`
    without changing the state. Keep both spellings for version compatibility
    and verify the stored state with a separate read.
    """
    if state_id is None:
        return {}
    return {"state_id": state_id, "state": state_id}


class CreateWorkItem(BaseModel):
    """Request body for POST .../issues/.

    Module membership is a separate relation written through the module's
    endpoint. Plane can accept this body while silently ignoring `module_id`.
    """

    model_config = ConfigDict(extra="forbid")

    name: WorkItemTitle
    description_html: Html | None = None
    state_id: ResourceId | None = None
    labels: list[ResourceId] | None = None
    assignees: list[ResourceId] | None = None
    priority: Priority | None = None

    def payload(self) -> dict[str, object]:
        body: dict[str, object] = self.model_dump(exclude_none=True, exclude={"state_id"})
        body.update(_state_fields(self.state_id))
        return body


class UpdateWorkItem(BaseModel):
    """Request body for PATCH .../issues/{id}/. Only supplied fields are sent.

    `module_id` is absent for the same reason as on create.
    """

    model_config = ConfigDict(extra="forbid")

    name: WorkItemTitle | None = None
    description_html: Html | None = None
    state_id: ResourceId | None = None
    labels: list[ResourceId] | None = None
    assignees: list[ResourceId] | None = None
    priority: Priority | None = None

    def payload(self) -> dict[str, object]:
        body: dict[str, object] = self.model_dump(exclude_none=True, exclude={"state_id"})
        body.update(_state_fields(self.state_id))
        return body


class CreateComment(BaseModel):
    """Request body for POST .../issues/{id}/comments/."""

    model_config = ConfigDict(extra="forbid")

    comment_html: CommentHtml
