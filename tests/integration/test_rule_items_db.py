"""P1-09: the two item rules without a model, run as the worker's restricted role.

A voice note from someone else raises an `fyi` item, and the owner's own thumbs up or check mark
marks an ask "maybe done". Neither may close anything.
"""

import asyncio
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from psycopg.rows import dict_row
from test_extraction_dispatch_db import Model, grant, role, step
from test_proposal_writes_db import OWNER, Chat, answer, database_url, entry, migrated

from relance.crm.items import Action, ItemStore, source_revisions
from relance.extraction.queue import ExtractionQueue
from relance.extraction.reader import IngestReader
from relance.ingest.app import create_app
from relance.ingest.identity import ContactBook
from relance.ingest.matrix_events import Message
from relance.ingest.matrix_store import MatrixStore
from relance.ingest.retention import expire_bodies
from relance.worker import build_jobs

__all__ = ["database_url", "migrated", "role"]
ME = str(OWNER)
NAME = "Alex Example"
ASK = "Could you send the plan?"
RAISED = {"summary": f"Voice note from {NAME}", "kind": "fyi", "status": "open"}


def chat_of(url: str, role: str, *, group: bool = False) -> Chat:
    chat = Chat(url, group=group)
    chat.queue = ExtractionQueue(role, crm=True)
    return chat


def voice(chat: Chat, author: str | None = None, *, voice_note: bool = True) -> dict[str, Any]:
    chat.clock += 1000
    recording = {"contentType": "audio/aac", "filename": "note.aac", "isVoiceNote": voice_note}
    body = chat._payload({"timestamp": chat.clock, "attachments": [recording]})
    envelope = chat._envelope(author or chat.contact, {"dataMessage": body})
    return {**envelope, "sourceName": NAME}


def record(chat: Chat, author: str | None = None) -> int:
    assert chat.ingest.ingest(voice(chat, author)) is not None
    return chat.clock


def react(
    chat: Chat,
    target: int,
    emoji: str = "👍",
    *,
    by: str = ME,
    remove: bool = False,
    at: int | None = None,
) -> None:
    chat.clock += 1000
    reaction = {
        "emoji": emoji,
        "targetAuthorUuid": chat.contact,
        "targetSentTimestamp": target,
        "isRemove": remove,
    }
    body = chat._payload({"timestamp": at or chat.clock, "reaction": reaction})
    assert chat.ingest.ingest(chat._envelope(by, {"dataMessage": body})) is not None


def ask(chat: Chat, kind: str = "ask") -> int:
    """An open item from the contact's message, stored the way a model's proposal is."""
    sent = chat.them(ASK)
    assert chat.write(answer([entry(kind, "p1", ASK, "m1")])).items == 1
    return sent


def state(chat: Chat) -> tuple[str, bool]:
    [item] = chat.items()
    return item["status"], item["maybe_done"]


def replay(chat: Chat) -> None:
    """Collect every event again from the start, as a new deployment does."""
    chat.run("UPDATE core.extraction_cursor SET seq = 0")
    chat.collect()


def still_open(chat: Chat) -> None:
    [item] = chat.items()
    with psycopg.connect(chat.url, row_factory=dict_row) as connection:
        ItemStore(chat.url).keep_open(
            chat.scope,
            item["ref"],
            transaction=connection,
            expected_updated_at=item["updated_at"],
            expected_sources=source_revisions(connection, [item["id"]])[item["id"]],
        )


def purge(chat: Chat, kind: str, target: UUID) -> None:
    [scope] = chat.rows("SELECT seen FROM core.web_purge_scope(%s, %s)", kind, target)
    [row] = chat.rows("SELECT core.web_request_purge(%s, %s, %s)", kind, target, scope["seen"])
    assert row == {"web_request_purge": "accepted"}
    while chat.queue.advance_purge():
        pass


def waiting(chat: Chat) -> None:
    """Wait until another session is blocked on a row lock."""
    for _ in range(200):
        if chat.rows(
            "SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
            "AND wait_event_type = 'Lock'"
        ):
            return
        time.sleep(0.02)
    raise AssertionError("Nothing waited for the lock")


# ------------------------------------------------------------------ voice notes


def test_a_voice_note_from_someone_else_raises_one_low_priority_item(
    database_url: str, role: str
) -> None:
    chat = chat_of(database_url, role)
    envelope = voice(chat)
    message = chat.ingest.ingest(envelope)
    assert message is not None and chat.ingest.ingest(envelope) is None
    chat.collect()
    replay(chat)
    [item] = chat.items()
    assert {key: item[key] for key in RAISED} == RAISED
    assert item["channel"] == "signal" and item["due_at"] is None and not item["maybe_done"]
    [contact] = chat.rows("SELECT id FROM ingest.identities WHERE value = %s", chat.contact)
    assert item["identity_id"] == contact["id"]
    assert chat.rows("SELECT item_id, message_id FROM crm.item_sources") == [
        {"item_id": item["id"], "message_id": message}
    ]
    assert chat.events(item["ref"]) == [("system", "voice_note")]
    # Low priority: it is in no highlight, and it ages out like any other `fyi`.
    assert chat.rows("SELECT ref FROM relay.open_items('-infinity', now())") == []
    ItemStore(role).apply_due(Action.AGED_OUT, now=datetime.now(UTC) + timedelta(days=8))
    assert chat.items()[0]["resolution"] == "aged_out"
    replay(chat)
    assert len(chat.items()) == 1
    record(chat)
    chat.collect()
    assert [row["status"] for row in chat.items()] == ["done", "open"]


def test_other_voice_notes_and_attachments_raise_nothing(database_url: str, role: str) -> None:
    direct, group = chat_of(database_url, role), chat_of(database_url, role, group=True)
    record(direct, ME)
    assert direct.ingest.ingest(voice(direct, voice_note=False)) is not None
    direct.them("[voice note]")
    record(group)
    stranger = voice(direct)
    stranger["sourceUuid"] = str(uuid4())  # A direct chat the owner never enabled.
    assert direct.ingest.ingest(stranger) is None
    for chat in (direct, group):
        chat.collect()
    assert direct.pending() and direct.items() == []


def test_a_bridged_voice_note_raises_an_item_on_its_own_channel(
    database_url: str, role: str
) -> None:
    chat = chat_of(database_url, role)
    bridge = MatrixStore(database_url, chat.protector, OWNER, set(), set())
    room, sender = "!synthetic:example.test", "@whatsapp_fixture:example.test"
    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        bridge.enable_bridged(room, "direct", "Bridged", knowledge=False, transaction=connection)
    at = time.time_ns() // 1_000_000 + 1000
    note = Message("$synthetic", sender, at, "voice_note", "[voice note]")
    bridge.apply(room, [note], {sender: NAME})
    chat.collect()
    assert [(row["summary"], row["channel"]) for row in chat.items()] == [
        (RAISED["summary"], "whatsapp")
    ]


def test_a_conversation_disabled_before_collection_raises_nothing(
    database_url: str, role: str
) -> None:
    chat = chat_of(database_url, role)
    sent = record(chat)
    assert chat.ingest.disable(chat.scope)
    chat.collect()
    # Even a caller that still names the message gets nothing.
    with psycopg.connect(role) as worker:
        worker.execute("SELECT crm.raise_voice_note(%s)", (chat.message(sent),))
    assert chat.items() == []
    # Enabled again, events the collector has not passed yet count, as they do for extraction.
    chat.enable()
    chat.collect()
    replay(chat)
    assert len(chat.items()) == 1


@pytest.mark.parametrize("crm", [True, False])
def test_the_deployed_worker_applies_both_rules_only_with_the_crm_setting(
    database_url: str, role: str, crm: bool
) -> None:
    chat = chat_of(database_url, role)
    target = ask(chat)
    grant(database_url, str(psycopg.conninfo.conninfo_to_dict(role)["user"]), extraction=False)
    record(chat)
    react(chat, target)

    async def run() -> None:
        token = secrets.token_hex(24)
        transport = httpx2.ASGITransport(app=create_app(chat.ingest, token))
        reader = IngestReader("http://ingest", token, transport=transport)
        jobs = build_jobs(role, reader, crm=crm, knowledge=True, keep_days=90)
        try:
            await next(job for job in jobs if job.name == "collect").run(datetime.now(UTC))
        finally:
            await reader.aclose()

    asyncio.run(run())
    raised = [(row["kind"], row["maybe_done"]) for row in chat.items()]
    assert raised == ([("ask", True), ("fyi", False)] if crm else [("ask", False)])
    assert len(chat.pending()) == 1


def test_a_deleted_voice_note_leaves_no_name_behind(database_url: str, role: str) -> None:
    chat = chat_of(database_url, role)
    early = record(chat)
    chat.erase(early)
    chat.collect()
    assert chat.items() == []
    late = record(chat)
    chat.collect()
    chat.erase(late)
    chat.collect()
    replay(chat)
    [item] = chat.items()
    assert item["summary"] == "Source deleted" and item["source_redacted"]
    assert item["status"] == "open"


def test_a_delete_during_collection_is_applied_by_the_next_one(
    database_url: str, role: str
) -> None:
    chat = chat_of(database_url, role)
    sent = record(chat)
    with psycopg.connect(role) as worker:
        worker.execute("SELECT crm.raise_voice_note(%s)", (chat.message(sent),))
        chat.erase(sent)  # Does not wait: the collector holds no lock that ingest needs.
    assert chat.items()[0]["summary"] == RAISED["summary"]
    chat.collect()
    assert [row["summary"] for row in chat.items()] == ["Source deleted"]


def test_an_expired_voice_note_keeps_its_item_until_it_is_deleted(
    database_url: str, role: str
) -> None:
    chat = chat_of(database_url, role)
    sent = record(chat)
    chat.collect()
    later = datetime.now(UTC) + timedelta(days=91)
    assert expire_bodies(role, days=90, now=later) == 1
    chat.collect()
    assert [row["summary"] for row in chat.items()] == [RAISED["summary"]]
    chat.erase(sent)
    chat.collect()
    assert [row["summary"] for row in chat.items()] == ["Source deleted"]


@pytest.mark.parametrize("kind", ["contact", "conversation"])
def test_a_purge_removes_both_kinds_of_trace(database_url: str, role: str, kind: str) -> None:
    chat = chat_of(database_url, role)
    react(chat, ask(chat))
    record(chat)
    chat.collect()
    assert [row["maybe_done"] for row in chat.items()] == [True, False]
    waits = record(chat)  # Not collected yet when the purge is requested.
    [contact] = chat.rows("SELECT contact_id FROM ingest.identities WHERE value = %s", chat.contact)
    message = chat.message(waits)
    purge(chat, kind, chat.scope if kind == "conversation" else contact["contact_id"])
    with psycopg.connect(role) as worker:
        worker.execute("SELECT crm.raise_voice_note(%s)", (message,))
    chat.collect()
    for table in ("crm.items", "crm.item_sources", "crm.item_events", "ingest.contacts"):
        assert chat.rows(f"SELECT * FROM {table}") == []  # noqa: S608 - fixed names


def test_a_merged_contact_gives_the_name_and_keeps_the_items(database_url: str, role: str) -> None:
    chat, other = chat_of(database_url, role), chat_of(database_url, role)
    record(chat)
    other.them("Hello")
    [source] = chat.rows("SELECT contact_id FROM ingest.identities WHERE value = %s", chat.contact)
    [target] = chat.rows("SELECT contact_id FROM ingest.identities WHERE value = %s", other.contact)
    chat.run(
        "UPDATE ingest.contacts SET display_name = 'Known name' WHERE id = %s", target["contact_id"]
    )
    ContactBook(database_url).merge(source["contact_id"], target["contact_id"])
    chat.collect()
    assert [row["summary"] for row in chat.items()] == ["Voice note from Known name"]
    assert chat.rows(
        "SELECT identity.contact_id FROM crm.items item "
        "JOIN ingest.identities identity ON identity.id = item.identity_id"
    ) == [target]


def test_the_name_in_the_item_reaches_no_prompt(database_url: str, role: str) -> None:
    chat = chat_of(database_url, role)
    record(chat)
    chat.them(ASK)
    model = Model()
    assert step(chat, role, model) == 1
    chat.them("Hello again")
    assert step(chat, role, model) == 1
    # The ask is shown to the model as an open item, the voice note is not.
    assert [[row["summary"] for row in prompt["open_items"]] for prompt in model.prompts] == [
        [],
        [ASK],
    ]
    assert NAME not in str(model.prompts)
    assert [row["kind"] for row in chat.items()] == ["fyi", "ask"]


# ------------------------------------------------------------------ reactions


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("emoji", ["👍", "👍🏽", "✅", "✔️"])
def test_your_reaction_marks_an_open_ask_and_never_closes_it(
    database_url: str, role: str, emoji: str, group: bool
) -> None:
    chat = chat_of(database_url, role, group=group)
    target = ask(chat)
    [before] = chat.items()
    react(chat, target, emoji)
    chat.collect()
    replay(chat)
    [item] = chat.items()
    assert (item["status"], item["maybe_done"], item["resolution"]) == ("open", True, None)
    assert item["updated_at"] > before["updated_at"]  # `done N` for the old version is refused.
    assert chat.events(item["ref"]) == [("pipeline", "extract"), ("system", "maybe_done")]


@pytest.mark.parametrize("emoji", ["❤️", "👎", "😂", "❌", "☑️", "👌"])
def test_another_emoji_marks_nothing(database_url: str, role: str, emoji: str) -> None:
    chat = chat_of(database_url, role)
    target = ask(chat)
    react(chat, target, emoji)
    chat.collect()
    assert state(chat) == ("open", False)
    # Changing it to a check mark counts from then on.
    react(chat, target, "✅")
    chat.collect()
    assert state(chat) == ("open", True)


@pytest.mark.parametrize("group", [False, True])
def test_a_reaction_by_someone_else_marks_nothing(
    database_url: str, role: str, group: bool
) -> None:
    chat = chat_of(database_url, role, group=group)
    target = ask(chat)
    react(chat, target, by=chat.contact)
    if group:
        react(chat, target, "✅", by=chat.stranger)
    chat.collect()
    assert state(chat) == ("open", False)


@pytest.mark.parametrize("kind", ["question", "waiting_on_them", "fyi"])
def test_a_reaction_marks_only_asks(database_url: str, role: str, kind: str) -> None:
    chat = chat_of(database_url, role)
    react(chat, ask(chat, kind))
    chat.collect()
    assert state(chat) == ("open", False)


def test_a_reaction_to_a_message_that_no_ask_cites_marks_nothing(
    database_url: str, role: str
) -> None:
    chat = chat_of(database_url, role)
    ask(chat)
    react(chat, chat.them("Unrelated"))
    chat.collect()
    assert state(chat) == ("open", False)


@pytest.mark.parametrize("action", [Action.DONE, Action.WRONG, Action.SNOOZE])
def test_a_reaction_keeps_the_status_the_owner_chose(
    database_url: str, role: str, action: Action
) -> None:
    chat = chat_of(database_url, role)
    target = ask(chat)
    [item] = chat.items()
    until = datetime.now(UTC) + timedelta(days=1) if action == Action.SNOOZE else None
    changed = ItemStore(database_url).apply_owner_action(
        chat.scope, item["ref"], action, until=until
    )
    react(chat, target)
    chat.collect()
    assert state(chat) == (changed.status, action == Action.SNOOZE)
    if action != Action.SNOOZE:
        # Bringing the item back is a later word than the reaction.
        chat.close(ASK, Action.UNDO)
        replay(chat)
        assert state(chat) == ("open", False)


def test_a_reaction_before_the_item_exists_counts_once_it_does(
    database_url: str, role: str
) -> None:
    chat = chat_of(database_url, role)
    target = chat.them(ASK)
    react(chat, target, "✅")
    assert step(chat, role, Model()) == 1
    assert state(chat) == ("open", True)
    chat.catch_up()
    still_open(chat)
    # A later pass over the same messages does not bring the mark back.
    chat.requeue(target)
    chat.them("Hello again")
    assert step(chat, role, Model()) == 1
    assert state(chat) == ("open", False)


def test_a_removed_reaction_counts_for_nothing_and_leaves_the_mark(
    database_url: str, role: str
) -> None:
    chat = chat_of(database_url, role)
    target = chat.them(ASK)
    react(chat, target)
    react(chat, target, remove=True)
    assert step(chat, role, Model()) == 1
    assert state(chat) == ("open", False)
    react(chat, target)
    chat.collect()
    react(chat, target, remove=True)
    chat.collect()
    replay(chat)
    assert state(chat) == ("open", True)
    still_open(chat)
    replay(chat)
    assert state(chat) == ("open", False)
    # Only a new reaction speaks again.
    chat.catch_up()
    react(chat, target)
    chat.collect()
    assert state(chat) == ("open", True)


def test_one_reaction_counts_once_even_from_a_phone_whose_clock_is_ahead(
    database_url: str, role: str
) -> None:
    chat = chat_of(database_url, role)
    target = ask(chat)
    react(chat, target, at=time.time_ns() // 1_000_000 + 120_000)
    chat.collect()
    assert state(chat) == ("open", True)
    still_open(chat)
    react(chat, target, "❤️", by=chat.contact)  # Its event makes the rule look again.
    replay(chat)
    assert state(chat) == ("open", False)


def test_a_reaction_to_the_text_before_an_edit_does_not_count(database_url: str, role: str) -> None:
    chat = chat_of(database_url, role)
    target = ask(chat)
    react(chat, target)
    chat.edit(target, "Could you send the plan and the budget?")
    chat.collect()
    assert state(chat) == ("open", False)
    react(chat, target, "✅")
    chat.collect()
    assert state(chat) == ("open", True)


def test_a_reaction_in_a_disabled_conversation_or_without_the_crm_marks_nothing(
    database_url: str, role: str
) -> None:
    chat = chat_of(database_url, role)
    target = ask(chat)
    react(chat, target)
    chat.queue = ExtractionQueue(role)
    chat.collect()
    assert state(chat) == ("open", False)
    assert chat.ingest.disable(chat.scope)
    with psycopg.connect(role) as worker:
        worker.execute(
            "SELECT crm.flag_done_reactions(%s, %s)", (chat.scope, [chat.message(target)])
        )
    assert state(chat) == ("open", False)


def test_a_deleted_or_expired_source_takes_its_reaction_along(database_url: str, role: str) -> None:
    chat = chat_of(database_url, role)
    target = ask(chat)
    react(chat, target)
    expire_bodies(role, days=90, now=datetime.now(UTC) + timedelta(days=91))
    chat.collect()
    assert state(chat) == ("open", False)
    chat.erase(target)
    chat.collect()
    assert chat.rows("SELECT * FROM ingest.reactions") == []
    assert (*state(chat), chat.items()[0]["summary"]) == ("open", False, "Source deleted")


@pytest.mark.parametrize("closes", [True, False])
def test_an_owner_action_in_progress_wins_over_the_reaction(
    database_url: str, role: str, closes: bool
) -> None:
    chat = chat_of(database_url, role)
    target = ask(chat)
    react(chat, target)
    chat.run("UPDATE crm.items SET maybe_done = %s", not closes)
    chat.catch_up()
    [item] = chat.items()
    with ThreadPoolExecutor(1) as pool:
        with psycopg.connect(database_url, row_factory=dict_row) as owner:
            if closes:
                ItemStore(database_url).apply_owner_action(
                    chat.scope, item["ref"], Action.DONE, transaction=owner
                )
            else:
                ItemStore(database_url).keep_open(
                    chat.scope,
                    item["ref"],
                    transaction=owner,
                    expected_updated_at=item["updated_at"],
                    expected_sources=source_revisions(owner, [item["id"]])[item["id"]],
                )
            collected = pool.submit(chat.collect)
            waiting(chat)
        collected.result(timeout=30)
    assert state(chat) == ("done" if closes else "open", False)


def test_only_the_worker_may_run_the_rules_and_it_still_cannot_write_items(
    database_url: str, role: str
) -> None:
    name = str(psycopg.conninfo.conninfo_to_dict(role)["user"])
    grant(database_url, name, extraction=False)
    chat = chat_of(database_url, role)
    sent = record(chat)
    chat.collect()
    assert len(chat.items()) == 1
    with psycopg.connect(database_url) as admin:
        assert admin.execute(
            "SELECT count(*) FROM pg_proc entry, aclexplode(entry.proacl) allowed "
            "WHERE entry.proname IN ('raise_voice_note', 'flag_done_reactions') "
            "AND allowed.grantee = 0"
        ).fetchone() == (0,)
    for statement in (
        "INSERT INTO crm.items (kind) VALUES ('ask')",
        "UPDATE crm.items SET maybe_done = true",
        "INSERT INTO crm.item_sources (item_id, message_id) VALUES (gen_random_uuid(), "
        "gen_random_uuid())",
        "SELECT emoji FROM ingest.reactions",
        "SELECT display_name FROM ingest.contacts",
    ):
        with psycopg.connect(role) as worker, pytest.raises(psycopg.errors.InsufficientPrivilege):
            worker.execute(statement.encode())
    # Its functions take no text and no status, so the most it can do is ask again.
    with psycopg.connect(role) as worker:
        worker.execute("SELECT crm.raise_voice_note(%s)", (chat.message(sent),))
    assert len(chat.items()) == 1
