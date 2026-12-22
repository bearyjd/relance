import os
import secrets
from datetime import UTC, datetime
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import DictRow, dict_row

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.store import IngestStore
from relance.knowledge.candidates import (
    Action,
    CandidateNotFound,
    CandidateStore,
    Decision,
    InvalidDecision,
)
from relance.web.knowledge_views import KnowledgeViews

ROLE = "relance_knowledge_fixture"


def prove(
    connection: psycopg.Connection[DictRow], table: str, candidate: UUID, message: UUID
) -> None:
    connection.execute(
        sql.SQL(
            "INSERT INTO knowledge.{} (candidate_id, message_id, source_version_set, "
            "source_edited_at, source_quote_author_key, source_quote_ts_ms) "
            "SELECT %s, id, true, edited_at, quote_author_key, quote_ts_ms "
            "FROM ingest.messages WHERE id = %s"
        ).format(sql.Identifier(table)),
        (candidate, message),
    )


def test_browser_role_reviews_candidates_only_through_the_checked_decision() -> None:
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

    def say(offset: int, text: str) -> UUID:
        message = ingest.ingest(
            {"sourceUuid": sender, "dataMessage": {"timestamp": sent + offset, "message": text}}
        )
        assert message is not None
        return message

    source = say(0, "We decided to use the fixture")
    context, history = say(1, "Context fixture"), say(2, "Earlier fixture")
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
            # A broader grant from an earlier deployment is removed by the current grants.
            connection.execute(f"GRANT UPDATE (status) ON knowledge.candidates TO {ROLE}")
            connection.execute(f"GRANT INSERT ON knowledge.notes TO {ROLE}")
            for grant in GRANTS:
                if "relance_web" in grant and grant.startswith("REVOKE"):
                    connection.execute(grant.replace("relance_web", ROLE))
            created = connection.execute(
                "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, "
                "confidence, original_subject, original_body) VALUES "
                "('decision', %s, 'Fixture', 'Use the fixture', 0.9, 'Fixture', "
                "'Use the fixture') RETURNING id, ref",
                (scope,),
            ).fetchone()
            assert created is not None
            candidate, ref = created["id"], created["ref"]
            prove(connection, "candidate_sources", candidate, source)
            prove(connection, "candidate_dependencies", candidate, source)
            # An uncited dependency the model saw, and one left from an earlier window that is
            # kept without a revision for erasure only.
            prove(connection, "candidate_dependencies", candidate, context)
            connection.execute(
                "INSERT INTO knowledge.candidate_dependencies (candidate_id, message_id) "
                "VALUES (%s, %s)",
                (candidate, history),
            )
            orphan = connection.execute(
                "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, "
                "confidence, status) VALUES ('reference', %s, 'Orphan', 'No sources', 0.9, "
                "'approved') RETURNING id",
                (scope,),
            ).fetchone()
            assert orphan is not None
            connection.execute(
                "INSERT INTO knowledge.notes (candidate_id, conversation_id, origin, subject, "
                "body) VALUES (%s, %s, 'candidate', 'Unlinked note', 'No provenance')",
                (orphan["id"], scope),
            )

            def review() -> list[DictRow]:
                return views.render_review(connection, lambda rows, _overflow: rows)

            def notes() -> list[DictRow]:
                return views.render_notes(connection, lambda rows, _overflow: rows)

            def approve(revision: int = 1) -> Decision:
                return store.decide(
                    scope, ref, Action.APPROVE, expected_revision=revision, transaction=connection
                )

            def as_owner(statement: str, *params: object) -> None:
                connection.execute("RESET ROLE")
                connection.execute(statement, params)
                connection.execute(f"SET LOCAL ROLE {ROLE}")

            connection.execute(f"SET LOCAL ROLE {ROLE}")
            for table, privilege in (
                ("knowledge.notes", "INSERT"),
                ("knowledge.sink_deliveries", "INSERT"),
                ("knowledge.candidate_events", "INSERT"),
                ("knowledge.candidates", "INSERT"),
                ("knowledge.candidates", "UPDATE"),
            ):
                assert connection.execute(
                    "SELECT has_table_privilege(%s, %s) AS allowed", (table, privilege)
                ).fetchone() == {"allowed": False}
            assert connection.execute(
                "SELECT has_any_column_privilege('knowledge.candidates', 'UPDATE') AS allowed"
            ).fetchone() == {"allowed": False}
            assert notes() == []
            shown = review()
            assert [(row["ref"], row["current"], row["title"]) for row in shown] == [
                (ref, True, "Synthetic knowledge review")
            ]
            assert shown[0]["source_ids"] == [source]

            with connection.transaction(force_rollback=True):
                approved = approve()
                assert approved.status == "approved" and approved.note is not None
                assert [row["subject"] for row in notes()] == ["Fixture"]
                connection.execute("RESET ROLE")
                assert connection.execute(
                    "SELECT count(*) AS queued FROM knowledge.sink_deliveries "
                    "WHERE note_id = %s AND op = 'upsert'",
                    (approved.note,),
                ).fetchone() == {"queued": 1}
                connection.execute(f"SET LOCAL ROLE {ROLE}")
                with pytest.raises(InvalidDecision, match="changed since"):
                    approve()

            with connection.transaction(force_rollback=True):
                as_owner("UPDATE ingest.messages SET body_enc = NULL WHERE id = %s", context)
                assert review() == []
                with pytest.raises(InvalidDecision, match="unavailable sources"):
                    approve()

            with connection.transaction(force_rollback=True):
                as_owner(
                    "UPDATE ingest.messages SET edited_at = clock_timestamp() WHERE id = %s",
                    source,
                )
                assert [(row["current"], row["subject"], row["body"]) for row in review()] == [
                    (False, None, None)
                ]
                with pytest.raises(InvalidDecision, match="unavailable sources"):
                    approve()

            with connection.transaction(force_rollback=True):
                as_owner(
                    "UPDATE ingest.conversations SET knowledge_enabled = false WHERE id = %s",
                    scope,
                )
                assert review() == []
                with pytest.raises(CandidateNotFound):
                    approve()

            with connection.transaction(force_rollback=True):
                store.decide(scope, ref, Action.REJECT, expected_revision=1, transaction=connection)
                assert review() == []
                rejected = views.render_review(
                    connection, lambda rows, _overflow: rows, status="rejected"
                )
                assert [row["status"] for row in rejected] == ["rejected"]
                store.decide(scope, ref, Action.UNDO, expected_revision=2, transaction=connection)
                assert [row["status"] for row in review()] == ["pending"]
            connection.rollback()

        with psycopg.connect(url, row_factory=dict_row) as isolated:
            isolated.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            with pytest.raises(RuntimeError, match="read committed"):
                views.render_review(isolated, lambda rows, _overflow: rows)
            isolated.rollback()
            isolated.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            with pytest.raises(InvalidDecision, match="read committed"):
                store.decide(scope, 1, Action.APPROVE, expected_revision=1, transaction=isolated)
    finally:
        with psycopg.connect(url) as cleanup:
            cleanup.execute("DELETE FROM knowledge.candidates WHERE conversation_id = %s", (scope,))
            cleanup.execute("DELETE FROM ingest.events WHERE conversation_id = %s", (scope,))
            cleanup.execute("DELETE FROM ingest.conversations WHERE id = %s", (scope,))
