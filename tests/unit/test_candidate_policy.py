from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from relance.knowledge.candidates import (
    Action,
    CandidateNotFound,
    CandidateStore,
    CandidateText,
    InvalidDecision,
    target_status,
)


def test_knowledge_owner_transitions() -> None:
    assert target_status("pending", Action.EDIT) == "pending"
    assert target_status("pending", Action.APPROVE) == "approved"
    assert target_status("pending", Action.REJECT) == "rejected"
    assert target_status("rejected", Action.UNDO) == "pending"
    for state in ("approved", "expired", "retracted"):
        with pytest.raises(InvalidDecision):
            target_status(state, Action.APPROVE)


def test_candidate_edits_normalize_and_limit_text() -> None:
    assert CandidateText(" Synthetic ", "  note ").normalized() == CandidateText(
        "Synthetic", "note"
    )
    with pytest.raises(InvalidDecision, match="size limit"):
        CandidateText(" ", "text").normalized()
    with pytest.raises(InvalidDecision, match="unsupported"):
        CandidateText("Fixture", "a\x00b").normalized()


def test_candidate_writes_fail_closed_before_creating_a_note() -> None:
    store = CandidateStore("unused")
    transaction = MagicMock()
    conversation = uuid4()
    now = datetime.now(UTC)

    def decision() -> None:
        store.decide(conversation, 1, Action.APPROVE, expected_revision=1, transaction=transaction)

    read_committed = MagicMock()
    read_committed.fetchone.return_value = {"transaction_isolation": "read committed"}
    no_scope = MagicMock()
    no_scope.fetchone.return_value = None
    transaction.execute.side_effect = [read_committed, no_scope]
    with pytest.raises(CandidateNotFound):
        decision()
    assert transaction.execute.call_count == 2

    consent = MagicMock()
    consent.fetchone.return_value = {"?column?": 1}
    candidate = MagicMock()
    candidate.fetchone.return_value = {
        "id": uuid4(),
        "status": "pending",
        "source_redacted": True,
        "subject": "Synthetic subject",
        "body": "Synthetic body",
        "updated_at": now,
        "revision": 1,
    }
    transaction.reset_mock()
    transaction.execute.side_effect = [read_committed, consent, candidate]
    with pytest.raises(InvalidDecision, match="source has been deleted"):
        decision()
    assert transaction.execute.call_count == 3

    stamp = MagicMock()
    stamp.fetchone.return_value = {"checked_at": now}
    linked = MagicMock()
    linked.fetchone.return_value = {"linked": 1, "unavailable": 0}
    available = MagicMock()
    available.fetchall.return_value = []
    candidate.fetchone.return_value["source_redacted"] = False
    transaction.reset_mock()
    not_rejected = MagicMock()
    not_rejected.fetchone.return_value = None
    transaction.execute.side_effect = [
        read_committed,
        consent,
        candidate,
        stamp,
        not_rejected,
        linked,
        available,
    ]
    with pytest.raises(InvalidDecision, match="unavailable sources"):
        decision()
    assert transaction.execute.call_count == 7


def test_user_edit_and_expiry_inputs_are_bounded() -> None:
    store = CandidateStore("unused")
    with pytest.raises(InvalidDecision, match="requires candidate text"):
        store.decide(uuid4(), 1, Action.EDIT, expected_revision=1)
    with pytest.raises(ValueError, match="batch size"):
        store.expire(limit=501)


def test_candidate_approval_checks_dependencies_before_enqueuing_vault_write() -> None:
    store = CandidateStore("unused")
    transaction = MagicMock()
    candidate, note, conversation = uuid4(), uuid4(), uuid4()
    now = datetime.now(UTC)

    def cursor(*, one: object = None, many: list[object] | None = None) -> MagicMock:
        result = MagicMock()
        result.fetchone.return_value = one
        result.fetchall.return_value = many or []
        return result

    transaction.execute.side_effect = [
        cursor(one={"transaction_isolation": "read committed"}),
        cursor(one={"enabled": True}),
        cursor(
            one={
                "id": candidate,
                "status": "pending",
                "source_redacted": False,
                "subject": "Synthetic subject",
                "body": "Synthetic fixture",
                "updated_at": now,
                "revision": 1,
            }
        ),
        cursor(one={"checked_at": now}),
        cursor(),
        cursor(one={"linked": 1, "unavailable": 0}),
        cursor(many=[{"id": uuid4()}]),
        cursor(),
        cursor(),
        cursor(one={"id": note}),
        cursor(),
    ]
    decision = store.decide(
        conversation, 1, Action.APPROVE, expected_revision=1, transaction=transaction
    )
    assert decision.note == note and decision.status == "approved"
    calls = transaction.execute.call_args_list
    assert "candidate_dependencies" in calls[6].args[0]
    assert calls[7].args[1][3:6] == (now, "approved", now)
    assert "VALUES (%s, 'vault', 'upsert')" in calls[-1].args[0]
    assert calls[-1].args[1] == (note,)
