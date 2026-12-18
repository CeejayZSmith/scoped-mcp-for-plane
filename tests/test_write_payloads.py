"""The exact body sent to Plane for the fields this server can set.

A rename in one direction or the other is a silent no-op on some Plane
deployments (NOTES.md F7), so the wire shape is pinned here: the caller's
`state_id` goes out as both spellings Plane is known to read.
"""

from __future__ import annotations

import pytest

from app.plane.schemas import CreateWorkItem, UpdateWorkItem

STATE = "33333333-3333-3333-3333-333333333333"
LABEL = "55555555-5555-5555-5555-555555555555"


def test_create_sends_the_state_under_both_names() -> None:
    body = CreateWorkItem(name="x", state_id=STATE).payload()
    assert body == {"name": "x", "state_id": STATE, "state": STATE}


def test_update_sends_the_state_under_both_names() -> None:
    assert UpdateWorkItem(state_id=STATE).payload() == {"state_id": STATE, "state": STATE}


def test_no_state_means_no_state_field() -> None:
    assert CreateWorkItem(name="x", priority="high").payload() == {"name": "x", "priority": "high"}
    assert UpdateWorkItem(name="x", labels=[LABEL]).payload() == {"name": "x", "labels": [LABEL]}


def test_an_absent_state_is_not_sent_as_null() -> None:
    body = UpdateWorkItem(name="x", state_id=None).payload()
    assert "state" not in body and "state_id" not in body


def test_a_blank_state_is_refused_rather_than_sent() -> None:
    with pytest.raises(ValueError):
        CreateWorkItem(name="x", state_id="")


def test_module_id_is_never_part_of_the_issue_body() -> None:
    """Membership is a relation, not an issue field (NOTES.md F10).

    Sending `module_id` here is what produced the original silent no-op: Plane
    ignores an unknown key and answers success. It is not a field of the body at
    all, so it cannot be sent by accident.
    """
    with pytest.raises(ValueError):
        CreateWorkItem(name="x", module_id=STATE)  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        UpdateWorkItem(module_id=STATE)  # type: ignore[call-arg]
    assert "module_id" not in CreateWorkItem(name="x").payload()
