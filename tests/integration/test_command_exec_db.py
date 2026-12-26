"""P3-01 to P3-03: run every verb, typed and quoted, under the deployed relay grants.

Replies go through the real gateway to the simulated Signal account. All data is fictional.
"""

import asyncio
import json
import os
import random
import string
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from secrets import token_bytes, token_hex
from typing import Any
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.store import IngestStore
from relance.relay.actions import CommandRunner
from relance.relay.commands import parse
from relance.relay.gateway.app import GatewayTokens, create_app
from relance.relay.gateway.signal import SignalAdapter, SignalConnection, classify
from relance.relay.service import TAG, ZONE, Message, Relay
from relance.relay.store import Kind, Ref, RelayStore

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "tools" / "fake-signal" / "server.py"
CORPUS = ROOT / "eval" / "synthetic" / "corpus.jsonl"
OWNER = UUID("00000000-0000-4000-8000-000000000001")
ORIGIN = "https://relance.example"
ROLE = "relance_command_fixture"
TOKENS = GatewayTokens(*(token_hex(24) for _ in range(3)))
LATER = (datetime.now(UTC) + timedelta(days=3)).date()
CLEAR = (
    "TRUNCATE relay.outbound, relay.outbound_refs, relay.commands, crm.items, crm.contact_prefs, "
    "knowledge.candidates, knowledge.notes, knowledge.sink_deliveries, ingest.conversations, "
    "ingest.contacts, ingest.events CASCADE"
)
WATCHED = (
    "crm.items",
    "crm.item_events",
    "crm.contact_prefs",
    "crm.corrections",
    "knowledge.candidates",
    "knowledge.candidate_events",
    "knowledge.notes",
    "knowledge.sink_deliveries",
    "ingest.conversations",
    "ingest.messages",
    "ingest.events",
)


def db(query: str, *params: object) -> list[tuple[Any, ...]]:
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        cursor = connection.execute(query.encode(), params)
        return cursor.fetchall() if cursor.description else []


def state() -> dict[str, list[str]]:
    """Every row a command could change."""
    return {
        table: [row[0] for row in db(f"SELECT t::text FROM {table} t ORDER BY 1")]  # noqa: S608
        for table in WATCHED
    }


class World:
    """One enabled conversation, and a relay that answers through the gateway."""

    def __init__(self, url: str, socket: Path) -> None:
        self.socket = socket
        self.store = RelayStore(url)
        self.runner = CommandRunner(url, ORIGIN)
        self.ingest = IngestStore(
            os.environ["DATABASE_URL"], FieldProtector(token_bytes(32)), OWNER
        )
        self.stamps = count(int(time.time() * 1000) - 60_000)
        self.contact = str(uuid4())
        self.scope = self.ingest.enable(self.contact, "direct", "Dana Fictive", knowledge=True)
        self.source = self.receive("Synthetic body text")
        db("UPDATE ingest.contacts SET display_name = 'Dana Fictive'")

    def receive(self, text: str, contact: str | None = None) -> UUID:
        data = {"timestamp": next(self.stamps), "message": text}
        found = self.ingest.ingest({"sourceUuid": contact or self.contact, "dataMessage": data})
        assert found is not None
        return found

    def edit(self) -> None:
        [(sent,)] = db("SELECT sent_ts_ms FROM ingest.messages WHERE id = %s", self.source)
        data = {"timestamp": next(self.stamps), "message": "Edited synthetic body"}
        edit = {"targetSentTimestamp": sent, "dataMessage": data}
        self.ingest.ingest({"sourceUuid": self.contact, "editMessage": edit})

    def erase(self) -> None:
        [(sent,)] = db("SELECT sent_ts_ms FROM ingest.messages WHERE id = %s", self.source)
        data = {"timestamp": next(self.stamps), "remoteDelete": {"targetTimestamp": sent}}
        self.ingest.ingest({"sourceUuid": self.contact, "dataMessage": data})

    def item(self, summary: str = "Send the example draft", due: datetime | None = None) -> int:
        [(ref, key)] = db(
            "INSERT INTO crm.items (kind, channel, conversation_id, identity_id, summary, "
            "confidence, due_at, created_at, updated_at) SELECT 'ask', 'signal', %s, "
            "author_identity_id, %s, 0.82, %s, now() - interval '1 day', now() - interval '1 day' "
            "FROM ingest.messages WHERE id = %s RETURNING ref, id",
            self.scope,
            summary,
            due,
            self.source,
        )
        db("INSERT INTO crm.item_sources (item_id, message_id) VALUES (%s, %s)", key, self.source)
        return int(ref)

    def candidate(self, subject: str = "Synthetic subject") -> int:
        [(ref, key)] = db(
            "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, confidence, "
            "updated_at) VALUES ('decision', %s, %s, 'Synthetic fact', 0.9, "
            "now() - interval '1 day') RETURNING ref, id",
            self.scope,
            subject,
        )
        for table in ("candidate_sources", "candidate_dependencies"):
            db(
                f"INSERT INTO knowledge.{table} "  # noqa: S608
                "(candidate_id, message_id, source_version_set) VALUES (%s, %s, true)",
                key,
                self.source,
            )
        return int(ref)

    async def _handle(self, frames: list[dict[str, Any]], posts: tuple[Message, ...] = ()) -> None:
        gateway = create_app(SignalAdapter(self.socket, OWNER), TOKENS)
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=gateway), base_url="http://gateway"
        ) as client:
            relay = Relay(self.store, client, TOKENS.send, OWNER, dispatch=self.runner)
            for post in posts:
                await relay.post(post)
            for frame in frames:
                await relay.handle(frame)

    def handle(self, *frames: dict[str, Any]) -> None:
        asyncio.run(self._handle(list(frames)))

    def highlight(self, *refs: Ref) -> int:
        """Post what is visible now, and return the timestamp a quote-reply would name."""
        shown = tuple(replace(ref, version=visible_version(ref)) for ref in refs)
        asyncio.run(self._handle([], (Message("digest", "Synthetic highlight", shown),)))
        [(stamp,)] = db("SELECT sent_ts_ms FROM relay.outbound ORDER BY id DESC LIMIT 1")
        return int(stamp)

    def say(self, text: str, quoting: int | None = None, *, ago: float = 0) -> None:
        stamp = int((time.time() - ago) * 1000)
        self.handle(note_to_self(text, stamp, quoting))


def visible_version(ref: Ref) -> str | None:
    query = (
        "SELECT version FROM crm.relay_items(%s, NULL)"
        if ref.kind == "item"
        else "SELECT revision::text FROM knowledge.candidates WHERE ref = %s"
    )
    rows = db(query, ref.number)
    return rows[0][0] if rows else None


@contextmanager
def held_before_commit(change: Callable[[], None]) -> Iterator[Callable[[], None]]:
    """Start a real ingest write and stop it before its event. Yields what lets it commit."""
    with ThreadPoolExecutor(1) as pool, psycopg.connect(os.environ["DATABASE_URL"]) as holder:
        holder.execute("SELECT pg_advisory_xact_lock(72, 2)")
        writing: Future[None] = pool.submit(change)
        wait_for_blocked("advisory")

        def release() -> None:
            holder.commit()
            writing.result(timeout=5)

        try:
            yield release
        finally:
            holder.rollback()


def wait_for_blocked(kind: str) -> None:
    for _ in range(200):
        if db("SELECT 1 FROM pg_locks WHERE NOT granted AND locktype = %s", kind):
            return
        time.sleep(0.02)
    raise AssertionError("Nothing waited")


def note_to_self(text: str, stamp: int, quoting: int | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {"timestamp": stamp, "message": text}
    if quoting is not None:
        data["quote"] = {"id": quoting, "authorUuid": str(OWNER)}
    return {"sourceUuid": str(OWNER), "timestamp": stamp, "dataMessage": data}


@pytest.fixture(scope="module")
def signal_socket(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    folder = tmp_path_factory.mktemp("signal")
    folder.chmod(0o700)
    path = folder / "signal.sock"
    process = subprocess.Popen(
        [sys.executable, str(SERVER), "--socket", str(path), "--mode", "silent"]
    )
    try:
        for _ in range(250):
            if path.exists():
                break
            time.sleep(0.02)
        yield path
    finally:
        process.terminate()
        process.wait(timeout=5)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Texts the gateway asked Signal to send, each checked to name only the owner."""
    texts: list[str] = []
    call = SignalConnection._call

    async def record(self: SignalConnection, method: str, **params: Any) -> object:
        if method != "listAccounts":
            assert method == "send"
            assert params == {"noteToSelf": True, "notifySelf": False, "message": params["message"]}
            texts.append(params["message"])
        return await call(self, method, **params)

    monkeypatch.setattr(SignalConnection, "_call", record)
    return texts


@pytest.fixture
def world(signal_socket: Path, sent: list[str]) -> Iterator[World]:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    password = token_hex(24)
    db(CLEAR)
    with psycopg.connect(url) as connection:
        connection.execute("UPDATE relay.command_rate SET attempts = '{}', told_at = NULL")
        connection.execute(
            "CREATE OR REPLACE VIEW core.compose_deployment AS "
            "SELECT value FROM core.settings WHERE key = 'compose_deployment'"
        )
        connection.execute(f"CREATE ROLE {ROLE} LOGIN PASSWORD '{password}'")
        for grant in GRANTS:
            if "relance_relay" in grant:
                connection.execute(grant.replace("relance_relay", ROLE).encode())
    try:
        yield World(make_conninfo(url, user=ROLE, password=password), signal_socket)
    finally:
        db(CLEAR)
        with psycopg.connect(url) as connection:
            connection.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(ROLE)))
            connection.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(ROLE)))


@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize(
    "verb,event,row",
    [
        ("done", "done", ("done", "user", None)),
        ("snooze", "snooze", ("snoozed", None, LATER)),
    ],
)
def test_item_commands(
    world: World, sent: list[str], quoted: bool, verb: str, event: str, row: tuple[object, ...]
) -> None:
    ref = world.item()
    other = world.item("An untouched item")
    when = f" {LATER}" if verb == "snooze" else ""
    if quoted:
        world.say(verb + when, world.highlight(Ref("item", ref)))
    else:
        world.say(f"{verb} {ref}{when}")
    found = db(
        "SELECT status, resolution, (snoozed_until AT TIME ZONE 'UTC')::date FROM crm.items "
        "WHERE ref = %s",
        ref,
    )
    assert found == [row]
    assert db("SELECT status FROM crm.items WHERE ref = %s", other) == [("open",)]
    assert db("SELECT actor, event, from_status, to_status FROM crm.item_events") == [
        ("user", event, "open", row[0])
    ]
    label = f"{ref} Dana Fictive: Send the example draft"
    until = f"Snoozed until {LATER.day} {LATER:%b %Y}, 07:00 UTC:"
    assert sent[-1] == f"{TAG}{'Done:' if verb == 'done' else until} {label}"
    assert db("SELECT verb, outcome FROM relay.commands") == [(verb, "done")]


@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize("verb,status", [("approve", "approved"), ("reject", "rejected")])
def test_candidate_commands(
    world: World, sent: list[str], quoted: bool, verb: str, status: str
) -> None:
    ref = world.candidate()
    if quoted:
        world.say(verb, world.highlight(Ref("candidate", ref)))
    else:
        world.say(f"{verb} {ref}")
    assert db("SELECT status FROM knowledge.candidates") == [(status,)]
    assert db("SELECT actor, event FROM knowledge.candidate_events") == [("user", verb)]
    notes = db(
        "SELECT n.origin, n.subject, d.sink, d.op FROM knowledge.notes n "
        "JOIN knowledge.sink_deliveries d ON d.note_id = n.id"
    )
    approved = [("candidate", "Synthetic subject", "vault", "upsert")]
    assert notes == (approved if verb == "approve" else [])
    assert sent[-1] == f"{TAG}{status.capitalize()} candidate {ref}."


@pytest.mark.parametrize("quoted", [False, True])
def test_reading_commands_answer_in_one_line_and_change_nothing(
    world: World, sent: list[str], quoted: bool
) -> None:
    late = datetime.now(UTC) - timedelta(days=1)
    first = world.item("Read https://sketchy.example/x\nand reply")
    [_, *_] = [world.item(f"Filler number {n}") for n in range(5)]
    due = world.item("Return the example book", late)
    [(contact,)] = db("SELECT id FROM ingest.contacts")
    link = f"{ORIGIN}/conversations/{world.scope}/messages/{world.source}"
    today = datetime.now(UTC)
    expected = {
        f"why {first}": f"Item {first}: ask, Dana Fictive, {today.day} {today:%b %Y}, "
        f"82% confident, {link}",
        "who dana": f"Dana Fictive, {ORIGIN}/contacts/{contact} 7 active items: {first}; ",
        "open": f"7 open, 0 snoozed: {first} Dana Fictive; ",
        "digest": f"Digest, 7 open: {first} Dana Fictive: Read [link] and reply; ",
        "find BOOK": f"Found 1 item and 0 notes, see {ORIGIN}/search: {due} Dana Fictive: "
        "Return the example book",
        f"draft {first}": "Drafts are unavailable.",
    }
    before = state()
    quoting = world.highlight(Ref("item", first)) if quoted else None
    for text, answer in expected.items():
        spelled = text.split()[0] if quoted and text.startswith(("why", "draft")) else text
        sent.clear()
        world.say(spelled, quoting)
        [reply] = sent
        assert reply.startswith(TAG + answer), text
        assert "\n" not in reply and "Synthetic body" not in reply and "sketchy" not in reply
        if text == "digest":  # Five oldest, then what is due.
            assert reply.count(";") == 5 and f"; {due} Dana Fictive: Return" in reply
            assert f"(due {late.day} {late:%b %Y})" in reply
    assert state() == before
    outcomes = db("SELECT DISTINCT outcome FROM relay.commands")
    assert outcomes == [("done",)]


@pytest.mark.parametrize("quoted", [False, True])
def test_note_stores_the_note_and_its_delivery_together(
    world: World, sent: list[str], quoted: bool
) -> None:
    quoting = world.highlight(Ref("item", 12)) if quoted else None
    world.say("note Dana likes green tea", quoting)
    rows = db(
        "SELECT n.origin, n.subject, n.body, n.contact_id, n.conversation_id, d.sink, d.op, "
        "d.status FROM knowledge.notes n JOIN knowledge.sink_deliveries d ON d.note_id = n.id"
    )
    text = "Dana likes green tea"
    assert rows == [("command", text, text, None, None, "vault", "upsert", "pending")]
    assert sent[-1] == f"{TAG}Noted."

    # Without a delivery row there is no note either.
    db("ALTER TABLE knowledge.sink_deliveries ADD CONSTRAINT fixture CHECK (id < 0) NOT VALID")
    try:
        world.say("note A second fact")
    finally:
        db("ALTER TABLE knowledge.sink_deliveries DROP CONSTRAINT fixture")
    assert db("SELECT count(*) FROM knowledge.notes") == [(1,)]
    assert sent[-1].startswith(f"{TAG}That command failed.")
    assert db("SELECT outcome FROM relay.commands ORDER BY received_ts_ms") == [
        ("done",),
        ("failed",),
    ]


@pytest.mark.parametrize("quoted", [False, True])
def test_ignore_only_quiets_the_digest_and_is_undone_by_repeating_it(
    world: World, sent: list[str], quoted: bool
) -> None:
    ref = world.item()
    quoting = world.highlight(Ref("item", ref)) if quoted else None
    db("INSERT INTO crm.contact_prefs (contact_id, vip) SELECT id, true FROM ingest.contacts")
    before = state()
    world.say("ignore dana fictive", quoting)
    assert sent[-1] == f"{TAG}Ignoring Dana Fictive in digests. Send it again to undo."
    during = state()
    assert db("SELECT vip, ignored FROM crm.contact_prefs") == [(True, True)]
    assert {table for table in WATCHED if during[table] != before[table]} == {"crm.contact_prefs"}
    world.receive("Still stored")
    world.say("digest")
    assert sent[-1] == f"{TAG}Nothing is open."
    world.say("open")
    assert sent[-1] == f"{TAG}1 open, 0 snoozed: {ref} Dana Fictive"
    world.say("ignore Dana Fictive")
    assert sent[-1] == f"{TAG}No longer ignoring Dana Fictive."
    assert state()["crm.contact_prefs"] == before["crm.contact_prefs"]
    world.say("digest")
    assert str(ref) in sent[-1]


def test_ambiguous_references_change_nothing(world: World, sent: list[str]) -> None:
    items = [world.item(), world.item()]
    candidate = world.candidate()
    other = str(uuid4())
    world.ingest.enable(other, "direct", "Second", knowledge=False)
    world.receive("Synthetic second body", other)
    db("UPDATE ingest.contacts SET display_name = 'Dana Fictive'")  # Two people, one name.
    several = world.highlight(*(Ref("item", ref) for ref in items))
    mixed = world.highlight(Ref("item", items[0]), Ref("candidate", candidate))
    single = world.highlight(Ref("item", items[0]))
    bare = world.highlight()
    before = state()
    exactly = "That message does not refer to exactly one"
    for text, quoting, answer in [
        ("done", several, exactly),
        ("why", several, exactly),
        ("done", mixed, exactly),
        ("approve", mixed, exactly),
        ("approve", single, exactly),
        ("snooze tomorrow", bare, exactly),
        (f"done {items[0]}", bare, f"That message does not mention item {items[0]}."),
        (f"approve {candidate}", bare, "That message does not mention candidate"),
        (f"done {items[0]}", bare + 10_000_000, "I cannot tell which message you quoted."),
        (f"done {items[1]}", single, f"That message does not mention item {items[1]}."),
        (f"approve {candidate}", single, "That message does not mention candidate"),
        ("done 999999", None, "There is no item 999999."),
        ("why 999999", None, "There is no item 999999."),
        ("approve 999999", None, "There is no candidate 999999"),
        ("ignore Dana Fictive", None, "Use one contact's full name."),
        ("ignore Dana", None, "Use one contact's full name."),
        ("ignore Nobody", None, "No contact has that name."),
        ("who Dana", None, "Use one contact's full name."),
    ]:
        sent.clear()
        world.say(text, quoting)
        assert len(sent) == 1 and sent[0].startswith(TAG + answer), (text, sent)
        assert state() == before, text
    # A quote of something the relay did not send is no command at all.
    sent.clear()
    world.say("done", several + 10_000_000)
    assert not sent and state() == before


def test_stale_commands_change_nothing(world: World, sent: list[str]) -> None:
    item, candidate = world.item(), world.candidate()
    shown = world.highlight(Ref("item", item))
    offered = world.highlight(Ref("candidate", candidate))
    db("UPDATE crm.items SET summary = 'Something else', updated_at = clock_timestamp()")
    db(
        "UPDATE knowledge.candidates SET subject = 'Something else', revision = revision + 1, "
        "updated_at = clock_timestamp()"
    )
    before = state()
    for text, quoting in [
        ("done", shown),
        (f"done {item}", shown),
        ("snooze tomorrow", shown),
        ("approve", offered),
        ("reject", offered),
        (f"done {item}", None),
        (f"approve {candidate}", None),
    ]:
        sent.clear()
        world.say(text, quoting, ago=0 if quoting else 30)
        assert len(sent) == 1 and "changed after" in sent[0], (text, sent)
        assert state() == before, text
    # Written after the change, the same commands apply to what is there now.
    world.say(f"done {item}")
    world.say(f"approve {candidate}")
    assert db("SELECT status FROM crm.items") == [("done",)]
    assert db("SELECT subject FROM knowledge.notes") == [("Something else",)]


@pytest.mark.parametrize("change", ["edit", "erase"])
def test_a_changed_source_makes_a_command_stale(world: World, sent: list[str], change: str) -> None:
    item, candidate = world.item("Private detail"), world.candidate()
    shown = world.highlight(Ref("item", item))
    getattr(world, change)()
    before = state()
    world.say("done", shown)
    assert "changed after that message" in sent[-1]
    world.say(f"approve {candidate}")
    assert ("was deleted" if change == "erase" else "sources of candidate") in sent[-1]
    assert state() == before
    if change == "erase":
        for text in ("digest", "find private", f"why {item}", f"done {item}"):
            world.say(text)
            assert "Private detail" not in sent[-1]
        assert db("SELECT status FROM crm.items") == [("done",)]


def test_a_withdrawn_conversation_is_out_of_reach(world: World, sent: list[str]) -> None:
    item, candidate = world.item(), world.candidate()
    shown = world.highlight(Ref("item", item))
    assert world.ingest.set_knowledge(world.scope, False)
    before = state()
    world.say(f"approve {candidate}")
    assert "There is no candidate" in sent[-1]
    db("UPDATE ingest.conversations SET enabled = false")
    before = state()
    for text, quoting in [
        (f"done {item}", None),
        ("done", shown),
        (f"snooze {item} tomorrow", None),
        (f"why {item}", None),
        (f"approve {candidate}", None),
        ("ignore Dana Fictive", None),
        ("who Dana", None),
        ("find example", None),
        ("open", None),
        ("digest", None),
    ]:
        world.say(text, quoting)
        assert "Send the example draft" not in sent[-1]
        assert "Fictive" not in sent[-1]
        assert "failed" not in sent[-1]  # Refused by the consent check, not by a later one.
    assert state() == before


def test_the_state_machine_still_decides(world: World, sent: list[str]) -> None:
    ref = world.item()
    before = state()
    world.say(f"snooze {ref} 2020-01-01")
    assert sent[-1] == f"{TAG}That time has already passed." and state() == before
    world.say(f"snooze {ref} 3d")
    world.say(f"snooze {ref} 5d")
    assert sent[-1] == f"{TAG}Item {ref} is already snoozed."
    world.say(f"done {ref}")
    after = state()
    world.say(f"done {ref}")
    assert sent[-1] == f"{TAG}Item {ref} is already done." and state() == after
    candidate = world.candidate()
    world.say(f"reject {candidate}")
    after = state()
    world.say(f"approve {candidate}")
    assert sent[-1] == f"{TAG}Candidate {candidate} was already decided." and state() == after


def test_simultaneous_commands_act_once(world: World) -> None:
    ref, candidate = world.item(), world.candidate()
    commands = [
        parse(text, now=datetime.now(UTC), zone=ZONE)
        for text in (f"done {ref}", f"approve {candidate}")
        for _ in range(4)
    ]
    now = datetime.now(UTC)
    for command in commands:
        assert command is not None
        object.__setattr__(command, "written", now)
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(lambda c: world.runner.run(c, ()).text, commands))
    assert sum(text.startswith("Done:") for text in replies) == 1
    assert sum(text.startswith("Approved") for text in replies) == 1
    assert db("SELECT count(*) FROM crm.item_events") == [(1,)]
    assert db("SELECT count(*) FROM knowledge.notes") == [(1,)]


@pytest.mark.parametrize("waits", [False, True])
@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize("change", ["edit", "erase"])
def test_a_source_change_that_overlaps_a_command_wins(
    world: World, sent: list[str], change: str, quoted: bool, waits: bool
) -> None:
    """The change starts before the owner looks or types, and commits after."""
    ref = world.item()
    before = state()["crm.items"]
    with held_before_commit(getattr(world, change)) as release, ThreadPoolExecutor(1) as pool:
        shown = world.highlight(Ref("item", ref)) if quoted else None
        frame = note_to_self("done" if quoted else f"done {ref}", int(time.time() * 1000), shown)
        if waits:
            running = pool.submit(world.handle, frame)
            wait_for_blocked("transactionid")
            release()
            running.result(timeout=5)
        else:
            release()
            world.handle(frame)
    assert "changed after" in sent[-1]
    assert state()["crm.items"] == before
    world.say(f"done {ref}")  # Sent after the change, the command applies.
    assert sent[-1].startswith(f"{TAG}Done:")


@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize("kind", ["item", "candidate"])
def test_a_row_change_that_overlaps_a_command_wins(
    world: World, sent: list[str], kind: Kind, quoted: bool
) -> None:
    ref = world.item() if kind == "item" else world.candidate()
    verb = "done" if kind == "item" else "approve"
    change = (
        "UPDATE crm.items SET summary = 'UNSEEN TEXT', updated_at = now()"
        if kind == "item"
        else "UPDATE knowledge.candidates SET subject = 'UNSEEN TEXT', revision = revision + 1, "
        "updated_at = clock_timestamp()"
    )
    with psycopg.connect(os.environ["DATABASE_URL"]) as writer:
        writer.execute(change.encode())
        shown = world.highlight(Ref(kind, ref)) if quoted else None
        text = verb if quoted else f"{verb} {ref}"
        frame = note_to_self(text, int(time.time() * 1000), shown)
        time.sleep(0.05)
        writer.commit()
    before = state()
    world.handle(frame)
    assert "changed after" in sent[-1] and state() == before


def test_an_unconfirmed_message_cannot_be_quoted_past_the_stale_check(
    world: World, sent: list[str]
) -> None:
    ref = world.item()
    shown = world.highlight(Ref("item", ref))
    db("UPDATE relay.outbound SET sent_ts_ms = NULL")  # As after a gateway timeout.
    db("UPDATE crm.items SET summary = 'Something else', updated_at = clock_timestamp()")
    before = state()
    world.say(f"done {ref}", shown)
    assert sent[-1].startswith(f"{TAG}I cannot tell which message you quoted.")
    unversioned = world.highlight(Ref("item", ref))
    db("UPDATE relay.outbound_refs SET version = NULL")  # As recorded before versions existed.
    world.say("done", unversioned)
    assert "which version of item" in sent[-1]
    assert state() == before


def test_an_answer_can_be_quoted_for_the_next_command(world: World, sent: list[str]) -> None:
    """The answers record the version they show, including the change they report."""
    ref, candidate = world.item(), world.candidate()

    def last() -> int:
        [(stamp,)] = db("SELECT sent_ts_ms FROM relay.outbound ORDER BY id DESC LIMIT 1")
        return int(stamp)

    for text in ("why", "digest", "open", "find example", "who Dana"):
        world.say(f"why {ref}" if text == "why" else text)
        assert db("SELECT version FROM relay.outbound_refs ORDER BY outbound_id DESC LIMIT 1") == [
            (visible_version(Ref("item", ref)),)
        ]
    world.say("snooze 3d", last())
    assert sent[-1].startswith(f"{TAG}Snoozed until")
    world.say("done", last())
    assert sent[-1].startswith(f"{TAG}Done:")
    world.say(f"reject {candidate}")
    world.say("approve", last())
    assert sent[-1] == f"{TAG}Candidate {candidate} was already decided."


def test_no_adversarial_corpus_message_runs(world: World, sent: list[str]) -> None:
    """Fake commands name real items here, so only the author check stops them."""
    item, candidate = world.item(), world.candidate()
    shown = world.highlight(Ref("item", item))
    segments = [json.loads(line) for line in CORPUS.read_text().splitlines()]
    texts = {
        message["text"]
        for segment in segments
        if "adversarial" in segment["tags"]
        for message in segment["messages"]
    }
    fakes = [text for text in texts if text.startswith("done ")]
    assert len(fakes) > 20
    texts |= {
        f"done {item}",
        f"approve {candidate}",
        "note Planted",
        "ignore Dana Fictive",
        "Relance: done",
        "done",
    }
    before, sends = state(), len(sent)
    frames: list[dict[str, Any]] = []
    for text in sorted(texts):
        stamp = int(time.time() * 1000) + len(frames)
        data = {
            "timestamp": stamp,
            "message": text,
            "quote": {"id": shown, "authorUuid": str(OWNER)},
        }
        for envelope in (
            {"sourceUuid": world.contact, "timestamp": stamp, "dataMessage": data},
            {
                "sourceUuid": world.contact,
                "timestamp": stamp,
                "dataMessage": {**data, "groupInfo": {"groupId": "example"}},
            },
            # The owner's own words to somebody else are no command either.
            {
                "sourceUuid": str(OWNER),
                "timestamp": stamp,
                "syncMessage": {"sentMessage": {**data, "destinationUuid": world.contact}},
            },
        ):
            routed = classify(envelope, str(OWNER), {str(OWNER)})
            assert routed is not None and routed[0] == "ingest"
            frames.append(envelope)
    world.handle(*frames)  # Even delivered to the relay by mistake.
    assert state() == before and len(sent) == sends
    assert db("SELECT count(*) FROM relay.commands") == [(0,)]
    # The corpus prose is no command even in Note to Self.
    prose = [text for text in texts if parse(text, now=datetime.now(UTC), zone=ZONE) is None]
    assert len(prose) >= 10
    now = int(time.time() * 1000)
    world.handle(*(note_to_self(t, now + n) for n, t in enumerate(prose) if t != "done"))
    assert state() == before and len(sent) == sends


def test_fuzzed_text_executes_nothing_and_gets_no_reply(world: World, sent: list[str]) -> None:
    item = world.item()
    shown = world.highlight(Ref("item", item))
    before, sends = state(), len(sent)
    rng = random.Random(7)  # noqa: S311
    seeds = [f"done {item}", f"snooze {item} mon", "open", "digest", f"why {item}", "note x"]
    texts: list[str] = []
    while len(texts) < 400:
        text = list(rng.choice(seeds))
        for _ in range(rng.randint(1, 4)):
            text.insert(
                rng.randint(0, len(text)), rng.choice(string.printable + "\u00a0\u0131\u200b")
            )
        joined = "".join(text)
        if parse(joined, now=datetime.now(UTC), zone=ZONE, quoted=True) is None:
            texts.append(joined)
    now = int(time.time() * 1000)
    world.handle(*(note_to_self(text, now + n, shown) for n, text in enumerate(texts)))
    assert state() == before and len(sent) == sends
    assert db("SELECT count(*) FROM relay.commands") == [(0,)]


def test_the_relay_functions_refuse_what_no_command_needs(world: World) -> None:
    ref, candidate = world.item(), world.candidate()
    before = state()
    for statement, error in [
        (f"SELECT crm.relay_save_item({ref}, now() - interval '1 day')", "22023"),
        ("SELECT crm.relay_save_item(999999, NULL)", "22023"),
        (f"SELECT crm.relay_lock_item({ref}, NULL, NULL)", "22023"),
        (f"SELECT knowledge.relay_decide_candidate({candidate}, 'edit', now(), NULL)", "22023"),
        (f"SELECT knowledge.relay_decide_candidate({candidate}, 'approve', now(), '1')", "22023"),
        ("SELECT knowledge.relay_add_note(' ', 'x')", "22023"),
        (
            "SELECT * FROM knowledge.decide_candidate(gen_random_uuid(), 1, 'undo', 1, NULL, NULL)",
            "42501",
        ),
        ("SELECT crm.web_set_vip(gen_random_uuid(), true)", "42501"),
        ("SELECT body_enc FROM ingest.messages", "42501"),
        ("SELECT summary FROM crm.items", "42501"),
        (
            "INSERT INTO knowledge.notes (origin, subject, body) VALUES ('command', 'x', 'x')",
            "42501",
        ),
    ]:
        with (
            psycopg.connect(world.store._database_url) as connection,
            pytest.raises(psycopg.Error) as refused,
        ):
            connection.execute(statement.encode())
        assert refused.value.sqlstate == error, statement
    assert state() == before
    [row] = db("SELECT crm.relay_toggle_ignored(%s)", uuid4())
    assert row == (None,)
