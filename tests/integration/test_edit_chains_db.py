"""A message stays reachable by the time of any of its edits, in whatever order they arrive."""

import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate, upgrade
from relance.ingest.envelope import Json
from relance.ingest.store import IngestStore

OWNER = UUID("00000000-0000-4000-8000-000000000001")
START = 1_760_000_000_000


class Chat:
    def __init__(self) -> None:
        self.url = os.environ["DATABASE_URL"]
        migrate(self.url)
        self.protector = FieldProtector(AESGCM.generate_key(bit_length=256))
        self.store = IngestStore(self.url, self.protector, OWNER)
        self.sender = str(uuid4())
        self.conversation = self.store.enable(self.sender, "direct", "Example person")

    def say(self, at: int, body: str, **fields: object) -> UUID | None:
        payload = {"timestamp": START + at, "message": body, **fields}
        return self.store.ingest({"sourceUuid": self.sender, "dataMessage": payload})

    def edit(self, at: int, of: int, body: str, **fields: object) -> UUID | None:
        payload: Json = {"timestamp": START + at, "message": body, **fields}
        edit = {"targetSentTimestamp": START + of, "dataMessage": payload}
        return self.store.ingest({"sourceUuid": self.sender, "editMessage": edit})

    def delete(self, at: int, of: int) -> UUID | None:
        return self.say(at, "", remoteDelete={"targetTimestamp": START + of})

    def body(self, message: UUID) -> str | None:
        with psycopg.connect(self.url) as connection:
            row = connection.execute(
                "SELECT body_enc, key_version FROM ingest.messages WHERE id = %s", (message,)
            ).fetchone()
        assert row is not None
        if row[0] is None:
            return None
        return self.protector.reveal("message", message, row[0], key_version=row[1])

    def rows(self, query: str) -> list[tuple[object, ...]]:
        with psycopg.connect(self.url) as connection:
            return connection.execute(query, (self.conversation,)).fetchall()


def test_edit_edit_delete_with_each_naming_the_one_before() -> None:
    chat = Chat()
    message = chat.say(1, "first")
    assert message is not None
    assert chat.edit(2, 1, "second") == message
    assert chat.edit(3, 2, "third") == message
    assert chat.body(message) == "third"
    reply = chat.say(4, "a reply", quote={"id": START + 3, "authorUuid": chat.sender})
    assert reply is not None
    quoted = (
        "SELECT quote_ts_ms FROM ingest.messages WHERE conversation_id = %s AND quote_ts_ms > 0"
    )
    assert chat.rows(quoted) == [(START + 1,)]
    liked = {
        "emoji": "\U0001f44d",
        "targetAuthorUuid": chat.sender,
        "targetSentTimestamp": START + 3,
        "isRemove": False,
    }
    assert chat.say(5, "", reaction=liked) == message
    assert chat.delete(6, 3) == message
    assert chat.body(message) is None
    lost = "SELECT quote_ts_ms, quote_lost FROM ingest.messages WHERE conversation_id = %s "
    assert (None, True) in chat.rows(lost)
    assert chat.say(1, "first") is None
    assert chat.edit(7, 3, "late") is None
    assert chat.body(message) is None


@pytest.mark.parametrize("named", [2, 3])
def test_a_delete_naming_an_edit_that_has_not_arrived(named: int) -> None:
    chat = Chat()
    message = chat.say(1, "first")
    assert message is not None
    assert chat.delete(4, named) is None
    # The later edit arrives first, so nothing yet leads from it to the message.
    assert chat.edit(3, 2, "third") is None
    assert chat.edit(2, 1, "second") == message
    assert chat.body(message) is None


@pytest.mark.parametrize("named", [1, 2])
def test_an_original_arriving_after_its_edit_and_delete_is_not_stored(named: int) -> None:
    chat = Chat()
    assert chat.edit(2, 1, "second") is None
    assert chat.delete(3, named) is None
    assert chat.say(1, "first") is None


def test_an_edit_whose_body_is_refused_can_still_be_named() -> None:
    chat = Chat()
    message = chat.say(1, "first")
    assert message is not None
    attachment = [{"contentType": "image/png", "size": 1}]
    assert chat.edit(2, 1, "captioned", attachments=attachment) is None
    assert chat.delete(3, 2) == message
    assert chat.body(message) is None


def test_a_single_edit_is_unchanged() -> None:
    chat = Chat()
    message = chat.say(1, "first")
    assert message is not None
    assert chat.edit(2, 1, "second") == message
    assert chat.edit(2, 1, "second") is None
    assert chat.body(message) == "second"


def test_a_disabled_conversation_follows_edits_only_to_stored_messages() -> None:
    chat = Chat()
    message = chat.say(1, "first")
    assert message is not None
    assert chat.store.disable(chat.conversation)
    assert chat.edit(2, 1, "never read") is None
    assert chat.edit(12, 11, "unknown message") is None
    assert chat.body(message) == "first"
    kept = "SELECT edit_ts_ms FROM ingest.edit_timestamps WHERE conversation_id = %s"
    assert chat.rows(kept) == [(START + 2,)]
    assert chat.delete(3, 2) == message
    assert chat.body(message) is None


def test_a_delete_after_expiry_still_follows_an_edit() -> None:
    chat = Chat()
    message = chat.say(1, "first")
    assert message is not None
    assert chat.edit(2, 1, "second") == message
    # One conversation a call, and other tests leave theirs in this database.
    due = datetime.now(UTC) + timedelta(days=2)
    with psycopg.connect(chat.url, autocommit=True) as connection:
        while connection.execute("SELECT ingest.expire_bodies(%s, 1, 500)", (due,)).fetchone() != (
            0,
        ):
            pass
    assert chat.body(message) is None
    assert chat.edit(3, 2, "third") is None
    assert chat.delete(4, 3) == message
    reason = "SELECT erased_reason FROM ingest.messages WHERE conversation_id = %s"
    assert chat.rows(reason) == [("remote",)]


def test_the_upgrade_recovers_the_edit_time_of_a_stored_message() -> None:
    name = f"relance_edits_{uuid4().hex[:12]}"
    url = make_url(os.environ["DATABASE_URL"]).set(database=name)
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        try:
            engine = create_engine(url.set(drivername="postgresql+psycopg"))
            with engine.begin() as connection:
                upgrade(connection, "0035")
            engine.dispose()
            old = url.render_as_string(hide_password=False)
            with psycopg.connect(old) as connection:
                connection.execute(
                    "INSERT INTO core.settings (key, value) VALUES ('compose_deployment', "
                    "jsonb_build_object('owner', %s::text))",
                    (str(OWNER),),
                )
                connection.execute(
                    "WITH scope AS (INSERT INTO ingest.conversations (channel, external_id, type, "
                    "title, enabled) VALUES ('signal', 'x', 'group', 'Old', true) RETURNING id) "
                    "INSERT INTO ingest.messages (conversation_id, channel, from_me, author_key, "
                    "sent_ts_ms, sent_at, edited_at, kind, body_enc, writer_revision) "
                    "SELECT id, 'signal', true, 'me', 1000, to_timestamp(1), "
                    "to_timestamp(2.345), 'text', 'x', 4 FROM scope"
                )
            migrate(old)
            with psycopg.connect(old) as connection:
                assert connection.execute(
                    "SELECT author_aci, edit_ts_ms, target_ts_ms FROM ingest.edit_timestamps"
                ).fetchall() == [(str(OWNER), 2345, 1000)]
        finally:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
