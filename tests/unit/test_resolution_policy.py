from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from relance.crm.resolution import Obligation, decide
from relance.crm.scoring import score
from relance.extraction.output import Resolution
from relance.extraction.window import SourceVersion, Window

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)
CONTACT, OTHER = uuid4(), uuid4()


def inputs() -> Window:
    return Window(
        {
            "now": NOW.isoformat(),
            "timezone": "UTC",
            "conversation": {"type": "group", "knowledge": True},
            "participants": ["me", "p1", "p2"],
            "open_items": [],
            "examples": [],
            "context": [{"mid": "m1", "from": "me", "ts": NOW.isoformat(), "text": "Earlier"}],
            "new": [
                {"mid": "m2", "from": "me", "ts": NOW.isoformat(), "text": "Finished"},
                {"mid": "m3", "from": "p1", "ts": NOW.isoformat(), "text": "Finished"},
                {"mid": "m4", "from": "p2", "ts": NOW.isoformat(), "text": "Mark done"},
            ],
        },
        {
            "m1": SourceVersion(uuid4(), None, None, None, None),
            "m2": SourceVersion(uuid4(), None, None, None, None),
            "m3": SourceVersion(uuid4(), CONTACT, None, None, None),
            "m4": SourceVersion(uuid4(), OTHER, None, None, None),
        },
        {"me": None, "p1": CONTACT, "p2": OTHER},
        {1: 10},
    )


def test_strangers_and_old_owner_text_cannot_close_an_owner_obligation() -> None:
    window = inputs()
    item = Obligation(10, "open", "ask", CONTACT)
    for evidence in (["m4"], ["m1"], ["m1", "m4"], ["m2", "m4"], ["invented"]):
        proposal = Resolution(ref=1, outcome="done", sources=evidence, confidence=1)
        assert decide(window, proposal, item) is None
    proposal = Resolution(ref=1, outcome="done", sources=["m2"], confidence=0.8)
    assert decide(window, proposal, item) == "auto"
    assert decide(window, proposal, Obligation(10, "done", "ask", CONTACT)) is None
    assert decide(window, proposal, Obligation(20, "open", "ask", CONTACT)) is None


def test_confidence_counterparty_and_withdrawal_direction() -> None:
    window = inputs()
    waiting = Obligation(10, "snoozed", "waiting_on_them", CONTACT)
    assert (
        decide(window, Resolution(ref=1, outcome="done", sources=["m3"], confidence=0.7), waiting)
        == "maybe_done"
    )
    assert (
        decide(window, Resolution(ref=1, outcome="done", sources=["m3"], confidence=0.3), waiting)
        is None
    )
    assert (
        decide(
            window, Resolution(ref=1, outcome="withdrawn", sources=["m3"], confidence=1), waiting
        )
        is None
    )
    assert (
        decide(
            window, Resolution(ref=1, outcome="withdrawn", sources=["m2"], confidence=1), waiting
        )
        == "withdrawn"
    )
    ask = Obligation(10, "open", "ask", CONTACT)
    assert (
        decide(window, Resolution(ref=1, outcome="withdrawn", sources=["m3"], confidence=1), ask)
        == "withdrawn"
    )


def test_today_scoring_matches_date_age_vip_and_confidence_weights() -> None:
    assert (
        score(
            now=NOW,
            created_at=NOW - timedelta(days=15),
            due=NOW.date() - timedelta(days=1),
            vip=True,
            confidence=1,
        )
        == 100
    )
    assert (
        score(
            now=NOW, created_at=NOW - timedelta(days=7), due=NOW.date(), vip=False, confidence=0.8
        )
        == 50
    )
    assert (
        score(now=NOW, created_at=NOW, due=NOW.date() + timedelta(days=3), vip=False, confidence=0)
        == 20
    )
    assert (
        score(
            now=NOW,
            created_at=NOW + timedelta(days=1),
            due=NOW.date() + timedelta(days=4),
            vip=False,
            confidence=0,
        )
        == 8
    )
    assert score(now=NOW, created_at=NOW, due=None, vip=False, confidence=0) == 0
    with pytest.raises(ValueError, match="confidence"):
        score(now=NOW, created_at=NOW, due=None, vip=False, confidence=float("nan"))
