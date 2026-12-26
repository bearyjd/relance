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


def decided(row: dict[str, object]) -> MagicMock:
    cursor = MagicMock()
    cursor.fetchone.return_value = row
    return cursor


def test_candidate_decisions_map_database_refusals() -> None:
    store = CandidateStore("unused")
    transaction = MagicMock()
    conversation = uuid4()

    def decision() -> object:
        return store.decide(
            conversation, 1, Action.APPROVE, expected_revision=1, transaction=transaction
        )

    refusal = {"status": None, "note_id": None}
    transaction.execute.return_value = decided(
        {**refusal, "code": "not_found", "refusal": "No candidate matches"}
    )
    with pytest.raises(CandidateNotFound):
        decision()
    transaction.execute.return_value = decided(
        {**refusal, "code": "sources", "refusal": "The candidate has unavailable sources"}
    )
    with pytest.raises(InvalidDecision, match="unavailable sources") as refused:
        decision()
    assert refused.value.code == "sources"
    assert transaction.execute.call_args.args[1] == (conversation, 1, "approve", 1, None, None)


def test_user_edit_and_expiry_inputs_are_bounded() -> None:
    store = CandidateStore("unused")
    with pytest.raises(InvalidDecision, match="requires candidate text"):
        store.decide(uuid4(), 1, Action.EDIT, expected_revision=1)
    with pytest.raises(ValueError, match="batch size"):
        store.expire(limit=501)


def test_candidate_approval_is_one_database_decision() -> None:
    store = CandidateStore("unused")
    transaction = MagicMock()
    conversation, note = uuid4(), uuid4()
    transaction.execute.return_value = decided(
        {"status": "approved", "note_id": note, "code": None, "refusal": None}
    )
    result = store.decide(
        conversation, 1, Action.APPROVE, expected_revision=1, transaction=transaction
    )
    assert result.status == "approved" and result.note == note
    transaction.execute.assert_called_once()
    assert "knowledge.decide_candidate" in transaction.execute.call_args.args[0]

    transaction.reset_mock()
    transaction.execute.return_value = decided(
        {"status": "pending", "note_id": None, "code": None, "refusal": None}
    )
    store.decide(
        conversation,
        1,
        Action.EDIT,
        expected_revision=2,
        text=CandidateText(" Fixture ", " Synthetic "),
        transaction=transaction,
    )
    assert transaction.execute.call_args.args[1] == (
        conversation,
        1,
        "edit",
        2,
        "Fixture",
        "Synthetic",
    )
    with pytest.raises(InvalidDecision, match="size limit"):
        store.decide(
            conversation,
            1,
            Action.EDIT,
            expected_revision=2,
            text=CandidateText("", "Synthetic"),
            transaction=transaction,
        )
    transaction.execute.assert_called_once()
