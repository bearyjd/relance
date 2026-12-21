from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from relance.crm.resolution import Obligation, ResolutionEvidence, recommend
from relance.crm.scoring import score
from relance.extraction.output import Resolution

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)
CONVERSATION, CONTACT, OTHER = uuid4(), uuid4(), uuid4()


def inputs() -> ResolutionEvidence:
    return ResolutionEvidence(
        CONVERSATION,
        {"m1": None, "m2": None, "m3": CONTACT, "m4": OTHER, "m5": OTHER},
        frozenset({"m2", "m3", "m4"}),
        {1: 10},
    )


def test_strangers_and_old_owner_text_cannot_close_an_owner_obligation() -> None:
    window = inputs()
    item = Obligation(CONVERSATION, 10, "open", "ask", CONTACT)
    for evidence in (["m4"], ["m1"], ["m1", "m4"], ["m2", "m4"], ["m2", "m5"], ["invented"]):
        proposal = Resolution(ref=1, outcome="done", sources=evidence, confidence=1)
        assert recommend(window, proposal, item) is None
    proposal = Resolution(ref=1, outcome="done", sources=["m2"], confidence=0.8)
    assert recommend(window, proposal, item) == "maybe_done"
    assert recommend(window, proposal, Obligation(CONVERSATION, 10, "done", "ask", CONTACT)) is None
    assert recommend(window, proposal, Obligation(CONVERSATION, 20, "open", "ask", CONTACT)) is None
    assert recommend(window, proposal, Obligation(uuid4(), 10, "open", "ask", CONTACT)) is None


def test_confidence_counterparty_and_withdrawal_direction() -> None:
    window = inputs()
    waiting = Obligation(CONVERSATION, 10, "snoozed", "waiting_on_them", CONTACT)
    assert (
        recommend(
            window, Resolution(ref=1, outcome="done", sources=["m3"], confidence=0.7), waiting
        )
        == "maybe_done"
    )
    assert (
        recommend(
            window, Resolution(ref=1, outcome="done", sources=["m3"], confidence=0.3), waiting
        )
        is None
    )
    assert (
        recommend(
            window, Resolution(ref=1, outcome="withdrawn", sources=["m3"], confidence=1), waiting
        )
        is None
    )
    assert (
        recommend(
            window, Resolution(ref=1, outcome="withdrawn", sources=["m2"], confidence=1), waiting
        )
        == "maybe_withdrawn"
    )
    ask = Obligation(CONVERSATION, 10, "open", "ask", CONTACT)
    assert (
        recommend(window, Resolution(ref=1, outcome="withdrawn", sources=["m3"], confidence=1), ask)
        == "maybe_withdrawn"
    )


def test_today_scoring_matches_date_age_vip_and_confidence_weights() -> None:
    assert (
        score(
            now=NOW,
            owner_today=NOW.date(),
            created_at=NOW - timedelta(days=15),
            due=NOW.date() - timedelta(days=1),
            vip=True,
            confidence=1,
        )
        == 100
    )
    assert (
        score(
            now=NOW,
            owner_today=NOW.date(),
            created_at=NOW - timedelta(days=7),
            due=NOW.date(),
            vip=False,
            confidence=0.8,
        )
        == 50
    )
    assert (
        score(
            now=NOW,
            owner_today=NOW.date(),
            created_at=NOW,
            due=NOW.date() + timedelta(days=3),
            vip=False,
            confidence=0,
        )
        == 20
    )
    assert (
        score(
            now=NOW,
            owner_today=NOW.date(),
            created_at=NOW + timedelta(days=1),
            due=NOW.date() + timedelta(days=4),
            vip=False,
            confidence=0,
        )
        == 8
    )
    assert (
        score(now=NOW, owner_today=NOW.date(), created_at=NOW, due=None, vip=False, confidence=0)
        == 0
    )
    with pytest.raises(ValueError, match="confidence"):
        score(
            now=NOW,
            owner_today=NOW.date(),
            created_at=NOW,
            due=None,
            vip=False,
            confidence=float("nan"),
        )


def test_score_uses_the_explicit_owner_calendar_date() -> None:
    assert (
        score(
            now=NOW,
            owner_today=NOW.date() - timedelta(days=1),
            created_at=NOW,
            due=NOW.date() - timedelta(days=1),
            vip=False,
            confidence=0,
        )
        == 32
    )
