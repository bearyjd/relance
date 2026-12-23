import os
import secrets
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from relance.crm.items import Action, InvalidTransition, ItemStore, source_revisions
from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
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
    context = ingest.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {"timestamp": 1760000000001, "message": "Synthetic context"},
        }
    )
    assert message is not None and context is not None
    item = uuid4()
    with psycopg.connect(url) as connection:
        connection.execute(
            "INSERT INTO crm.items (id, kind, channel, conversation_id, summary, confidence) "
            "VALUES (%s, 'ask', 'signal', %s, 'Synthetic item', 0.9)",
            (item, conversation),
        )
        connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item, message))
        connection.execute("INSERT INTO crm.item_dependencies VALUES (%s, %s)", (item, context))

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
        old_sources = row["source_revision"]
        ref = row["ref"]
        assert [found["summary"] for found in views.find(ref)] == ["Synthetic item"]
        assert views.find(2**63 - 1) == []
        assert ingest.messages(conversation, 1, only=uuid4()) == []
        source = ingest.messages(conversation, 1, only=message)
        assert source is not None and source[0]["text"] == "Fixture"
        ingest.ingest(
            {
                "sourceUuid": sender,
                "dataMessage": {
                    "timestamp": 1760000000002,
                    "remoteDelete": {"timestamp": 1760000000002, "targetTimestamp": 1760000000001},
                },
            }
        )
        row = next(
            row for row in views.list_rows("today") if row["conversation_id"] == conversation
        )
        assert row["summary"] == "Source deleted" and row["source_ids"] == []
        assert [found["summary"] for found in views.find(ref)] == ["Source deleted"]
        assert row["source_revision"] != old_sources
        assert ingest.messages(conversation, 1, only=context) == []
        remaining = ingest.messages(conversation, 1, only=message)
        assert remaining is not None and remaining[0]["text"] == "Fixture"
        with psycopg.connect(url, row_factory=dict_row) as connection:
            with pytest.raises(InvalidTransition, match="sources changed"):
                ItemStore(url).apply_owner_action(
                    conversation,
                    ref,
                    Action.DONE,
                    transaction=connection,
                    expected_sources=old_sources,
                )
            assert connection.execute(
                "SELECT status FROM crm.items WHERE id = %s", (item,)
            ).fetchone() == {"status": "open"}
        assert ingest.disable(conversation)
        assert views.find(ref) == []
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


def test_today_shows_a_snoozed_item_again_from_its_wake_time() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    ingest = IngestStore(
        url,
        FieldProtector(secrets.token_bytes(32)),
        UUID("00000000-0000-4000-8000-000000000001"),
    )
    scope = ingest.enable(str(uuid4()), "direct", "Synthetic snoozes")
    try:
        with psycopg.connect(url) as connection:
            for summary, wait in (("Awake", "-1 minute"), ("Asleep", "1 hour")):
                connection.execute(
                    "INSERT INTO crm.items (kind, channel, conversation_id, summary, confidence, "
                    "status, snoozed_until) VALUES ('ask', 'signal', %s, %s, 0.9, 'snoozed', "
                    "now() + %s::interval)",
                    (scope, summary, wait),
                )
        rows = ItemViews(url).list_rows("today")
        assert [r["summary"] for r in rows if r["conversation_id"] == scope] == ["Awake"]
    finally:
        with psycopg.connect(url) as connection:
            connection.execute("DELETE FROM crm.items WHERE conversation_id = %s", (scope,))
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (scope,))


def test_browser_role_can_close_items_without_mutating_ingest_sources() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    ingest = IngestStore(
        url,
        FieldProtector(secrets.token_bytes(32)),
        UUID("00000000-0000-4000-8000-000000000001"),
    )
    scope = ingest.enable(str(uuid4()), "direct", "Synthetic CRM role")
    try:
        with psycopg.connect(url, row_factory=dict_row) as connection:
            # Keep the test role, view, and item in a single rolled-back fixture transaction.
            connection.execute("CREATE ROLE relance_crm_fixture NOLOGIN")
            connection.execute(
                "CREATE OR REPLACE VIEW core.compose_deployment AS SELECT '{}'::jsonb AS value"
            )
            for grant in GRANTS:
                if "relance_web" in grant:
                    browser_grant = grant.replace(
                        "relance_ingest, relance_web", "relance_crm_fixture"
                    ).replace("relance_web", "relance_crm_fixture")
                    connection.execute(browser_grant)
            row = connection.execute(
                "INSERT INTO crm.items (kind, channel, conversation_id, summary, confidence) "
                "VALUES ('ask', 'signal', %s, 'Synthetic fixture item', 0.9) "
                "RETURNING ref, updated_at",
                (scope,),
            ).fetchone()
            assert row is not None
            connection.execute("SET LOCAL ROLE relance_crm_fixture")
            assert connection.execute(
                "SELECT has_column_privilege('ingest.messages', 'body_enc', 'UPDATE') AS allowed"
            ).fetchone() == {"allowed": False}
            new = connection.execute(
                "UPDATE crm.items SET updated_at = updated_at + interval '1 second' "
                "WHERE ref = %s RETURNING updated_at",
                (row["ref"],),
            ).fetchone()
            assert new is not None
            with pytest.raises(InvalidTransition, match="changed since"):
                ItemStore(url).apply_owner_action(
                    scope,
                    row["ref"],
                    Action.DONE,
                    transaction=connection,
                    expected_updated_at=row["updated_at"],
                )
            # The role may clear "maybe done".
            connection.execute("RESET ROLE")
            flagged = connection.execute(
                "UPDATE crm.items SET maybe_done = true WHERE ref = %s RETURNING id", (row["ref"],)
            ).fetchone()
            assert flagged is not None
            connection.execute("SET LOCAL ROLE relance_crm_fixture")
            ItemStore(url).keep_open(
                scope,
                row["ref"],
                transaction=connection,
                expected_updated_at=new["updated_at"],
                expected_sources=source_revisions(connection, [flagged["id"]])[flagged["id"]],
            )
            new = connection.execute(
                "SELECT maybe_done, updated_at FROM crm.items WHERE ref = %s", (row["ref"],)
            ).fetchone()
            assert new is not None and not new["maybe_done"]
            state = ItemStore(url).apply_owner_action(
                scope,
                row["ref"],
                Action.DONE,
                transaction=connection,
                expected_updated_at=new["updated_at"],
            )
            assert state.status == "done"
            connection.rollback()
    finally:
        with psycopg.connect(url) as connection:
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (scope,))
