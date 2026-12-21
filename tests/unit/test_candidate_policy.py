import pytest

from relance.knowledge.candidates import Action, CandidateText, InvalidDecision, target_status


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
