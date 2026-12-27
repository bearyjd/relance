import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from relance.extraction.examples import CorrectionExample, ScopedExample
from relance.extraction.reader import ConversationPolicy, Message, Snapshot
from relance.extraction.window import (
    OpenReference,
    OversizedSources,
    UnavailableWindow,
    build_window,
)
from relance.ingest.versions import SourceRevision

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)
CONVERSATION = uuid4()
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


def snapshot(rows: list[Message], quotes: dict[UUID, UUID] | None = None) -> Snapshot:
    return Snapshot(
        conversation_id=CONVERSATION,
        captured_at=NOW,
        quote_targets=quotes or {},
        policy=POLICY,
        messages=rows,
    )


def test_window_bounds_and_uses_only_request_local_aliases() -> None:
    contact = uuid4()
    old = message(1, sent_at=NOW - timedelta(hours=73))
    context = [message(index) for index in range(2, 28)]
    ask = message(28, contact, quote_author_key="me", quote_ts_ms=27)
    followup = message(29, contact, quote_author_key="me", quote_ts_ms=1)
    window = build_window(
        snapshot([followup, old, *reversed(context), ask], {ask.id: context[-1].id}),
        {ask.id, followup.id},
        [OpenReference(CONVERSATION, 200_010, "waiting_on_them", contact, "Synthetic item")],
        timezone="UTC",
    )
    request = window.prompt
    assert len(request["context"]) == 20
    assert [row["mid"] for row in request["new"]] == ["m21", "m22"]
    assert request["new"][0]["quote"] == "m20"
    assert "quote" not in request["new"][1]
    assert window.participants == {"me": None, "p1": contact}
    assert window.sources["m21"].message_id == ask.id
    assert window.new_sources == {"m21", "m22"}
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
    window = build_window(snapshot([first, other, fresh]), {fresh.id}, [], timezone="UTC")
    assert "quote" not in window.prompt["new"][0]


def test_revoked_missing_and_duplicate_windows_fail_closed() -> None:
    fresh = message(1)
    with pytest.raises(UnavailableWindow, match="conversation is unavailable"):
        build_window(None, {fresh.id}, [], timezone="UTC")
    with pytest.raises(UnavailableWindow, match="outside the available snapshot"):
        build_window(snapshot([fresh]), {uuid4()}, [], timezone="UTC")
    with pytest.raises(UnavailableWindow, match="duplicate messages"):
        build_window(snapshot([fresh, fresh]), {fresh.id}, [], timezone="UTC")


def test_open_items_must_belong_to_current_conversation() -> None:
    fresh = message(1)
    foreign = OpenReference(uuid4(), 1, "ask", None, "Synthetic item")
    with pytest.raises(UnavailableWindow, match="belong to"):
        build_window(snapshot([fresh]), {fresh.id}, [foreign], timezone="UTC")


def test_window_rejects_a_serialized_request_over_its_limit() -> None:
    rows = [message(index, text="☀" * 4000) for index in range(10)]
    with pytest.raises(UnavailableWindow, match="serialized size"):
        build_window(snapshot(rows), {row.id for row in rows}, [], timezone="UTC")


def test_window_removes_the_oldest_optional_context_to_fit() -> None:
    rows = [message(index, text="☀" * 4000) for index in range(10)]
    window = build_window(
        snapshot(rows, {rows[-1].id: rows[0].id}), {rows[-1].id}, [], timezone="UTC"
    )
    assert len(window.prompt["context"]) < len(rows) - 1
    assert window.prompt["new"][0]["text"] == rows[-1].text
    assert "quote" not in window.prompt["new"][0]
    assert "m1" not in window.sources


def test_window_reports_oversized_sources_by_id() -> None:
    fresh = message(1, text=None)
    captured = snapshot([fresh]).model_copy(update={"oversized_ids": [fresh.id]})
    with pytest.raises(OversizedSources) as error:
        build_window(captured, {fresh.id}, [], timezone="UTC")
    assert error.value.ids == {fresh.id}


def test_window_bounds_open_items_and_preserves_unknown_assignee() -> None:
    fresh = message(1)
    unknown = OpenReference(CONVERSATION, 1, "ask", None, "Synthetic unknown")
    oversized = OpenReference(CONVERSATION, 2, "ask", None, "☀" * 30_000)
    result = build_window(snapshot([fresh]), {fresh.id}, [unknown, oversized], timezone="UTC")
    assert result.references == {1: 1}
    assert result.prompt["open_items"][0]["who"] != "me"
    assert result.prompt["open_items"][0]["who"] in result.prompt["participants"]


def test_window_rechecks_a_snapshot_quote_against_its_target() -> None:
    fresh = message(2, quote_author_key="me", quote_ts_ms=3)
    later = message(3)
    result = build_window(
        snapshot([fresh, later], {fresh.id: later.id}), {fresh.id, later.id}, [], timezone="UTC"
    )
    assert "quote" not in result.prompt["new"][0]


def example(text: str, scope: UUID = CONVERSATION) -> ScopedExample:
    return ScopedExample(
        scope,
        CorrectionExample(action="wrong", excerpt=text, previous="ask", corrected="not a task"),
        (SourceRevision(uuid4(), None, None, None),),
    )


def test_examples_come_from_this_conversation_and_carry_their_sources() -> None:
    fresh = message(1)
    newest, oldest = example("Synthetic newest"), example("Synthetic oldest")
    window = build_window(
        snapshot([fresh]), {fresh.id}, [], timezone="UTC", examples=[newest, oldest]
    )
    assert window.prompt["examples"] == [
        newest.example.model_dump(),
        oldest.example.model_dump(),
    ]
    assert window.example_sources == {*newest.sources, *oldest.sources}
    for unusable in ([example("Synthetic", uuid4())], [newest] * 7):
        with pytest.raises(UnavailableWindow, match="Examples must belong"):
            build_window(snapshot([fresh]), {fresh.id}, [], timezone="UTC", examples=unusable)


def test_a_full_request_drops_the_oldest_examples_before_its_context() -> None:
    context, fresh = message(1), message(2, text="x" * (127 * 1024))
    newest, oldest = example("n" * 100), example("o" * 600)
    newest, oldest = (
        replace(row, expired=frozenset(source.id for source in row.sources))
        for row in (newest, oldest)
    )
    window = build_window(
        snapshot([context, fresh]), {fresh.id}, [], timezone="UTC", examples=[newest, oldest]
    )
    assert window.prompt["examples"] == [newest.example.model_dump()]
    # Only the examples the model sees tie its output to their sources.
    assert window.example_sources == set(newest.sources)
    assert window.expired_sources == newest.expired
    assert len(window.prompt["context"]) == 1


def test_a_direct_chat_names_the_other_person_when_only_the_owner_has_written() -> None:
    contact, fresh = uuid4(), message(1)
    seen = snapshot([fresh]).model_copy(update={"peer": contact})
    window = build_window(seen, {fresh.id}, [], timezone="UTC")
    assert window.participants == {"me": None, "p1": contact}
    assert window.prompt["participants"] == ["me", "p1"]
