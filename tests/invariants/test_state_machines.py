"""P2-08: only the transitions drawn in STATE_MACHINES.md happen. Everything else raises."""

from datetime import UTC, datetime, timedelta

import pytest

from relance.crm.items import RULES, Action, InvalidTransition, ItemState, Status, plan_transition
from relance.knowledge.candidates import Action as Decision
from relance.knowledge.candidates import InvalidDecision, target_status
from relance.knowledge.candidates import Status as CandidateStatus

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)
STATUSES: tuple[Status, ...] = ("open", "snoozed", "done", "dismissed")
# Written out from the diagram, not read from the code under test.
ITEM = {
    ("open", Action.SNOOZE): ("snoozed", "user"),
    ("snoozed", Action.WAKE): ("open", "system"),
    ("snoozed", Action.UNSNOOZE): ("open", "user"),
    ("open", Action.DONE): ("done", "user"),
    ("snoozed", Action.DONE): ("done", "user"),
    ("open", Action.AUTO_DONE): ("done", "pipeline"),
    ("snoozed", Action.AUTO_DONE): ("done", "pipeline"),
    ("open", Action.WITHDRAWN): ("done", "pipeline"),
    ("snoozed", Action.WITHDRAWN): ("done", "pipeline"),
    ("open", Action.AGED_OUT): ("done", "system"),
    ("snoozed", Action.AGED_OUT): ("done", "system"),
    ("open", Action.NOT_A_TASK): ("dismissed", "user"),
    ("snoozed", Action.NOT_A_TASK): ("dismissed", "user"),
    ("open", Action.WRONG): ("dismissed", "user"),
    ("snoozed", Action.WRONG): ("dismissed", "user"),
    ("done", Action.REOPEN): ("open", "user"),
    ("done", Action.UNDO): ("open", "user"),
    ("dismissed", Action.UNDO): ("open", "user"),
}
CANDIDATE = {
    ("pending", Decision.EDIT): "pending",
    ("pending", Decision.APPROVE): "approved",
    ("pending", Decision.REJECT): "rejected",
    ("rejected", Decision.UNDO): "pending",
}


@pytest.mark.parametrize("action", Action)
@pytest.mark.parametrize("status", STATUSES)
def test_an_item_moves_only_along_the_diagram(status: Status, action: Action) -> None:
    state = ItemState(status, "fyi", NOW - timedelta(days=30), snoozed_until=NOW)
    until = NOW + timedelta(days=1) if action == Action.SNOOZE else None
    if (status, action) not in ITEM:
        with pytest.raises(InvalidTransition):
            plan_transition(state, action, NOW, until=until)
        return
    target, actor = ITEM[status, action]
    assert plan_transition(state, action, NOW, until=until).status == target
    assert RULES[action].actor == actor


def test_the_pipeline_only_ever_closes() -> None:
    assert {(rule.target, rule.allowed) for rule in RULES.values() if rule.actor == "pipeline"} == {
        ("done", frozenset({"open", "snoozed"}))
    }


@pytest.mark.parametrize("action", Decision)
@pytest.mark.parametrize("status", ["pending", "approved", "rejected", "expired", "retracted"])
def test_a_candidate_moves_only_along_the_diagram(
    status: CandidateStatus, action: Decision
) -> None:
    if (status, action) not in CANDIDATE:
        with pytest.raises(InvalidDecision):
            target_status(status, action)
        return
    assert target_status(status, action) == CANDIDATE[status, action]
