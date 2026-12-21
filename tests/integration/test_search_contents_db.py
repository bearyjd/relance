import os
import secrets
from uuid import UUID, uuid4

import psycopg
import pytest

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.ingest.store import IngestStore
from relance.web.search import SearchStore, SearchUnavailable


def test_search_scopes_body_decryption_and_excludes_disabled_derivatives() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    protector = FieldProtector(secrets.token_bytes(32))
    ingest = IngestStore(url, protector, UUID("00000000-0000-4000-8000-000000000001"))
    visible, disabled = str(uuid4()), str(uuid4())
    first = ingest.enable(visible, "direct", "Synthetic visible", knowledge=True)
    second = ingest.enable(disabled, "direct", "Synthetic disabled", knowledge=True)
    active_id = ingest.ingest(
        {
            "sourceUuid": visible,
            "dataMessage": {
                "timestamp": 1760000000000,
                "message": "Earlier " * 80 + "Fixture needle",
            },
        }
    )
    hidden_id = ingest.ingest(
        {
            "sourceUuid": disabled,
            "dataMessage": {
                "timestamp": 1760000000000,
                "message": "Do not return this fixture needle",
            },
        }
    )
    assert active_id is not None and hidden_id is not None
    with psycopg.connect(url) as connection:
        for scope in (first, second):
            connection.execute(
                "INSERT INTO crm.items (kind, channel, conversation_id, summary, confidence) "
                "VALUES ('ask', 'signal', %s, 'A synthetic fixture needle', 0.9)",
                (scope,),
            )
            connection.execute(
                "INSERT INTO knowledge.notes (conversation_id, origin, subject, body) "
                "VALUES (%s, 'web', 'Note', 'A saved fixture needle')",
                (scope,),
            )
    search = SearchStore(url, protector)
    try:
        assert ingest.disable(second)
        general = search.find("fixture needle")
        assert general.messages == []
        assert [row["conversation_id"] for row in general.items] == [first]
        assert [row["conversation_id"] for row in general.notes] == [first]
        scoped = search.find("FIXTURE NEEDLE", first)
        assert [row["id"] for row in scoped.messages] == [active_id]
        assert "Fixture needle" in scoped.messages[0]["excerpt"]
        with pytest.raises(SearchUnavailable):
            search.find("fixture needle", second)
    finally:
        with psycopg.connect(url) as connection:
            scopes = [first, second]
            connection.execute(
                "DELETE FROM knowledge.notes WHERE conversation_id = ANY(%s)", (scopes,)
            )
            connection.execute("DELETE FROM crm.items WHERE conversation_id = ANY(%s)", (scopes,))
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = ANY(%s)", (scopes,)
            )
            connection.execute("DELETE FROM ingest.conversations WHERE id = ANY(%s)", (scopes,))
