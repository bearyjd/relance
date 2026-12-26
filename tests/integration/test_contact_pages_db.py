import os
import secrets
from uuid import UUID, uuid4

import psycopg
import pytest
from argon2 import PasswordHasher
from psycopg.rows import DictRow, dict_row

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.store import IngestStore
from relance.web.auth import InactiveSession, Sessions
from relance.web.contacts import Contacts, ContactUnavailable
from relance.web.item_views import ItemViews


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
            "VALUES ('ask', 'signal', %s, %s, 'Synthetic linked item', 0.9) RETURNING id, ref",
            (scope, identity),
        ).fetchone()
        assert item is not None
        connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item[0], message))
        uncited = connection.execute(
            "INSERT INTO crm.items "
            "(kind, channel, conversation_id, identity_id, summary, confidence) "
            "VALUES ('ask', 'signal', %s, %s, 'Uncited context item', 0.9) RETURNING id",
            (scope, identity),
        ).fetchone()
        assert uncited is not None
        connection.execute(
            "INSERT INTO crm.item_dependencies VALUES (%s, %s)", (uncited[0], message)
        )
    views = Contacts()
    sessions = Sessions(url, PasswordHasher().hash(secrets.token_urlsafe(32)))
    token = sessions.create()
    try:
        page = sessions.authorized_read(
            token, lambda tx: views.render(tx, contact, lambda page: page)
        )
        assert [row["id"] for row in page.conversations] == [scope]
        assert not page.contact["vip"]
        assert (
            sessions.authorized_read(token, lambda tx: views.contact_for_item(tx, item[1]))
            == contact
        )
        assert any(
            row["ref"] == item[1] and row["has_contact"]
            for row in ItemViews(url).list_rows("today")
        )
        assert {row["summary"] for row in page.items} == {
            "Synthetic linked item",
            "Uncited context item",
        }
        # Exercise both branches of crm.item_source_privacy before any consumer runs.
        ingest.ingest(
            {
                "sourceUuid": sender,
                "dataMessage": {
                    "timestamp": 1760000000001,
                    "remoteDelete": {
                        "timestamp": 1760000000001,
                        "targetTimestamp": 1760000000000,
                    },
                },
            }
        )
        assert (
            sessions.authorized_read(
                token, lambda tx: views.render(tx, contact, lambda current: current.items)
            )
            == []
        )
        with pytest.raises(ContactUnavailable):
            sessions.authorized_read(token, lambda tx: views.contact_for_item(tx, item[1]))

        def verify_locked_index(rows: list[dict[str, object]]) -> list[dict[str, object]]:
            with (
                psycopg.connect(url) as check,
                pytest.raises(psycopg.errors.LockNotAvailable),
            ):
                check.execute(
                    "SELECT id FROM ingest.contacts WHERE id = %s FOR UPDATE NOWAIT", (contact,)
                )
            with (
                psycopg.connect(url) as check,
                pytest.raises(psycopg.errors.LockNotAvailable),
            ):
                check.execute(
                    "SELECT id FROM ingest.conversations WHERE id = %s FOR UPDATE NOWAIT",
                    (scope,),
                )
            return rows

        assert any(
            row["id"] == contact
            for row in sessions.authorized_read(
                token, lambda tx: views.render_index(tx, verify_locked_index)
            )
        )

        def expire_while_rendering(tx: psycopg.Connection[DictRow]) -> str:
            tx.execute(
                "UPDATE core.web_sessions SET expires_at = clock_timestamp() "
                "WHERE token_sha256 = %s",
                (sessions._digest(b"session", token),),
            )
            return "Synthetic response must be suppressed"

        with pytest.raises(InactiveSession):
            sessions.authorized_read(token, expire_while_rendering)
        assert sessions.active(token)
        sessions.authorized_write(token, lambda tx: views.set_vip(tx, contact, True))
        sessions.authorized_write(
            token, lambda tx: views.note(tx, contact, scope, "Synthetic title", "A private fixture")
        )
        with pytest.raises(ContactUnavailable):
            sessions.authorized_write(
                token, lambda tx: views.note(tx, contact, uuid4(), "Unknown scope", "No fixture")
            )
        sessions.revoke(token)
        with pytest.raises(InactiveSession):
            sessions.authorized_read(token, lambda tx: views.render(tx, contact, lambda page: page))
        with pytest.raises(InactiveSession):
            sessions.authorized_write(
                token, lambda tx: views.note(tx, contact, scope, "Revoked", "No fixture")
            )
        token = sessions.create()
        page = sessions.authorized_read(
            token, lambda tx: views.render(tx, contact, lambda page: page)
        )
        assert page.contact["vip"]
        assert page.notes == [
            {"subject": "Synthetic title", "body": "A private fixture", "channel": "signal"}
        ]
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
            privileges = role_connection.execute(
                "SELECT has_table_privilege('knowledge.notes', 'INSERT') AS note, "
                "has_table_privilege('knowledge.sink_deliveries', 'INSERT') AS sink, "
                "has_table_privilege('crm.contact_prefs', 'UPDATE') AS preference"
            ).fetchone()
            assert privileges == {"note": False, "sink": False, "preference": False}
            assert (
                views.render(role_connection, contact, lambda page: page.contact["id"]) == contact
            )
            assert any(
                row["id"] == contact
                for row in views.render_index(role_connection, lambda rows: rows)
            )
            views.set_vip(role_connection, contact, False)
            views.note(role_connection, contact, scope, "Restricted role", "A second fixture")
            role_connection.rollback()
        with psycopg.connect(url, row_factory=dict_row) as writer:
            writer.execute(
                "ALTER TABLE knowledge.sink_deliveries ADD CHECK (sink <> 'vault') NOT VALID"
            )
            with pytest.raises(psycopg.errors.CheckViolation), writer.transaction():
                views.note(writer, contact, scope, "Undeliverable", "Rollback fixture")
            assert (
                writer.execute(
                    "SELECT 1 FROM knowledge.notes WHERE contact_id = %s AND subject = %s",
                    (contact, "Undeliverable"),
                ).fetchone()
                is None
            )
            writer.rollback()
        assert ingest.disable(scope)
        with pytest.raises(ContactUnavailable):
            sessions.authorized_read(token, lambda tx: views.render(tx, contact, lambda page: page))
        with psycopg.connect(url, row_factory=dict_row) as writer:
            with pytest.raises(ContactUnavailable):
                views.set_vip(writer, contact, False)
            with pytest.raises(ContactUnavailable):
                views.note(writer, contact, scope, "Synthetic title", "A different private fixture")
        assert not any(
            row["id"] == contact
            for row in sessions.authorized_read(
                token, lambda tx: views.render_index(tx, lambda x: x)
            )
        )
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
