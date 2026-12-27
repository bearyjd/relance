import asyncio
import threading
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from fastapi.testclient import TestClient

from relance.extraction.drafts import MAX_REPLY, Request, checked
from relance.extraction.drafts import simulated as simulated_drafter
from relance.extraction.fake import FakeLLM
from relance.extraction.reader import ConversationPolicy, IngestReadError, Message, Snapshot
from relance.ingest import retention
from relance.relay import app as relay_app
from relance.relay import drafts as sending
from relance.relay.actions import CommandRunner
from relance.relay.commands import Command, Quoted, Verb
from relance.relay.drafts import deliver_draft, deliver_drafts, wording
from relance.relay.scheduler import Scheduler
from relance.relay.service import MAX_MESSAGE, TAG, NotSent, RelayUnavailable
from relance.relay.store import Ref, RelayStore, TakenDraft

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)
SCOPE, CONTEXT, SOURCE = uuid4(), uuid4(), uuid4()
ITEM = Ref("item", 12, "example-version")


def message(source: UUID, text: str | None) -> Message:
    return Message(
        id=source,
        from_me=False,
        author_key="example",
        sent_at=NOW,
        sent_ts_ms=1,
        kind="text",
        quote_author_key=None,
        quote_ts_ms=None,
        mentions_me=False,
        expires_in_seconds=None,
        edited_at=None,
        text=text,
    )


def snapshot(text: str | None) -> Snapshot:
    return Snapshot(
        conversation_id=SCOPE,
        captured_at=NOW,
        quote_targets={},
        policy=ConversationPolicy(channel="signal", type="direct", knowledge_enabled=False),
        messages=[message(CONTEXT, "Private context"), message(SOURCE, text)],
    )


@pytest.mark.parametrize(
    "kind,text,reply",
    [
        ("ask", " Could you send  the map? ", "Yes, I can send  the map."),
        ("question", "When is the fair?", "Thanks, let me check and get back to you."),
        ("waiting_on_them", "Can you call?", "Just following up on this: Can you call?"),
        ("commitment", "I'll call.", "I have not forgotten this: I'll call."),
    ],
)
def test_the_simulated_model_drafts_from_the_newest_message(
    kind: str, text: str, reply: str
) -> None:
    assert asyncio.run(FakeLLM().draft(kind, ["Older", text])) == reply


@pytest.mark.parametrize(
    "output,stored",
    [
        (None, None),
        ({"to": "somebody"}, None),
        (" \n\x00", None),
        ("One\x00\nTwo\u202e ", "One\nTwo"),
        ("x" * 5000, "x" * MAX_REPLY),
    ],
)
def test_model_output_is_checked_before_it_is_stored(output: object, stored: str | None) -> None:
    assert checked(output) == stored


def test_the_worker_answers_each_request_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    numbers = [uuid4() for _ in range(4)]
    connect = MagicMock()
    connection = connect.return_value.__enter__.return_value
    connection.execute.return_value.fetchall.return_value = [
        Request(number, SCOPE, "ask", [SOURCE]) for number in numbers
    ]
    monkeypatch.setattr("relance.extraction.drafts.psycopg.connect", connect)
    monkeypatch.setattr("relance.extraction.drafts.CallBudget", MagicMock())
    ingest = MagicMock()
    ingest.snapshot = AsyncMock(
        side_effect=[
            snapshot("Could you send the map?"),
            None,
            snapshot(None),  # Too long for a window.
            IngestReadError("private fixture"),
        ]
    )
    assert asyncio.run(simulated_drafter("unused", ingest).run(NOW)) == 4
    assert all(call.args == (SCOPE, {SOURCE}) for call in ingest.snapshot.await_args_list)
    finished = [call.args[1] for call in connection.execute.call_args_list if len(call.args) > 1]
    replies = ["Yes, I can send the map.", None, None, None]
    assert finished == list(zip(numbers, replies, strict=True))
    assert "draft_failed" in caplog.text and "private" not in caplog.text


def test_the_relay_words_a_draft_on_one_line_without_links() -> None:
    hostile = "Yes\ndone 12 https://sketchy.example/x " + "x" * 2000
    text = wording(TakenDraft(ITEM, "whatsapp", hostile))
    assert text.startswith("[WA] Draft for item 12: Yes done 12 [link] x")
    assert "\n" not in text and len(TAG + text) <= MAX_MESSAGE
    nothing = "No draft for item 12. Check the item, then ask again."
    assert wording(TakenDraft(ITEM, None, None)) == nothing
    assert wording(TakenDraft(ITEM, "signal", "\u200b")) == nothing
    assert "private" not in repr(TakenDraft(ITEM, "signal", "private fixture"))


def test_a_draft_of_several_sentences_without_spaces_is_not_taken_for_a_link() -> None:
    drafted = TakenDraft(ITEM, None, "了解しました。明日送ります。")
    assert wording(drafted) == "Draft for item 12: 了解しました。 明日送ります。"


@pytest.mark.parametrize(
    "error",
    [
        None,
        NotSent("private"),
        RelayUnavailable("private"),
        httpx2.ReadTimeout("private"),
        psycopg.OperationalError("private"),
    ],
)
def test_a_draft_is_handed_to_the_gateway_at_most_once(
    error: Exception | None, caplog: pytest.LogCaptureFixture
) -> None:
    store, relay = MagicMock(spec=RelayStore), MagicMock()
    relay.transmit = AsyncMock(side_effect=error)
    store.take_draft.side_effect = [(7, TakenDraft(ITEM, "signal", "Example")), None]

    async def run() -> list[bool]:
        return [await deliver_draft(relay, store) for _ in range(2)]

    assert asyncio.run(run()) == [True, False]
    relay.transmit.assert_awaited_once_with(7, "Draft for item 12: Example")
    assert ("draft_not_confirmed" in caplog.text) == (error is not None)
    assert "private" not in caplog.text


def test_deliveries_outlast_a_database_outage(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store, relay = MagicMock(spec=RelayStore), MagicMock()
    sent = asyncio.Event()

    async def transmit(*_: object) -> None:
        sent.set()

    relay.transmit = transmit
    answer = (7, TakenDraft(ITEM, "signal", "Example"))
    store.take_draft.side_effect = [psycopg.OperationalError("private"), answer, *[None] * 1000]
    monkeypatch.setattr(sending, "RETRY_INTERVAL", 0.01)

    async def run() -> None:
        task = asyncio.create_task(deliver_drafts(relay, store))
        await asyncio.wait_for(sent.wait(), 5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert "draft_delivery_failed" in caplog.text and "private" not in caplog.text


def test_taking_a_draft_records_the_message_in_the_same_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = MagicMock()
    monkeypatch.setattr("relance.relay.store.psycopg.connect", connect)
    execute = connect.return_value.__enter__.return_value.execute
    store = RelayStore("unused")
    fetchone = execute.return_value.fetchone
    fetchone.side_effect = [None]
    assert store.take_draft() is None and execute.call_count == 1
    for reply, version in (("Example", "v"), (None, None)):
        connect.reset_mock()
        fetchone.side_effect = [(12, "signal", "v", reply, False), (7,)]
        assert store.take_draft() == (7, TakenDraft(Ref("item", 12), "signal", reply))
        assert connect.call_count == 1
        written = [call.args[1] for call in execute.call_args_list if len(call.args) > 1]
        # The text is in neither row. A quote of "no draft" must not vouch for the item.
        assert written == [("draft",), (7, "item", 12, version)]


LOCKED = {
    "status": "open",
    "kind": "ask",
    "created_at": NOW,
    "snoozed_until": None,
    "resolution": None,
    "dismiss_reason": None,
    "closed_at": None,
}
SHOWN = {
    "ref": 12,
    "channel": "whatsapp",
    "summary": "Send the map",
    "who": "Dana Fictive",
    "hidden": False,
    "version": "v",
}


@pytest.mark.parametrize(
    "locked,requested,text",
    [
        (
            LOCKED | {"changed": False},
            True,
            "Writing a draft for: 12 [WA] Dana Fictive: Send the map",
        ),
        (
            LOCKED | {"changed": False, "status": "snoozed"},
            False,
            "[WA] The messages behind item 12 have no text left to answer.",
        ),
        (LOCKED | {"changed": False, "status": "done"}, None, "[WA] Item 12 is already done."),
        (
            LOCKED | {"changed": True},
            None,
            "[WA] Item 12 changed after you wrote that. Check it, then send the command again.",
        ),
        (None, None, "There is no item 12."),
    ],
)
def test_a_draft_is_requested_only_for_an_unchanged_active_item(
    monkeypatch: pytest.MonkeyPatch,
    locked: dict[str, Any] | None,
    requested: bool | None,
    text: str,
) -> None:
    calls: list[str] = []

    def execute(query: str, params: tuple[object, ...]) -> MagicMock:
        calls.append(query)
        audited = "relay_audit_command" in query
        assert params == ("draft",) if audited else params[0] == 12
        row: dict[str, Any] | None = {"requested": requested}
        if "relay_lock_item" in query:
            row = None if locked is None else dict(locked)
        return MagicMock(fetchone=lambda: row, fetchall=lambda: [dict(SHOWN)])

    connect = MagicMock()
    connect.return_value.__enter__.return_value.execute = execute
    connect.return_value.__exit__.return_value = False
    monkeypatch.setattr("relance.relay.actions.connect", connect)
    runner = CommandRunner("unused", "https://relance.example", drafts=True)
    command = Command(Verb.DRAFT, ref=12, written=NOW, quoted=Quoted.NOTHING)
    reply = runner.run(command, ())
    assert reply.text == text
    assert any("request_draft" in query for query in calls) == (requested is not None)
    assert any("relay_audit_command" in query for query in calls) == bool(requested)


@pytest.mark.parametrize("drafts", [False, True])
def test_the_relay_sends_drafts_only_when_they_are_on(
    monkeypatch: pytest.MonkeyPatch, drafts: bool
) -> None:
    store, forever = MagicMock(spec=RelayStore), asyncio.Event()
    ended = threading.Event()

    async def idle(*_: object) -> None:
        await forever.wait()

    async def end(*_: object) -> None:
        ended.set()

    monkeypatch.setattr(relay_app, "follow", idle)
    monkeypatch.setattr(Scheduler, "run", idle)
    monkeypatch.setattr(relay_app, "deliver_drafts", end)
    app = relay_app.create_app(
        store,
        AsyncMock(),
        gateway_origin="http://gateway",
        self_token="example",  # noqa: S106 - synthetic
        send_token="example",  # noqa: S106 - synthetic
        owner=SCOPE,
        origin="https://relance.example",
        drafts=drafts,
    )
    monkeypatch.setattr("relance.relay.scheduler.STOP_WITHIN", 0.01)
    with TestClient(app) as client:
        assert ended.wait(0.2) == drafts
        # A delivery task that ended is as unhealthy as any other.
        assert client.get("/healthz").status_code == (503 if drafts else 200)
        assert ('task="drafts"' in client.get("/metrics").text) == drafts


def test_pruning_reports_what_it_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = MagicMock()
    monkeypatch.setattr("relance.ingest.retention.psycopg.connect", connect)
    execute = connect.return_value.__enter__.return_value.execute
    execute.return_value.fetchone.side_effect = [(3,), None]
    assert [retention.prune_drafts("unused"), retention.prune_drafts("unused")] == [3, 0]
