import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from relance.extraction.reader import ConversationPolicy, Message
from relance.extraction.window import OpenReference, UnavailableWindow, build_window

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)
POLICY = ConversationPolicy(channel="signal", type="direct", knowledge_enabled=True)


def message(index: int, author: UUID | None = None, **updates: object) -> Message:
    fields: dict[str, object] = {
        "id": uuid4(),
        "from_me": author is None,
        "author_key": str(author) if author is not None else "me",
        "sent_at": NOW - timedelta(hours=1) + timedelta(seconds=index),
        "sent_ts_ms": index,
        "kind": "text",
        "quote_author_key": None,
        "quote_ts_ms": None,
        "mentions_me": False,
        "expires_in_seconds": None,
        "edited_at": None,
        "text": f"Synthetic message {index}",
    }
    fields.update(updates)
    return Message.model_validate(fields)


def test_window_bounds_and_uses_only_request_local_aliases() -> None:
    contact = uuid4()
    old = message(1, sent_at=NOW - timedelta(hours=73))
    context = [message(index) for index in range(2, 28)]
    ask = message(28, contact, quote_author_key="me", quote_ts_ms=27)
    followup = message(29, contact, quote_author_key="me", quote_ts_ms=1)
    window = build_window(
        POLICY,
        [followup, old, *reversed(context), ask],
        {ask.id, followup.id},
        [OpenReference(200_010, "waiting_on_them", contact, "Synthetic item")],
        now=NOW,
        timezone="UTC",
    )
    request = window.request
    assert len(request["context"]) == 20
    assert [row["mid"] for row in request["new"]] == ["m21", "m22"]
    assert request["new"][0]["quote"] == "m20"
    assert "quote" not in request["new"][1]
    assert window.participants == {"me": None, "p1": contact}
    assert window.sources["m21"].message_id == ask.id
    assert window.references == {1: 200_010}
    serialized = json.dumps(request)
    assert str(contact) not in serialized
    assert str(ask.id) not in serialized
    assert "200010" not in serialized
    assert "Synthetic item" not in repr(window)


def test_ambiguous_quotes_never_choose_a_source() -> None:
    first = message(2)
    other = message(2)
    fresh = message(3, uuid4(), quote_author_key="me", quote_ts_ms=2)
    window = build_window(POLICY, [first, other, fresh], {fresh.id}, [], now=NOW, timezone="UTC")
    assert "quote" not in window.request["new"][0]


def test_revoked_missing_and_duplicate_windows_fail_closed() -> None:
    fresh = message(1)
    with pytest.raises(UnavailableWindow, match="conversation is unavailable"):
        build_window(None, [fresh], {fresh.id}, [], now=NOW, timezone="UTC")
    with pytest.raises(UnavailableWindow, match="outside the available snapshot"):
        build_window(POLICY, [fresh], {uuid4()}, [], now=NOW, timezone="UTC")
    with pytest.raises(UnavailableWindow, match="duplicate messages"):
        build_window(POLICY, [fresh, fresh], {fresh.id}, [], now=NOW, timezone="UTC")
