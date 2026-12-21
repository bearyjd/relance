import os
import secrets
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.store import IngestStore
from relance.web.contacts import Contacts, ContactUnavailable


def test_contact_notes_and_vip_require_a_visible_owner_scope() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    ingest = IngestStore(
        url,
        FieldProtector(secrets.token_bytes(32)),
        UUID("00000000-0000-4000-8000-000000000001"),
    )
    sender = str(uuid4())
    scope = ingest.enable(sender, "direct", "Synthetic contact conversation")
    contact_name = "Synthetic owner contact"
    message = ingest.ingest(
        {
            "sourceUuid": sender,
            "sourceName": contact_name,
            "dataMessage": {"timestamp": 1760000000000, "message": "Synthetic fixture"},
        }
    )
    assert message is not None
    with psycopg.connect(url) as connection:
        selected = connection.execute(
            "SELECT contact_id, id FROM ingest.identities WHERE value = %s", (sender,)
        ).fetchone()
        assert selected is not None
        contact, identity = selected
        item = connection.execute(
            "INSERT INTO crm.items "
            "(kind, channel, conversation_id, identity_id, summary, confidence) "
            "VALUES ('ask', 'signal', %s, %s, 'Synthetic linked item', 0.9) RETURNING id",
            (scope, identity),
        ).fetchone()
        assert item is not None
        connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item[0], message))
    views = Contacts(url)
    try:
        page = views.render(contact, lambda page: page)
        assert [row["id"] for row in page.conversations] == [scope]
        assert not page.contact["vip"]
        assert [row["summary"] for row in page.items] == ["Synthetic linked item"]
        assert any(row["id"] == contact for row in views.list_rows())
        with psycopg.connect(url, row_factory=dict_row) as connection:
            views.set_vip(connection, contact, True)
            views.note(connection, contact, "Synthetic title", "A private fixture")
        page = views.render(contact, lambda page: page)
        assert page.contact["vip"]
        assert page.notes == [{"subject": "Synthetic title", "body": "A private fixture"}]
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT entry.sink, entry.op FROM knowledge.sink_deliveries entry "
                "JOIN knowledge.notes note ON note.id = entry.note_id WHERE note.contact_id = %s",
                (contact,),
            ).fetchall() == [("vault", "upsert")]
        with psycopg.connect(url, row_factory=dict_row) as role_connection:
            role_connection.execute("CREATE ROLE relance_contact_fixture NOLOGIN")
            role_connection.execute(
                "CREATE OR REPLACE VIEW core.compose_deployment AS SELECT '{}'::jsonb AS value"
            )
            for grant in GRANTS:
                if "relance_web" in grant:
                    role_connection.execute(
                        grant.replace(
                            "relance_ingest, relance_web", "relance_contact_fixture"
                        ).replace("relance_web", "relance_contact_fixture")
                    )
            role_connection.execute("SET LOCAL ROLE relance_contact_fixture")
            assert role_connection.execute(
                "SELECT has_column_privilege('ingest.identities', 'value', 'SELECT') AS allowed"
            ).fetchone() == {"allowed": False}
            views.set_vip(role_connection, contact, False)
            views.note(role_connection, contact, "Restricted role", "A second fixture")
            role_connection.rollback()
        assert ingest.disable(scope)
        with pytest.raises(ContactUnavailable):
            views.render(contact, lambda page: page)
        with psycopg.connect(url, row_factory=dict_row) as connection:
            with pytest.raises(ContactUnavailable):
                views.set_vip(connection, contact, False)
            with pytest.raises(ContactUnavailable):
                views.note(connection, contact, "Synthetic title", "A different private fixture")
        assert not any(row["id"] == contact for row in views.list_rows())
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(
                "DELETE FROM knowledge.sink_deliveries USING knowledge.notes note "
                "WHERE note_id = note.id AND note.contact_id = %s",
                (contact,),
            )
            connection.execute("DELETE FROM knowledge.notes WHERE contact_id = %s", (contact,))
            connection.execute("DELETE FROM crm.contact_prefs WHERE contact_id = %s", (contact,))
            connection.execute("DELETE FROM crm.items WHERE conversation_id = %s", (scope,))
            connection.execute("DELETE FROM ingest.events WHERE conversation_id = %s", (scope,))
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (scope,))
            connection.execute("DELETE FROM ingest.contacts WHERE id = %s", (contact,))
