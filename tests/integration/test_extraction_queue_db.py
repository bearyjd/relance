import os
from uuid import uuid4

import psycopg
import pytest

from relance.db.migrate import migrate
from relance.extraction.queue import ExtractionQueue, IngestEvent


def test_page_is_atomic_and_remote_erasure_prevents_requeue() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    queue = ExtractionQueue(url)
    conversation, message, item = uuid4(), uuid4(), uuid4()
    after = queue.cursor()
    created = IngestEvent(after + 2, "message.created", conversation, message)
    edited = IngestEvent(after + 3, "message.edited", conversation, message)
    erased = IngestEvent(after + 4, "message.erased", conversation, message)
    malformed = IngestEvent(after + 5, "message.edited", conversation, None)
    with psycopg.connect(url) as connection:
        connection.execute(
            "INSERT INTO crm.items (id, kind, channel, conversation_id, summary, confidence) "
            "VALUES (%s, 'ask', 'signal', %s, 'Synthetic reminder', 0.9)",
            (item, conversation),
        )
        connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item, message))

    try:
        assert queue.consume(after, [created, edited])
        assert queue.cursor() == edited.seq
        assert not queue.consume(after, [created, edited])

        with pytest.raises(ValueError, match="require conversation and message IDs"):
            queue.consume(edited.seq, [erased, malformed])
        assert queue.cursor() == edited.seq
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT event_seq FROM core.extraction_pending WHERE message_id = %s", (message,)
            ).fetchone() == (edited.seq,)
            assert connection.execute(
                "SELECT source_redacted FROM crm.items WHERE id = %s", (item,)
            ).fetchone() == (False,)

        late_edit = IngestEvent(after + 7, "message.edited", conversation, message)
        ignored = IngestEvent(after + 8, "message.reacted", None, None)
        assert queue.consume(edited.seq, [erased, late_edit, ignored])
        assert queue.cursor() == ignored.seq
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT event_seq FROM core.extraction_erased WHERE message_id = %s", (message,)
            ).fetchone() == (erased.seq,)
            assert (
                connection.execute(
                    "SELECT event_seq FROM core.extraction_pending WHERE message_id = %s",
                    (message,),
                ).fetchone()
                is None
            )
            assert connection.execute(
                "SELECT source_redacted FROM crm.items WHERE id = %s", (item,)
            ).fetchone() == (True,)
    finally:
        with psycopg.connect(url) as connection:
            connection.execute("DELETE FROM crm.items WHERE id = %s", (item,))
            connection.execute(
                "DELETE FROM core.extraction_pending WHERE message_id = %s", (message,)
            )
            connection.execute(
                "DELETE FROM core.extraction_erased WHERE message_id = %s", (message,)
            )
            connection.execute("UPDATE core.extraction_cursor SET seq = %s", (after,))
