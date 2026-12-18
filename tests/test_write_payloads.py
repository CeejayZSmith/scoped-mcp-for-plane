"""The exact body sent to Plane for the fields this server can set.

The caller's `state_id` is serialized under both spellings for Plane
compatibility. CE v1.5.1 can silently ignore a PATCH containing only `state_id`.
"""

from __future__ import annotations

import pytest
from conftest import LABEL_OPS as LABEL
from conftest import STATE_TODO as STATE
from pydantic import ValidationError

from app.plane.schemas import CreateWorkItem, UpdateWorkItem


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
    with pytest.raises(ValidationError, match="state_id"):
        CreateWorkItem(name="x", state_id="")


def test_work_item_payloads_reject_module_id() -> None:
    """Membership uses a separate relation request; Plane can ignore `module_id` in the body."""
    with pytest.raises(ValidationError, match="module_id"):
        CreateWorkItem(name="x", module_id=STATE)  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="module_id"):
        UpdateWorkItem(module_id=STATE)  # type: ignore[call-arg]
    assert "module_id" not in CreateWorkItem(name="x").payload()
