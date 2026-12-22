import os
import secrets
from datetime import UTC, datetime
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.store import IngestStore
from relance.knowledge.candidates import (
    Action,
    CandidateNotFound,
    CandidateStore,
    InvalidDecision,
)
from relance.web.knowledge_views import KnowledgeViews

ROLE = "relance_knowledge_fixture"


def test_browser_role_reviews_candidates_and_cannot_queue_unchecked_notes() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    ingest = IngestStore(
        url,
        FieldProtector(secrets.token_bytes(32)),
        UUID("00000000-0000-4000-8000-000000000001"),
    )
    sender = str(uuid4())
    scope = ingest.enable(sender, "direct", "Synthetic knowledge review", knowledge=True)
    sent = int(datetime.now(UTC).timestamp() * 1000) - 10_000
    source = ingest.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {"timestamp": sent, "message": "We decided to use the fixture"},
        }
    )
    assert source is not None
    views, store = KnowledgeViews(), CandidateStore(url)
    try:
        with psycopg.connect(url, row_factory=dict_row) as connection:
            connection.execute(f"CREATE ROLE {ROLE} NOLOGIN")
            connection.execute(
                "CREATE OR REPLACE VIEW core.compose_deployment AS SELECT '{}'::jsonb AS value"
            )
            for grant in GRANTS:
                if "relance_web" in grant:
                    connection.execute(
                        grant.replace("relance_ingest, relance_web", ROLE).replace(
                            "relance_web", ROLE
                        )
                    )
            created = connection.execute(
                "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, "
                "confidence, original_subject, original_body) VALUES "
                "('decision', %s, 'Fixture', 'Use the fixture', 0.9, 'Fixture', "
                "'Use the fixture') RETURNING id, ref",
                (scope,),
            ).fetchone()
            assert created is not None
            for table in ("candidate_sources", "candidate_dependencies"):
                connection.execute(
                    f"INSERT INTO knowledge.{table} (candidate_id, message_id, "  # noqa: S608
                    "source_version_set, source_edited_at, source_quote_author_key, "
                    "source_quote_ts_ms) SELECT %s, id, true, edited_at, quote_author_key, "
                    "quote_ts_ms FROM ingest.messages WHERE id = %s",
                    (created["id"], source),
                )
            ref = created["ref"]

            def review() -> list[dict[str, object]]:
                return views.render_review(connection, lambda rows, _overflow: rows)

            connection.execute(f"SET LOCAL ROLE {ROLE}")
            for table in ("knowledge.notes", "knowledge.sink_deliveries"):
                assert connection.execute(
                    "SELECT has_table_privilege(%s, 'INSERT') AS allowed", (table,)
                ).fetchone() == {"allowed": False}
            for column in ("source_redacted", "conversation_id", "original_body"):
                assert connection.execute(
                    "SELECT has_column_privilege('knowledge.candidates', %s, 'UPDATE') AS allowed",
                    (column,),
                ).fetchone() == {"allowed": False}
            shown = review()
            assert [(row["ref"], row["current"], row["title"]) for row in shown] == [
                (ref, True, "Synthetic knowledge review")
            ]
            assert shown[0]["source_ids"] == [source]

            with connection.transaction(force_rollback=True):
                approved = store.decide(
                    scope, ref, Action.APPROVE, expected_revision=1, transaction=connection
                )
                assert approved.status == "approved" and approved.note is not None
                notes = views.render_notes(connection, lambda rows, _overflow: rows)
                assert [row["subject"] for row in notes] == ["Fixture"]
                assert connection.execute(
                    "SELECT note_id, refusal FROM knowledge.web_record_approval(%s)",
                    (created["id"],),
                ).fetchone() == {"note_id": None, "refusal": "The candidate already has a note"}

            with connection.transaction(force_rollback=True):
                connection.execute("RESET ROLE")
                connection.execute(
                    "UPDATE ingest.messages SET body_enc = NULL WHERE id = %s", (source,)
                )
                connection.execute(f"SET LOCAL ROLE {ROLE}")
                assert review() == []
                connection.execute(
                    "UPDATE knowledge.candidates SET status = 'approved' WHERE id = %s",
                    (created["id"],),
                )
                assert connection.execute(
                    "SELECT note_id, refusal FROM knowledge.web_record_approval(%s)",
                    (created["id"],),
                ).fetchone() == {
                    "note_id": None,
                    "refusal": "The candidate has unavailable sources",
                }

            with connection.transaction(force_rollback=True):
                connection.execute("RESET ROLE")
                connection.execute(
                    "UPDATE ingest.messages SET edited_at = clock_timestamp() WHERE id = %s",
                    (source,),
                )
                connection.execute(f"SET LOCAL ROLE {ROLE}")
                assert [row["current"] for row in review()] == [False]
                with pytest.raises(InvalidDecision, match="unavailable sources"):
                    store.decide(
                        scope, ref, Action.APPROVE, expected_revision=1, transaction=connection
                    )

            with connection.transaction(force_rollback=True):
                connection.execute("RESET ROLE")
                connection.execute(
                    "UPDATE ingest.conversations SET knowledge_enabled = false WHERE id = %s",
                    (scope,),
                )
                connection.execute(f"SET LOCAL ROLE {ROLE}")
                assert review() == []
                with pytest.raises(CandidateNotFound):
                    store.decide(
                        scope, ref, Action.APPROVE, expected_revision=1, transaction=connection
                    )

            with connection.transaction(force_rollback=True):
                store.decide(scope, ref, Action.REJECT, expected_revision=1, transaction=connection)
                assert [row["status"] for row in review()] == ["rejected"]
                store.decide(scope, ref, Action.UNDO, expected_revision=2, transaction=connection)
                assert [row["status"] for row in review()] == ["pending"]
            connection.rollback()
    finally:
        with psycopg.connect(url) as cleanup:
            cleanup.execute("DELETE FROM knowledge.candidates WHERE conversation_id = %s", (scope,))
            cleanup.execute("DELETE FROM ingest.events WHERE conversation_id = %s", (scope,))
            cleanup.execute("DELETE FROM ingest.conversations WHERE id = %s", (scope,))
