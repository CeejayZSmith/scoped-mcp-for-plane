"""Pydantic models for Plane's v1 payloads.

These describe the subset this server uses. Every model forbids nothing and
ignores unknown keys (`extra="ignore"` is pydantic's default for `BaseModel`
only if configured): Plane adds fields between versions, and a strict model
would break the moment it does. What we *do* send is typed strictly.

Shapes taken from Plane's API reference and its own TypeScript types; see
NOTES.md F5. `state` and `labels` arrive as nested objects when the list is
expanded, and as ids otherwise, so both are tolerated.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Uuid = Annotated[str, Field(min_length=1)]
Html = Annotated[str, Field(max_length=200_000)]

Priority = Literal["urgent", "high", "medium", "low", "none"]
StateGroup = Literal["backlog", "unstarted", "started", "completed", "cancelled"]

PRIORITIES: tuple[Priority, ...] = ("urgent", "high", "medium", "low", "none")


class PlaneModel(BaseModel):
    """Base: tolerate unknown fields, since Plane adds them between releases."""

    model_config = ConfigDict(extra="ignore", frozen=True)


class Project(PlaneModel):
    id: Uuid
    name: str = ""
    identifier: str = ""
    description: str = ""


class Module(PlaneModel):
    id: Uuid
    name: str = ""
    description: str = ""
    status: str | None = None
    project_id: Uuid | None = None


class StateRef(PlaneModel):
    """A state, possibly nested inside a work item."""

    id: Uuid
    name: str = ""
    group: str = ""
    color: str | None = None
    sequence: float | None = None


class LabelRef(PlaneModel):
    id: Uuid
    name: str = ""
    color: str | None = None
    parent: str | None = None


class MemberRef(PlaneModel):
    id: Uuid
    display_name: str = ""
    email: str | None = None


class WorkItem(PlaneModel):
    id: Uuid
    name: str = ""
    description_html: str = ""
    description_stripped: str | None = None
    priority: str = "none"
    sequence_id: int | None = None
    project_id: Uuid | None = None
    # Nested when expanded, an id string when not.
    state: StateRef | str | None = None
    labels: list[LabelRef | str] = Field(default_factory=list)
    assignees: list[MemberRef | str] = Field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None

    @property
    def state_id(self) -> str | None:
        if isinstance(self.state, StateRef):
            return self.state.id
        return self.state

    @property
    def state_group(self) -> str | None:
        return self.state.group if isinstance(self.state, StateRef) else None

    @property
    def label_ids(self) -> list[str]:
        return [label.id if isinstance(label, LabelRef) else label for label in self.labels]

    @property
    def assignee_ids(self) -> list[str]:
        return [member.id if isinstance(member, MemberRef) else member for member in self.assignees]


class Comment(PlaneModel):
    id: Uuid
    comment_html: str = ""
    comment_stripped: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    actor: Any | None = None
    # Plane reports the author as a nested `actor` or as an id.
    created_by: str | None = None


def _state_fields(state_id: str | None) -> dict[str, Any]:
    """The body field that sets a work item's state, spelled for every Plane.

    The parameter this server takes is `state_id`, and that is what CE reads.
    Other deployments (Cloud, and at least one CE release reported upstream)
    read `state`, and either one silently ignores the spelling it does not
    know: HTTP 200, `updated_at` moves, state unchanged (makeplane/plane-mcp-
    server#183, NOTES.md F7). Sending both is the only body that works without
    version sniffing.
    """
    if state_id is None:
        return {}
    return {"state_id": state_id, "state": state_id}


class CreateWorkItem(BaseModel):
    """Request body for POST .../issues/."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=255)]
    description_html: Html | None = None
    module_id: Uuid | None = None
    state_id: Uuid | None = None
    labels: list[Uuid] | None = None
    assignees: list[Uuid] | None = None
    priority: Priority | None = None

    def payload(self) -> dict[str, Any]:
        body = self.model_dump(exclude_none=True, exclude={"state_id"})
        body.update(_state_fields(self.state_id))
        return body


class UpdateWorkItem(BaseModel):
    """Request body for PATCH .../issues/{id}/. Only supplied fields are sent."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    description_html: Html | None = None
    module_id: Uuid | None = None
    state_id: Uuid | None = None
    labels: list[Uuid] | None = None
    assignees: list[Uuid] | None = None
    priority: Priority | None = None

    def payload(self) -> dict[str, Any]:
        body = self.model_dump(exclude_none=True, exclude={"state_id"})
        body.update(_state_fields(self.state_id))
        return body


class CreateComment(BaseModel):
    """Request body for POST .../issues/{id}/comments/."""

    model_config = ConfigDict(extra="forbid")

    comment_html: Annotated[str, Field(min_length=1, max_length=200_000)]
