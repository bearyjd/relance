import os
import secrets
from uuid import UUID, uuid4

import psycopg

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.ingest.store import IngestStore
from relance.web.item_views import ItemViews


def test_item_views_hide_disabled_and_remotely_erased_sources() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    owner = UUID("00000000-0000-4000-8000-000000000001")
    ingest = IngestStore(url, FieldProtector(secrets.token_bytes(32)), owner)
    sender = str(uuid4())
    conversation = ingest.enable(sender, "direct", "Synthetic conversation")
    message = ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": 1760000000000, "message": "Fixture"}}
    )
    assert message is not None
    item = uuid4()
    with psycopg.connect(url) as connection:
        connection.execute(
            "INSERT INTO crm.items (id, kind, channel, conversation_id, summary, confidence) "
            "VALUES (%s, 'ask', 'signal', %s, 'Synthetic item', 0.9)",
            (item, conversation),
        )
        connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item, message))

    views = ItemViews(url)
    try:
        assert not [
            row
            for row in views.list_rows("waiting-on-them")
            if row["conversation_id"] == conversation
        ]
        row = next(
            row for row in views.list_rows("today") if row["conversation_id"] == conversation
        )
        assert row["summary"] == "Synthetic item" and row["source_ids"] == [message]
        assert ingest.messages(conversation, 1, only=uuid4()) == []
        source = ingest.messages(conversation, 1, only=message)
        assert source is not None and source[0]["text"] == "Fixture"
        ingest.ingest(
            {
                "sourceUuid": sender,
                "dataMessage": {
                    "timestamp": 1760000000001,
                    "remoteDelete": {"timestamp": 1760000000001, "targetTimestamp": 1760000000000},
                },
            }
        )
        row = next(
            row for row in views.list_rows("today") if row["conversation_id"] == conversation
        )
        assert row["summary"] == "Source deleted" and row["source_ids"] == []
        assert ingest.disable(conversation)
        assert not [
            row for row in views.list_rows("today") if row["conversation_id"] == conversation
        ]
        assert ingest.messages(conversation, 1, only=message) is None
    finally:
        with psycopg.connect(url) as connection:
            connection.execute("DELETE FROM crm.items WHERE id = %s", (item,))
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = %s", (conversation,)
            )
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (conversation,))
