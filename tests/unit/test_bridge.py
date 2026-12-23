import asyncio
import hashlib
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from fastapi.testclient import TestClient

from relance.db.fields import FieldProtector
from relance.ingest import app as ingest_app
from relance.ingest import matrix, matrix_store
from relance.ingest.matrix_events import Edit, Message, Redaction, parse
from relance.ingest.matrix_store import MatrixStore, Room, author_value
from relance.ingest.store import IngestStore
from relance.web import browser
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from scripts.matrix_simulator import BOT, DANA, ORIGIN, OWNER_USER, Homeserver

OWN = {OWNER_USER}
BOTS = {BOT}
ROOM = "!enabled:example.test"


def event(content: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {
        "type": "m.room.message",
        "event_id": "$one",
        "sender": DANA,
        "origin_server_ts": 1000,
        "content": content,
        **fields,
    }


@pytest.mark.parametrize(
    "content,kind,body",
    [
        ({"msgtype": "m.text", "body": "hello"}, "text", "hello"),
        ({"msgtype": "m.emote", "body": "waves"}, "text", "waves"),
        ({"msgtype": "m.text", "body": "a\ud800"}, "text", "a?"),
        ({"msgtype": "m.text", "body": "> * <@a:b> gone\n> more\n\nanswer"}, "text", "answer"),
        ({"msgtype": "m.text", "body": "> my own quote"}, "text", "> my own quote"),
        ({"msgtype": "m.location", "body": "x", "geo_uri": "geo:0,0"}, "text", "[location]"),
        ({"msgtype": "m.image", "body": "secret-name.jpg"}, "attachment", "[attachment]"),
        ({"msgtype": "m.file", "body": "a.pdf", "filename": "a.pdf"}, "attachment", "[attachment]"),
        ({"msgtype": "m.image", "body": "look", "filename": "a.jpg"}, "attachment", "look"),
        ({"msgtype": "m.audio", "body": "a.ogg"}, "attachment", "[attachment]"),
        (
            {"msgtype": "m.audio", "body": "a.ogg", "org.matrix.msc3245.voice": {}},
            "voice_note",
            "[voice note]",
        ),
    ],
)
def test_message_content(content: dict[str, Any], kind: str, body: str) -> None:
    found = parse(event(content), OWN, BOTS)
    assert isinstance(found, Message) and (found.kind, found.body) == (kind, body)


def test_other_event_shapes() -> None:
    text = {"msgtype": "m.text", "body": "hello", "m.mentions": {"user_ids": [OWNER_USER]}}
    assert parse(event(text), OWN, BOTS) == Message(
        "$one", DANA, 1000, "text", "hello", mentions_me=True
    )
    assert parse(event({}, type="m.sticker"), OWN, BOTS) == Message(
        "$one", DANA, 1000, "sticker", "[sticker]"
    )
    edit = {
        "msgtype": "m.text",
        "body": "* new",
        "m.new_content": {"msgtype": "m.text", "body": "new"},
        "m.relates_to": {"rel_type": "m.replace", "event_id": "$zero"},
    }
    assert parse(event(edit), OWN, BOTS) == Edit("$one", DANA, 1000, "$zero", "text", "new")
    assert parse(event({"redacts": "$zero"}, type="m.room.redaction"), OWN, BOTS) == Redaction(
        "$zero"
    )
    assert parse({"type": "m.room.redaction", "redacts": "$zero"}, OWN, BOTS) == Redaction("$zero")
    emptied = event({}, unsigned={"redacted_because": {}})
    assert parse(emptied, OWN, BOTS) == Redaction("$one")


@pytest.mark.parametrize(
    "value",
    [
        None,
        "text",
        event({"msgtype": "m.text", "body": ""}),
        event({"msgtype": "m.notice", "body": "bridge notice"}),
        event({"msgtype": "m.text", "body": "x"}, sender="not a user"),
        event({"msgtype": "m.text", "body": "x"}, event_id="$" + "a" * 300),
        event({"msgtype": "m.text", "body": "x"}, event_id="$nul\x00"),
        event({"msgtype": "m.text", "body": "x"}, origin_server_ts=True),
        event({"msgtype": "m.text", "body": "x"}, state_key=""),
        event({"msgtype": "m.text", "body": "x"}, type="m.room.encrypted"),
        event({"m.relates_to": {"rel_type": "m.replace", "event_id": "$zero"}}),
        event({"redacts": 5}, type="m.room.redaction"),
        {"unsigned": {"redacted_because": {}}},
    ],
)
def test_ignored_events(value: object) -> None:
    assert parse(value, OWN, BOTS) is None


def test_origin_and_own_user_settings() -> None:
    assert matrix.checked_origin("https://matrix.example.test/") == "https://matrix.example.test"
    assert matrix.checked_origin("http://synapse:8008") == "http://synapse:8008"
    assert matrix.checked_origin("http://[::1]:8008") == "http://[::1]:8008"
    for origin in (
        "http://matrix.example.test",
        "https://user@matrix.example.test",
        "https://matrix.example.test/prefix",
        "https://matrix.example.test?x=1",
        "ftp://matrix",
        "matrix.example.test",
    ):
        with pytest.raises(ValueError):
            matrix.checked_origin(origin)
    with pytest.raises(ValueError):
        matrix.MatrixReader(ORIGIN, "")
    assert matrix.user_ids(f" {OWNER_USER}, {DANA} ,") == {OWNER_USER, DANA}
    for value in ("", "owner", f"{OWNER_USER},nobody"):
        with pytest.raises(ValueError):
            matrix.user_ids(value)


def answering(response: httpx2.Response) -> matrix.MatrixReader:
    return matrix.MatrixReader(
        ORIGIN, "fixture-token", transport=httpx2.MockTransport(lambda _: response)
    )


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(500),
        httpx2.Response(200, content=b"not json"),
        httpx2.Response(200, content=b"{}"),
    ],
)
def test_unusable_answers(response: httpx2.Response) -> None:
    with pytest.raises(matrix.BridgeUnavailable):
        asyncio.run(answering(response).sync(None))
    with pytest.raises(matrix.BridgeUnavailable):
        asyncio.run(answering(response).history(ROOM, "t1", None))


def test_large_answers_and_names(monkeypatch: pytest.MonkeyPatch) -> None:
    assert asyncio.run(answering(httpx2.Response(404)).display_name(ROOM, DANA)) == ""
    assert asyncio.run(answering(httpx2.Response(404)).display_name(ROOM, "bad")) == ""
    nameless = httpx2.Response(200, content=b'{"displayname": 4}')
    assert asyncio.run(answering(nameless).display_name(ROOM, DANA)) == ""
    monkeypatch.setattr(matrix, "MAX_RESPONSE", 3)
    with pytest.raises(matrix.BridgeUnavailable):
        asyncio.run(answering(nameless).display_name(ROOM, DANA))


class FakeStore(MatrixStore):
    def __init__(self, enabled: bool, since: str | None, since_ms: int = 0) -> None:
        self.own = frozenset(OWN)
        self.bots = frozenset(BOTS)
        self.since = since
        self.room = Room(uuid4(), enabled, since_ms)
        self.applied: list[Any] = []

    def cursor(self) -> str | None:
        return self.since

    def save_cursor(self, since: str) -> None:
        self.since = since

    def rooms(self) -> dict[str, Room]:
        return {ROOM: self.room}

    def new_senders(self, room_id: str, events: Any) -> list[str]:
        return []

    def apply(self, room_id: str, events: Any, names: Any) -> None:
        self.applied.extend(events)


def read(server: Homeserver, store: FakeStore) -> None:
    async def run() -> None:
        reader = matrix.MatrixReader(ORIGIN, "fixture-token", transport=server.transport)
        await matrix.sync_once(reader, store)
        await reader.close()

    asyncio.run(run())


def filled(count: int) -> Homeserver:
    server = Homeserver()
    server.timeline_limit = server.page_size = 2
    for index in range(count):
        server.message(ROOM, DANA, f"line {index}", 1000 + index)
    return server


def test_gaps_are_read_as_far_as_is_useful(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A first read stops once it is older than the moment the room was enabled.
    first = FakeStore(True, None, since_ms=1005)
    read(filled(10), first)
    assert [message.body for message in first.applied] == [f"line {n}" for n in range(4, 10)]
    # A disabled room with no earlier position has nothing to delete.
    server = filled(10)
    idle = FakeStore(False, None)
    read(server, idle)
    assert len(server.requests) == 1
    # With one, its gap is read too, for the deletions. Storage drops the rest.
    server.redact(ROOM, "$event1", 2000)
    disabled = FakeStore(False, "s5")
    read(server, disabled)
    assert disabled.applied[-1] == Redaction("$event1") and len(disabled.applied) == 6
    assert disabled.since == "s11"

    monkeypatch.setattr(matrix, "MAX_PAGES", 2)
    cut = FakeStore(True, "s1")
    read(filled(12), cut)
    assert len(cut.applied) == 6 and "bridge_history_cut_short" in caplog.text


def test_an_unusable_history_token_ends_the_gap() -> None:
    reader = MagicMock()
    joined = {"timeline": {"limited": True, "events": []}}
    room = Room(uuid4(), True, 0)
    store = FakeStore(True, "s1")

    def timeline() -> list[Any]:
        return asyncio.run(matrix._timeline(reader, store, ROOM, room, joined, "s1"))

    assert timeline() == []
    reader.history = AsyncMock(return_value=([], "t1"))
    joined["timeline"]["prev_batch"] = "t2"
    assert timeline() == []
    assert reader.history.await_count == 2  # the second answer repeats its token
    # An empty page with a new token is not the end.
    older = event({"msgtype": "m.text", "body": "older"})
    reader.history = AsyncMock(side_effect=[([], "t1"), ([older], "")])
    assert timeline() == [Message("$one", DANA, 1000, "text", "older")]


@pytest.mark.parametrize(
    "error", [psycopg.OperationalError("canary detail"), KeyError("canary detail")]
)
def test_the_loop_survives_errors_and_logs_only_their_class(
    error: Exception, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = AsyncMock(side_effect=[error, None, asyncio.CancelledError()])
    monkeypatch.setattr(matrix, "sync_once", calls)
    monkeypatch.setattr(matrix, "RETRY_SECONDS", 0)
    monkeypatch.setattr(matrix, "PAUSE_SECONDS", 0)
    reader = MagicMock(close=AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(matrix.follow_rooms(reader, MagicMock()))
    assert calls.await_count == 3 and reader.close.await_count == 1
    assert type(error).__name__ in caplog.text and "canary" not in caplog.text


def test_the_flag_starts_the_adapter_with_ingest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = MagicMock()
    stopped = MagicMock()

    async def follow(reader: matrix.MatrixReader, store: MatrixStore) -> None:
        started(store.own)
        try:
            await asyncio.sleep(60)
        finally:
            stopped()

    token = tmp_path / "token"
    token.write_text("fixture-token\n")
    monkeypatch.setattr(ingest_app, "follow_rooms", follow)
    monkeypatch.setenv("RELANCE_MATRIX_BRIDGE", "true")
    monkeypatch.setenv("RELANCE_MATRIX_ORIGIN", ORIGIN)
    monkeypatch.setenv("RELANCE_MATRIX_TOKEN_FILE", str(token))
    monkeypatch.setenv("RELANCE_MATRIX_SELF", OWNER_USER)
    monkeypatch.setenv("RELANCE_MATRIX_BOTS", BOT)
    bridge = ingest_app.bridge_from_env("unused", FieldProtector(bytes(32)), uuid4())
    assert bridge is not None
    with TestClient(ingest_app.create_app(MagicMock(spec=IngestStore), "read", bridge=bridge)):
        pass
    started.assert_called_once_with(frozenset(OWN))
    stopped.assert_called_once_with()
    monkeypatch.setenv("RELANCE_MATRIX_BRIDGE", "yes")
    with pytest.raises(ValueError):
        ingest_app.bridge_from_env("unused", FieldProtector(bytes(32)), uuid4())


class Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def fetchone(self) -> dict[str, Any] | None:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return self.rows


class Database:
    """Answers by statement. The SQL itself is checked on PostgreSQL in the integration tests."""

    def __init__(self, **answers: list[dict[str, Any]]) -> None:
        self.answers = answers
        self.statements: list[str] = []

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def execute(self, query: str, values: object = None) -> Result:
        self.statements.append(query)
        for name, start in (
            ("room", "SELECT id, enabled, enabled_at"),
            ("rooms", "SELECT id, external_id"),
            ("cursor", "SELECT since"),
            ("linked", "SELECT message_id"),
            ("message", "SELECT m.id"),
            ("identity", "SELECT 1 FROM ingest.identities"),
            ("known", "UPDATE ingest.identities"),
            ("changed", "UPDATE ingest.messages SET body_enc = %s"),
        ):
            if query.startswith(start):
                return Result(self.answers.get(name, []))
        return Result([])

    def wrote(self, start: str) -> int:
        return sum(statement.startswith(start) for statement in self.statements)


def store_on(database: Database, monkeypatch: pytest.MonkeyPatch) -> MatrixStore:
    store = MatrixStore("unused", FieldProtector(bytes(32)), uuid4(), OWN, BOTS)
    monkeypatch.setattr(store, "_connect", lambda: database)
    monkeypatch.setattr(matrix_store, "append_event", MagicMock())
    return store


def configured(enabled: bool = True) -> list[dict[str, Any]]:
    return [{"id": uuid4(), "enabled": enabled, "enabled_at": datetime(1970, 1, 1, tzinfo=UTC)}]


MESSAGE = Message("$one", DANA, 1000, "text", "hello", reply_to="$zero")


@pytest.mark.parametrize("room_id,rows", [(ROOM, []), ("plain-export-id", configured())])
def test_an_unconfigured_room_writes_nothing(
    room_id: str, rows: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    database = Database(room=rows)
    store = store_on(database, monkeypatch)
    assert rows or store.new_senders(room_id, [MESSAGE]) == []
    store.apply(room_id, [MESSAGE, Redaction("$zero")], {})
    assert len(database.statements) == 1 if rows else 2


def test_cursor_rooms_and_new_senders(monkeypatch: pytest.MonkeyPatch) -> None:
    conversation = uuid4()
    database = Database(
        cursor=[{"since": "s1"}],
        rooms=[{"id": conversation, "external_id": ROOM, "enabled": True, "enabled_at": None}],
        room=configured(),
    )
    store = store_on(database, monkeypatch)
    assert store.cursor() == "s1"
    store.save_cursor("s2")
    assert store.rooms() == {ROOM: Room(conversation, True, 0)}
    own = Message("$two", OWNER_USER, 1000, "text", "mine")
    assert store.new_senders(ROOM, [MESSAGE, own]) == [DANA]
    database.answers["identity"] = [{"?column?": 1}]
    assert store.new_senders(ROOM, [MESSAGE]) == []


def test_writes_follow_consent_and_authorship(monkeypatch: pytest.MonkeyPatch) -> None:
    database = Database(room=configured())
    store = store_on(database, monkeypatch)
    store.apply(ROOM, [MESSAGE], {DANA: "Dana"})
    assert database.wrote("INSERT INTO ingest.messages") == 1
    assert database.wrote("INSERT INTO ingest.contacts") == 1

    identity, message = uuid4(), uuid4()
    stored = {
        "id": message,
        "from_me": False,
        "author_key": str(identity),
        "sent_ts_ms": 1000,
        "kind": "text",
        "erased_at": None,
        "value": author_value(FieldProtector(bytes(32)), DANA),
    }
    database = Database(
        room=configured(),
        known=[{"id": identity}],
        message=[stored],
        changed=[{"id": message}],
    )
    store = store_on(database, monkeypatch)
    # A quoted message that was erased is not pointed at again.
    database.answers["linked"] = []
    store.apply(ROOM, [MESSAGE], {})
    assert database.wrote("INSERT INTO ingest.contacts") == 0
    database.answers["linked"] = [{"message_id": message}]
    store.apply(ROOM, [MESSAGE], {})
    assert database.wrote("INSERT INTO ingest.messages") == 1

    edit = Edit("$edit", DANA, 2000, "$one", "text", "new")
    monkeypatch.setattr(
        store,
        "_linked",
        lambda c, conv, event_id: None if event_id != "$one" else {"message_id": message},
    )
    for change in (
        {"erased_at": datetime.now(UTC)},
        {"kind": "sticker"},
        {"value": "other"},
        {"from_me": True},
    ):
        database.answers["message"] = [stored | change]
        store.apply(ROOM, [edit], {})
    assert database.wrote("UPDATE ingest.messages SET body_enc = %s") == 0
    database.answers["message"] = [stored]
    store.apply(ROOM, [edit], {})
    assert database.wrote("UPDATE ingest.messages SET body_enc = %s") == 1
    store.apply(ROOM, [Redaction("$one")], {})
    assert database.wrote("UPDATE ingest.messages SET body_enc = NULL") == 1
    # A second redaction changes nothing, but one after the body expired still counts.
    for reason, writes in (("remote", 1), ("retention", 2)):
        gone = {"erased_at": datetime.now(UTC), "erased_reason": reason}
        database.answers["message"] = [stored | gone]
        store.apply(ROOM, [Redaction("$one")], {})
        assert database.wrote("UPDATE ingest.messages SET body_enc = NULL") == writes


def test_a_long_catch_up_is_written_in_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    database = Database(room=configured())
    store = store_on(database, monkeypatch)
    events = [
        Message(f"$event{n}", DANA, 1000 + n, "text", "hello")
        for n in range(matrix_store.BATCH + 1)
    ]
    store.apply(ROOM, events, {})
    assert database.wrote("SELECT id, enabled, enabled_at") == 2
    assert database.wrote("INSERT INTO ingest.messages") == matrix_store.BATCH + 1

    # Disabled between two batches: what is left is not stored.
    database = Database(room=configured())
    store = store_on(database, monkeypatch)
    apply_batch = store._apply_batch

    def disable_after(*args: Any) -> None:
        apply_batch(*args)
        database.answers["room"] = configured(enabled=False)

    monkeypatch.setattr(store, "_apply_batch", disable_after)
    store.apply(ROOM, events, {})
    assert database.wrote("INSERT INTO ingest.messages") == matrix_store.BATCH


@pytest.mark.parametrize("flag", [None, "true"])
def test_ingest_from_env_starts_the_adapter_only_with_the_flag(
    flag: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = MagicMock()

    async def follow_rooms(reader: matrix.MatrixReader, store: MatrixStore) -> None:
        started(store.own)

    deployed(tmp_path, monkeypatch, flag)
    monkeypatch.setattr(ingest_app, "follow", AsyncMock())
    monkeypatch.setattr(ingest_app, "follow_rooms", follow_rooms)
    with TestClient(ingest_app.from_env()):
        pass
    assert started.call_args_list == ([call(frozenset(OWN))] if flag else [])


@pytest.mark.parametrize("flag", [None, "true"])
def test_web_from_env_serves_the_bridge_form_only_with_the_flag(
    flag: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployed(tmp_path, monkeypatch, flag)
    sessions = MagicMock()
    sessions.return_value.active.return_value = True
    sessions.return_value.csrf.return_value = "fixture-csrf"
    sessions.return_value.authorized_write.side_effect = lambda token, operation: operation(
        MagicMock()
    )
    enable = MagicMock()
    monkeypatch.setattr(browser, "Sessions", sessions)
    monkeypatch.setattr(IngestStore, "enable_bridged", enable)
    client = TestClient(browser.from_env(), base_url="https://testserver", follow_redirects=False)
    client.cookies.set(SESSION, "token")
    fields = {"csrf": "fixture-csrf", "room": ROOM, "title": "t", "kind": "direct"}
    response = client.post("/settings/bridge", data=fields | {"knowledge": "no"})
    assert response.status_code == (303 if flag else 404)
    assert enable.call_count == (1 if flag else 0)


def deployed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str | None) -> None:
    """The environment compose.bridge.yaml gives the services, with or without the flag."""
    key, secret = tmp_path / "field.key", tmp_path / "secret"
    key.write_bytes(bytes(range(32)))
    key.chmod(0o600)
    secret.write_text("fixture-token\n")
    for name, value in {
        "DATABASE_URL": "unused",
        "RELANCE_FIELD_KEY_FILE": str(key),
        "RELANCE_SIGNAL_OWNER_ACI": str(UUID(int=1)),
        "RELANCE_INGEST_READ_TOKEN_FILE": str(secret),
        "RELANCE_GATEWAY_ORIGIN": "http://gateway.invalid",
        "RELANCE_GATEWAY_INGEST_TOKEN_FILE": str(secret),
        "RELANCE_WEB_PASSWORD_FILE": str(secret),
        "RELANCE_GATEWAY_DISCOVERY_TOKEN_FILE": str(secret),
        "RELANCE_WEB_HOSTS": "testserver",
        "RELANCE_MATRIX_ORIGIN": ORIGIN,
        "RELANCE_MATRIX_TOKEN_FILE": str(secret),
        "RELANCE_MATRIX_SELF": OWNER_USER,
        "RELANCE_MATRIX_BOTS": BOT,
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("RELANCE_LABELLING", raising=False)
    if flag is None:
        monkeypatch.delenv("RELANCE_MATRIX_BRIDGE", raising=False)
    else:
        monkeypatch.setenv("RELANCE_MATRIX_BRIDGE", flag)


def test_the_web_form_exists_only_with_the_flag() -> None:
    store, sessions = MagicMock(spec=IngestStore), MagicMock(spec=Sessions)
    sessions.active.return_value = True
    sessions.csrf.return_value = "fixture-csrf"
    sessions.authorized_write.side_effect = lambda token, operation: operation(MagicMock())
    store.configured_conversations.return_value = []
    discovery = MagicMock(list_conversations=AsyncMock(return_value=[]))
    fields = {"csrf": "fixture-csrf", "room": ROOM, "title": "t", "kind": "direct"}
    for enabled in (False, True):
        app = create_app(store, sessions, discovery, ["relance.example.test"], bridge=enabled)
        client = TestClient(app, base_url="https://relance.example.test", follow_redirects=False)
        client.cookies.set(SESSION, "token")
        assert ("untested against the live service" in client.get("/settings").text) is enabled
        response = client.post("/settings/bridge", data=fields | {"knowledge": "yes"})
        assert response.status_code == (303 if enabled else 404)
    store.enable_bridged.assert_called_once()
    bad = client.post("/settings/bridge", data=fields | {"knowledge": "maybe"})
    assert bad.status_code == 422
    store.enable_bridged.side_effect = ValueError
    refused = client.post("/settings/bridge", data=fields | {"knowledge": "no"})
    assert refused.status_code == 422


@pytest.mark.parametrize(
    "room,kind,title",
    [
        ("abc", "direct", "t"),
        (ROOM, "channel", "t"),
        (ROOM, "direct", " "),
        (ROOM, "direct", "a" * 201),
    ],
)
def test_a_bridged_room_is_validated(room: str, kind: Any, title: str) -> None:
    transaction = MagicMock()
    store = IngestStore("unused", FieldProtector(bytes(32)), UUID(int=1))
    with pytest.raises(ValueError):
        store.enable_bridged(room, kind, title, knowledge=False, transaction=transaction)
    assert not transaction.execute.called
    transaction.execute.return_value.fetchone.return_value = None
    with pytest.raises(ValueError, match="conflicts"):
        store.enable_bridged(ROOM, "direct", "t", knowledge=False, transaction=transaction)


@pytest.mark.parametrize(
    "sender,reason,kept",
    [
        (BOT, "Message disappeared", True),
        (DANA, "Message disappeared", False),
        (BOT, "", False),
        (BOT, None, False),
    ],
)
def test_only_the_bots_timer_redaction_is_ignored(
    sender: str, reason: str | None, kept: bool
) -> None:
    redaction = event(
        {"redacts": "$zero", "reason": reason}, type="m.room.redaction", sender=sender
    )
    assert parse(redaction, OWN, BOTS) == (None if kept else Redaction("$zero"))
    redacted = event({}, type="m.sticker", unsigned={"redacted_because": redaction})
    assert parse(redacted, OWN, BOTS) == (None if kept else Redaction("$one"))


def test_deletions_are_read_past_the_message_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(matrix, "MAX_PAGES", 2)
    server = filled(1)
    store = FakeStore(True, "s1")
    server.redact(ROOM, "$event1", 2000)
    for index in range(8):
        server.message(ROOM, DANA, f"later {index}", 3000 + index)
    read(server, store)
    assert store.applied[0] == Redaction("$event1")
    assert [item.body for item in store.applied[1:]] == [f"later {index}" for index in range(2, 8)]
    assert "bridge_history_cut_short" in [record.getMessage() for record in caplog.records]
    assert store.since == "s10"


def test_a_gap_of_large_messages_is_cut_short_by_size(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The largest text Matrix carries, made four bytes a character in memory by one emoji.
    body = "x" * 60_000 + "\N{GRINNING FACE}"
    monkeypatch.setattr(matrix, "MAX_GAP_BYTES", 3 * sys.getsizeof(body))
    server = filled(1)
    store = FakeStore(True, "s1")
    server.redact(ROOM, "$event1", 2000)
    for index in range(12):
        server.message(ROOM, DANA, f"{index:02}{body}", 3000 + index)
    read(server, store)
    # Two in the sync, then two pages of two before the budget is spent. The deletion behind them
    # is still read, and the cursor moves past the gap instead of reading it for ever.
    assert store.applied[0] == Redaction("$event1")
    assert [item.body[:2] for item in store.applied[1:]] == [f"{n:02}" for n in range(6, 12)]
    assert [r.getMessage() for r in caplog.records].count("bridge_history_cut_short") == 1
    assert store.since == "s14"


def test_history_that_never_ends_does_not_move_the_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(matrix, "MAX_PAGES", 1)
    monkeypatch.setattr(matrix, "MAX_REDACTION_PAGES", 2)
    pages = iter(range(100))
    monkeypatch.setattr(
        matrix.MatrixReader,
        "history",
        AsyncMock(side_effect=lambda *a, **k: ([], f"t{next(pages)}")),
    )
    store = FakeStore(True, "s0")
    with pytest.raises(matrix.BridgeUnavailable):
        read(filled(6), store)
    assert store.since == "s0" and store.applied == []


def test_a_bridge_user_digest_needs_the_field_key() -> None:
    first, second = FieldProtector(bytes(32)), FieldProtector(bytes(range(32)))
    user = "@whatsapp_12025550147:example.test"
    assert author_value(first, user) == author_value(FieldProtector(bytes(32)), user)
    assert author_value(first, user) != author_value(second, user)
    assert author_value(first, user) != hashlib.sha256(user.encode()).hexdigest()
