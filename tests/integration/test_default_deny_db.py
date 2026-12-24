"""Replay the corpus with a few conversations enabled, then look for the others everywhere.

The sweep covers every table, all text handed to encryption, the logs and every file. Text from
the enabled conversations must turn up in the same places, or the sweep would prove nothing.
"""

import asyncio
import io
import json
import os
import secrets
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.rows import DictRow
from test_observability_db import (
    BODY,
    NAME,
    OWNER,
    TOKEN,
    Stack,
    corpus_frames,
    output,
    pull,
    raising,
    stack,
)

from relance.db.fields import Field, FieldProtector, InvalidProtectedField
from relance.extraction.dispatch import simulated
from relance.extraction.queue import ExtractionQueue, collect_events
from relance.extraction.reader import IngestReader
from relance.ingest.app import create_app as ingest_app
from relance.ingest.pull import IngestUnavailable
from relance.ingest.store import IngestStore
from relance.knowledge.candidates import Action, CandidateStore
from relance.knowledge.vault import VaultSink
from relance.web.auth import Sessions
from relance.web.browser import SESSION
from relance.web.browser import create_app as web_app

__all__ = ["output", "stack"]
# Two people, and a group the first of them shares with someone else.
ALLOWED = {"p3", "p4", "g1"}
DENIED = "Vexillary"  # In every body, name, title, file name and quote that must not be kept.
NOW = datetime(2026, 2, 3, tzinfo=UTC)
EFFECTS = ("created", "edited", "reacted", "erased")  # What the frames from mark() do, in order.
WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND
Json = dict[str, Any]


class Recorder(FieldProtector):
    """Encrypts as usual and keeps the plain text, which no search of the database could see."""

    def __init__(self) -> None:
        super().__init__(secrets.token_bytes(32))
        self.seen: list[str] = []

    def protect(self, field: Field, row_id: UUID, value: str) -> bytes:
        self.seen.append(value)
        return super().protect(field, row_id, value)


class Opened:
    """Every path that Python opens for writing while `on` is set, wherever it is."""

    def __init__(self) -> None:
        self.on = False
        self.paths: list[str] = []
        sys.addaudithook(self)

    def __call__(self, event: str, arguments: tuple[Any, ...]) -> None:
        if self.on and event == "open":
            path, mode, flags = arguments
            writes = isinstance(flags, int) and flags & WRITES
            if (writes or set(str(mode or "")) & set("wax+")) and "__pycache__" not in str(path):
                self.paths.append(str(path))


@pytest.fixture
def recorder(stack: Stack) -> Recorder:
    stack.protector = Recorder()
    stack.store = IngestStore(stack.admin, stack.protector, OWNER)
    return stack.protector


@pytest.fixture
def opened() -> Iterator[Opened]:
    # An audit hook cannot be removed, so it is switched off instead.
    hook = Opened()
    yield hook
    hook.on = False


@contextmanager
def one_connection(store: IngestStore) -> Iterator[None]:
    """Let the store write many messages, each in its own transaction, without reconnecting."""
    with store._connect() as connection, pytest.MonkeyPatch.context() as patch:

        @contextmanager
        def connect() -> Iterator[psycopg.Connection[DictRow]]:
            with connection.transaction():
                yield connection

        connection.commit()
        patch.setattr(store, "_connect", connect)
        yield


def dump(stack: Stack) -> str:
    """Every row of every table the migrations made, as text."""
    rows = bytearray()
    with psycopg.connect(stack.admin) as connection:
        tables = connection.execute(
            "SELECT schema.nspname, class.relname FROM pg_class class "
            "JOIN pg_namespace schema ON schema.oid = class.relnamespace "
            "WHERE class.relkind IN ('r', 'm') AND schema.nspname !~ '^(pg_|information_schema)'"
        ).fetchall()
        assert {("ingest", "messages"), ("crm", "items"), ("knowledge", "notes")} <= set(tables)
        for table in tables:
            with connection.cursor().copy(
                sql.SQL("COPY (SELECT * FROM {}) TO STDOUT").format(sql.Identifier(*table))
            ) as copied:
                for chunk in copied:
                    rows += chunk
    return rows.decode()


def conversation_of(frame: Json) -> str:
    data = frame.get("dataMessage") or frame["syncMessage"]["sentMessage"]
    group = data.get("groupInfo")
    return str(group["groupId"] if group else data.get("destinationUuid", frame["sourceUuid"]))


def mark(frame: Json, sent: int) -> list[Json]:
    """Put the canary in everything a conversation that is not enabled could leave behind."""
    data = frame.get("dataMessage") or frame["syncMessage"]["sentMessage"]
    data["message"] += f" {DENIED}"
    data["attachments"] = [
        {"contentType": "application/pdf", "filename": f"{DENIED}.pdf", "caption": DENIED}
    ]
    if "groupInfo" in data:
        data["groupInfo"]["groupName"] = DENIED
    if "dataMessage" not in frame:
        return [frame]
    frame["sourceName"] = DENIED
    place = {key: data[key] for key in ("groupInfo",) if key in data}
    target = {"targetSentTimestamp": data["timestamp"], "targetAuthorUuid": frame["sourceUuid"]}
    author = {key: frame[key] for key in ("sourceUuid", "sourceName", "sourceNumber")}
    if sent % 20:
        return [frame]
    # Now and then an edit, a reaction and a deletion follow.
    later = {"timestamp": data["timestamp"] + 1, **place}
    edit = {"targetSentTimestamp": data["timestamp"], "dataMessage": {**later, "message": DENIED}}
    reaction = {**target, "emoji": "✅", "isRemove": False}
    removal = {"targetTimestamp": data["timestamp"], "timestamp": later["timestamp"]}
    return [
        frame,
        {**author, "editMessage": edit},
        {**author, "dataMessage": {**later, "reaction": reaction}},
        {**author, "dataMessage": {**later, "remoteDelete": removal}},
    ]


async def extract(stack: Stack) -> None:
    """Collect every event and let the simulated model read every waiting message."""
    transport = httpx2.ASGITransport(app=ingest_app(stack.store, TOKEN))
    reader = IngestReader("http://ingest", TOKEN, transport=transport)
    queue = ExtractionQueue(stack.admin)
    extractor = simulated(stack.admin, reader, stack.protector, crm=True, knowledge=True)
    try:
        while await collect_events(queue, reader):
            pass
        with psycopg.connect(stack.admin) as connection:
            connection.execute(
                "UPDATE core.extraction_pending SET last_activity_at = now() - interval '1 hour'"
            )
        while await extractor.run(NOW):
            pass
        assert queue.pending() == 0
    finally:
        await reader.aclose()


def open_settings(stack: Stack, available: list[Json]) -> str:
    """Load Settings, which lists what the owner could enable, straight from the gateway."""
    sessions = Sessions.__new__(Sessions)
    sessions.active = lambda token: True  # type: ignore[method-assign]
    sessions.csrf = lambda token: "fixture-csrf"  # type: ignore[method-assign]
    discovery = AsyncMock()
    discovery.list_conversations.return_value = available
    app = web_app(stack.store, sessions, discovery, ["relance.example.test"])
    with TestClient(app, base_url="https://relance.example.test") as client:
        client.cookies.set(SESSION, "fixture")
        response = client.get("/settings")
    assert response.status_code == 200
    return response.text


def write_vault(stack: Stack, root: Path) -> str:
    """Approve every candidate, write the notes and return the text of all the files."""
    store = CandidateStore(stack.admin)
    with psycopg.connect(stack.admin) as connection:
        candidates = connection.execute(
            "SELECT conversation_id, ref, revision FROM knowledge.candidates"
        ).fetchall()
    for conversation, ref, revision in candidates:
        store.decide(conversation, ref, Action.APPROVE, expected_revision=revision)
    root.mkdir()
    assert VaultSink(stack.urls["vault"], root).deliver(now=datetime.now(UTC)) > 0
    return "".join(
        f"{path.relative_to(root)}\n{path.read_text()}"
        for path in root.rglob("*")
        if path.is_file()
    )


def test_a_partial_allowlist_leaves_no_trace_of_the_other_conversations(
    stack: Stack,
    recorder: Recorder,
    output: io.StringIO,
    opened: Opened,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    frames, _ = corpus_frames(stack, ALLOWED)
    with psycopg.connect(stack.admin) as connection:
        enabled = {
            row[0] for row in connection.execute("SELECT external_id FROM ingest.conversations")
        }
    assert len(enabled) == len(ALLOWED)
    kept = [frame for frame in frames if conversation_of(frame) in enabled]
    known = {frame["sourceUuid"] for frame in kept}
    others = [frame for frame in frames if conversation_of(frame) not in enabled]
    assert len(kept) > 50 and len(others) > 1000
    # Someone in an enabled group also writes in chats that are not enabled.
    assert known & {frame["sourceUuid"] for frame in others}
    addresses = {conversation_of(frame) for frame in others} - known
    addresses |= {
        frame[key]
        for frame in others
        if frame["sourceUuid"] not in known
        for key in ("sourceUuid", "sourceNumber")
        if key in frame
    }
    assert len(addresses) > 60
    # One enabled message quotes a private one.
    foreign = next(frame for frame in others if frame["sourceUuid"] in addresses)
    quoting = next(frame for frame in kept if "dataMessage" in frame)
    quoting["dataMessage"]["quote"] = {
        "id": foreign["dataMessage"]["timestamp"],
        "authorUuid": foreign["sourceUuid"],
        "authorNumber": foreign["sourceNumber"],
        "text": DENIED,
    }
    replayed = [
        later
        for index, frame in enumerate(frames)
        for later in (mark(frame, index) if conversation_of(frame) not in enabled else [frame])
    ]
    canaries = {DENIED, *addresses}

    def feed(*records: Json) -> bytes:
        return b"".join(json.dumps(record).encode() + b"\n" for record in records)

    opened.on = True
    with one_connection(stack.store):
        asyncio.run(pull(stack, feed(*replayed)))
    # A record that fails, and a stream that breaks in the middle of one.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(stack.store, "ingest", raising(InvalidProtectedField(DENIED)))
        asyncio.run(pull(stack, feed(foreign)))
    with suppress(IngestUnavailable):
        asyncio.run(pull(stack, feed(foreign)[:-20]))
    asyncio.run(extract(stack))

    before = dump(stack)
    listed = [
        {"id": address, "type": "group", "name": f"{DENIED} {number}"}
        for number, address in enumerate(sorted(addresses))
    ]
    page = open_settings(stack, listed)
    assert all(row["name"] in page for row in listed)
    # Showing the names of conversations that are not enabled stores nothing at all.
    assert dump(stack) == before
    assert opened.paths == []
    opened.on = False  # The vault writes files on purpose, and they are read below.
    written = write_vault(stack, tmp_path / "vault")

    stored, protected = dump(stack), "\n".join(recorder.seen)
    logged = "".join((output.getvalue(), caplog.text, *capfd.readouterr()))
    # The same places do hold what was enabled.
    assert stack.value("SELECT count(*) FROM ingest.messages") == len(kept)
    assert stack.value("SELECT count(*) FROM crm.items") > 2
    assert BODY in stored and NAME in stored and BODY in written and BODY in protected
    assert "ingest_record_rejected" in logged
    for canary in canaries:
        for place in (stored, protected, logged, written):
            assert canary not in place
        # A binary column is dumped as hexadecimal digits.
        assert canary.encode().hex() not in stored


@pytest.mark.parametrize("kind", ["direct", "group"])
def test_the_private_frames_would_all_be_stored_in_an_enabled_chat(
    kind: Literal["direct", "group"], stack: Stack, recorder: Recorder
) -> None:
    """A frame that is malformed would be dropped anyway and prove nothing in the replay."""
    sender = str(uuid4())
    external = sender if kind == "direct" else "synthetic-group"
    stack.store.enable(external, kind, NAME)
    data: Json = {"timestamp": 1_760_000_000_000, "message": BODY}
    if kind == "group":
        data["groupInfo"] = {"groupId": external, "type": "DELIVER"}
    frame = {"sourceUuid": sender, "sourceName": NAME, "sourceNumber": None, "dataMessage": data}
    for expected, later in zip(EFFECTS, mark(frame, 0), strict=True):
        assert stack.store.ingest(later) is not None, expected
        event = "SELECT type FROM ingest.events ORDER BY seq DESC LIMIT 1"
        assert stack.value(event) == f"message.{expected}"
    assert f"{BODY} {DENIED}" in recorder.seen and DENIED in recorder.seen


def ignored() -> Iterator[tuple[str, Callable[[Json, str], Json]]]:
    """Each kind in DESIGN Q2 that Relance drops, as an envelope from an enabled conversation."""

    def data(**fields: object) -> Callable[[Json, str], Json]:
        return lambda base, sender: {"sourceUuid": sender, "dataMessage": {**base, **fields}}

    def outside(key: str, **fields: object) -> Callable[[Json, str], Json]:
        return lambda base, sender: {
            "sourceUuid": sender,
            "timestamp": base["timestamp"],
            key: {**fields, "timestamp": base["timestamp"]},
        }

    def to_self(base: Json, _sender: str) -> Json:
        sent = {**base, "message": DENIED, "destinationUuid": str(OWNER)}
        return {"sourceUuid": str(OWNER), "syncMessage": {"sentMessage": sent}}

    yield "note to self", to_self
    yield "view-once", data(message=DENIED, viewOnce=True)
    yield "story", outside("storyMessage", textAttachment={"text": DENIED})
    yield "call", outside("callMessage", offerMessage={"opaque": DENIED})
    yield "typing", outside("typingMessage", action="STARTED")
    yield "receipt", outside("receiptMessage", isRead=True, timestamps=[1])
    yield "payment", data(payment={"note": DENIED})
    yield "timer change", data(isExpirationUpdate=True, expiresInSeconds=60)


def test_an_enabled_chat_stores_nothing_of_the_kinds_that_are_dropped(
    stack: Stack, recorder: Recorder
) -> None:
    sender, group = str(uuid4()), "synthetic-group"
    direct = stack.store.enable(sender, "direct", NAME)
    members = stack.store.enable(group, "group", NAME)
    before = dump(stack)
    for number, (name, build) in enumerate(ignored()):
        frame = build({"timestamp": 1_760_000_000_000 + number}, sender)
        assert stack.store.ingest(frame) is None, name
    membership = {"groupId": group, "type": "UPDATE"}
    changed = {"timestamp": 1_760_000_000_100, "message": DENIED, "groupInfo": membership}
    assert stack.store.ingest({"sourceUuid": sender, "dataMessage": changed}) is None
    assert dump(stack) == before and recorder.seen == []

    # These are stored, without the part that is not wanted.
    base = {"timestamp": 1_760_000_000_200}
    link = {"message": BODY, "previews": [{"title": DENIED, "url": f"https://{DENIED}.test"}]}
    card = {"timestamp": 1_760_000_000_201, "contacts": [{"name": {"givenName": DENIED}}]}
    for body in ({**base, **link}, card):
        assert stack.store.ingest({"sourceUuid": sender, "dataMessage": body}) is not None
    rows = stack.store.messages(direct, 10)
    assert rows is not None and [row["text"] for row in rows] == [BODY, "[contact card]"]
    assert stack.store.messages(members, 10) == []
    assert DENIED not in dump(stack) and DENIED not in "".join(recorder.seen)
