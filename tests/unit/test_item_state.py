from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

import pytest

from relance.crm.items import Action, InvalidTransition, ItemState, ItemStore, plan_transition

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)
OLD = NOW - timedelta(days=8)


def test_owner_snooze_and_system_wake() -> None:
    state = ItemState("open", "ask", OLD)
    until = NOW + timedelta(hours=1)
    sleeping = plan_transition(state, Action.SNOOZE, NOW, until=until)
    assert sleeping.status == "snoozed" and sleeping.snoozed_until == until
    with pytest.raises(InvalidTransition, match="has not elapsed"):
        plan_transition(sleeping, Action.WAKE, NOW)
    assert plan_transition(sleeping, Action.WAKE, until) == state
    assert plan_transition(sleeping, Action.UNSNOOZE, NOW) == state


@pytest.mark.parametrize(
    "action,resolution",
    [
        (Action.DONE, "user"),
        (Action.AUTO_DONE, "auto"),
        (Action.WITHDRAWN, "withdrawn"),
    ],
)
def test_completion_of_a_snoozed_item_clears_its_timer(action: Action, resolution: str) -> None:
    sleeping = ItemState("snoozed", "fyi", OLD, NOW + timedelta(days=1))
    done = plan_transition(sleeping, action, NOW)
    assert done.status == "done" and done.resolution == resolution
    assert done.snoozed_until is None and done.closed_at == NOW
    assert plan_transition(done, Action.REOPEN, NOW) == ItemState("open", "fyi", OLD)


def test_only_an_open_item_ages_out() -> None:
    done = plan_transition(ItemState("open", "fyi", OLD), Action.AGED_OUT, NOW)
    assert done.status == "done" and done.resolution == "aged_out" and done.closed_at == NOW
    with pytest.raises(InvalidTransition, match="current state"):
        sleeping = ItemState("snoozed", "fyi", OLD, NOW + timedelta(days=1))
        plan_transition(sleeping, Action.AGED_OUT, NOW)


@pytest.mark.parametrize(
    "action,reason", [(Action.WRONG, "wrong"), (Action.NOT_A_TASK, "not_a_task")]
)
def test_dismissal_requires_undo_to_reopen(action: Action, reason: str) -> None:
    state = ItemState("open", "question", OLD)
    dismissed = plan_transition(state, action, NOW)
    assert dismissed.status == "dismissed" and dismissed.dismiss_reason == reason
    assert dismissed.resolution is None and dismissed.closed_at == NOW
    with pytest.raises(InvalidTransition):
        plan_transition(dismissed, Action.REOPEN, NOW)
    assert plan_transition(dismissed, Action.UNDO, NOW) == state


def test_invalid_times_and_transitions_fail_closed() -> None:
    state = ItemState("open", "ask", OLD)
    for action in (Action.WAKE, Action.UNDO, Action.UNSNOOZE):
        with pytest.raises(InvalidTransition, match="current state"):
            plan_transition(state, action, NOW)
    with pytest.raises(InvalidTransition, match="future time"):
        plan_transition(state, Action.SNOOZE, NOW, until=NOW)
    with pytest.raises(InvalidTransition, match="timezone-aware"):
        plan_transition(state, Action.SNOOZE, NOW, until=NOW.replace(tzinfo=None))
    with pytest.raises(InvalidTransition, match="Only snoozing"):
        plan_transition(state, Action.DONE, NOW, until=NOW + timedelta(hours=1))
    with pytest.raises(InvalidTransition, match="seven days"):
        plan_transition(ItemState("open", "fyi", NOW), Action.AGED_OUT, NOW)
    with pytest.raises(InvalidTransition, match="Only an FYI"):
        plan_transition(state, Action.AGED_OUT, NOW)
    with pytest.raises(InvalidTransition, match="current state"):
        plan_transition(plan_transition(state, Action.DONE, NOW), Action.AUTO_DONE, NOW)


def test_raw_action_is_rejected_before_opening_a_transaction() -> None:
    for value in ("done", "unsupported"):
        with pytest.raises(InvalidTransition, match="Unknown item action"):
            ItemStore("unused").apply_owner_action(uuid4(), 1, cast(Action, value))
