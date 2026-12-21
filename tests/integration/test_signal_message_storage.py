"""Exercise retraction, edits, attachments and timers through the production writer."""

import os
from uuid import UUID, uuid4

import psycopg
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.rows import dict_row

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.ingest.envelope import Json
from relance.ingest.store import IngestStore

OWNER = UUID("00000000-0000-4000-8000-000000000001")
START = 1_760_000_000_000


def test_message_lifecycle() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    protector = FieldProtector(AESGCM.generate_key(bit_length=256))
    store = IngestStore(url, protector, OWNER)
    sender = str(uuid4())
    group = "synthetic-group-" + str(uuid4())
    conversation = store.enable(group, "group", "Example group")

    def data(offset: int, **fields: object) -> Json:
        return {
            "timestamp": START + offset,
            "groupInfo": {
                "groupId": group,
                "type": "DELIVER",
            },
            **fields,
        }

    def receive(offset: int, **fields: object) -> UUID | None:
        return store.ingest(
            {
                "sourceUuid": sender,
                "sourceName": "Example author",
                "dataMessage": data(offset, **fields),
            }
        )

    try:
        assert receive(1, remoteDelete={"targetTimestamp": START + 2}) is None
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT count(*) FROM ingest.tombstones WHERE conversation_id = %s",
                (conversation,),
            ).fetchone() == (0,)
        assert receive(14, remoteDelete={"targetTimestamp": START + 2}) is None
        assert receive(2, message="Synthetic tombstoned body") is None
        message = receive(
            3,
            message="Synthetic attachment caption",
            expiresInSeconds=1,
            attachments=[
                {
                    "contentType": "application/pdf",
                    "filename": "example-rehearsal.pdf",
                    "size": 128,
                }
            ],
        )
        assert message is not None
        # A preceding worker would use the same author as the delayed delivery
        # and insert without the revision column. The database must reject it.
        delayed_id = uuid4()
        delayed_body = protector.protect("message", delayed_id, "Synthetic tombstoned body")
        with psycopg.connect(url) as connection:
            with (
                pytest.raises(psycopg.errors.NotNullViolation) as rejected,
                connection.transaction(),
            ):
                connection.execute(
                    "INSERT INTO ingest.messages (id, conversation_id, channel, from_me, "
                    "author_identity_id, author_key, sent_ts_ms, sent_at, kind, body_enc, "
                    "key_version) SELECT %s, %s, 'signal', false, id, id::text, %s, now(), "
                    "'text', %s, %s FROM ingest.identities WHERE channel = 'signal' "
                    "AND kind = 'aci' AND value = %s "
                    "ON CONFLICT (conversation_id, author_key, sent_ts_ms, dedupe_ordinal) "
                    "DO NOTHING",
                    (
                        delayed_id,
                        conversation,
                        START + 2,
                        delayed_body,
                        protector.key_version,
                        sender,
                    ),
                )
            assert rejected.value.diag.column_name == "writer_revision"
            assert (
                connection.execute(
                    "SELECT 1 FROM ingest.messages WHERE id = %s",
                    (delayed_id,),
                ).fetchone()
                is None
            )
            assert connection.execute(
                "SELECT writer_revision FROM ingest.messages WHERE id = %s",
                (message,),
            ).fetchone() == (4,)
        assert receive(4, message="Hidden media", viewOnce=True) is None
        assert receive(5, contacts=[{"name": {"givenName": "Synthetic private card name"}}])
        assert receive(6, sticker={"stickerId": 1})
        assert receive(7, pollCreate={"question": "Which key?", "options": ["A", "B"]})
        assert receive(
            8,
            attachments=[
                {
                    "contentType": "audio/aac",
                    "filename": "example-note.aac",
                    "isVoiceNote": True,
                    "caption": "Synthetic muted caption",
                }
            ],
        )
        assert (
            receive(
                9,
                reaction={
                    "targetSentTimestamp": START + 3,
                    "targetAuthorUuid": sender,
                    "emoji": "✅",
                    "isRemove": False,
                },
            )
            == message
        )
        with psycopg.connect(url, row_factory=dict_row) as dict_connection:
            attachment = dict_connection.execute(
                "SELECT id, filename_enc, key_version FROM ingest.attachments "
                "WHERE message_id = %s",
                (message,),
            ).fetchone()
            assert attachment is not None
            assert (
                protector.reveal(
                    "filename",
                    attachment["id"],
                    attachment["filename_enc"],
                    key_version=attachment["key_version"],
                )
                == "example-rehearsal.pdf"
            )
            assert b"example-rehearsal.pdf" not in attachment["filename_enc"]
            assert dict_connection.execute(
                "SELECT emoji FROM ingest.reactions WHERE message_id = %s",
                (message,),
            ).fetchone() == {"emoji": "✅"}
        assert (
            receive(
                10,
                reaction={
                    "targetSentTimestamp": START + 3,
                    "targetAuthorUuid": sender,
                    "emoji": "✅",
                    "isRemove": True,
                },
            )
            == message
        )
        assert (
            receive(
                11,
                message="Should ignore membership",
                groupInfo={
                    "groupId": group,
                    "type": "UPDATE",
                },
            )
            is None
        )
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT count(*) FROM ingest.reactions WHERE message_id = %s AND NOT removed",
                (message,),
            ).fetchone() == (0,)
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT emoji, removed FROM ingest.reactions WHERE message_id = %s",
                (message,),
            ).fetchone() == (None, True)
        assert (
            receive(
                20,
                reaction={
                    "targetSentTimestamp": START + 3,
                    "targetAuthorUuid": sender,
                    "emoji": "Synthetic private reaction",
                    "isRemove": False,
                },
            )
            is None
        )
        assert (
            store.ingest(
                {
                    "sourceUuid": sender,
                    "serverReceivedTimestamp": START + 12,
                    "dataMessage": data(
                        500_000,
                        reaction={
                            "targetSentTimestamp": START + 3,
                            "targetAuthorUuid": sender,
                            "emoji": "✅",
                            "isRemove": False,
                        },
                    ),
                }
            )
            is None
        )
        edit = {
            "sourceUuid": sender,
            "editMessage": {
                "targetSentTimestamp": START + 3,
                "dataMessage": data(12, message="Synthetic edited body"),
            },
        }
        assert store.ingest(edit) == message
        assert store.ingest(edit) is None
        rows = store.messages(conversation, 100)
        assert rows is not None
        assert [(row["kind"], row["text"]) for row in rows] == [
            ("attachment", "Synthetic edited body"),
            ("contact_card", "[contact card]"),
            ("sticker", "[sticker]"),
            ("poll", "Which key?\nA\nB"),
            ("voice_note", "[voice note]"),
        ]
        assert rows[0]["expires_in_seconds"] == 1
        quoted = receive(
            15,
            message="Example reply",
            quote={
                "authorUuid": sender,
                "id": START + 3,
                "text": "Synthetic ignored quote body",
            },
        )
        assert quoted is not None
        assert store.disable(conversation)
        assert (
            receive(
                13,
                adminDelete={
                    "targetAuthorUuid": sender,
                    "targetTimestamp": START + 3,
                },
            )
            == message
        )
        assert store.ingest(edit) is None
        assert store.messages(conversation, 100) is None
        events = [row for row in store.events(0, 100) if row["conversation_id"] == conversation]
        assert [(row["type"], row["message_id"]) for row in events] == [
            ("message.correction_invalidated", message),
            ("message.erased", message),
            ("message.quote_erased", quoted),
        ]
        with psycopg.connect(url) as connection:
            row = connection.execute(
                "SELECT body_enc, erased_reason FROM ingest.messages WHERE id = %s",
                (message,),
            ).fetchone()
            assert row == (None, "remote")
            assert connection.execute(
                "SELECT count(*) FROM ingest.attachments WHERE message_id = %s",
                (message,),
            ).fetchone() == (0,)
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = %s", (conversation,)
            )
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (conversation,))
            connection.execute(
                "DELETE FROM ingest.contacts WHERE id IN "
                "(SELECT contact_id FROM ingest.identities WHERE value = %s)",
                (sender,),
            )
