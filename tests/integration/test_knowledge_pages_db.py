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
    CandidateText,
    Decision,
    InvalidDecision,
)
from relance.web import knowledge_views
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
    other_source, rejected_source = say(3, "Second fixture"), say(4, "Rejected fixture")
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

            def add_candidate(status: str, message: UUID) -> tuple[UUID, int]:
                connection.execute("RESET ROLE")
                added = connection.execute(
                    "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, "
                    "confidence, original_subject, original_body, status, decided_at) VALUES "
                    "('decision', %s, 'Fixture', 'Use the fixture', 0.9, 'Fixture', "
                    "'Use the fixture', %s, CASE WHEN %s = 'rejected' THEN now() END) "
                    "RETURNING id, ref",
                    (scope, status, status),
                ).fetchone()
                assert added is not None
                prove(connection, "candidate_sources", added["id"], message)
                prove(connection, "candidate_dependencies", added["id"], message)
                connection.execute(f"SET LOCAL ROLE {ROLE}")
                return added["id"], added["ref"]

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
                # Every decision waits for the redaction, including ones that keep no note.
                for action, text in (
                    (Action.APPROVE, None),
                    (Action.REJECT, None),
                    (Action.EDIT, CandidateText("Fixture", "Edited fixture")),
                ):
                    with pytest.raises(InvalidDecision, match="source has been deleted") as refused:
                        store.decide(
                            scope,
                            ref,
                            action,
                            expected_revision=1,
                            text=text,
                            transaction=connection,
                        )
                    assert refused.value.code == "deleted"

            with connection.transaction(force_rollback=True):
                store.decide(scope, ref, Action.REJECT, expected_revision=1, transaction=connection)
                as_owner("UPDATE ingest.messages SET body_enc = NULL WHERE id = %s", history)
                with pytest.raises(InvalidDecision, match="source has been deleted"):
                    store.decide(
                        scope, ref, Action.UNDO, expected_revision=2, transaction=connection
                    )
                connection.execute("RESET ROLE")
                assert connection.execute(
                    "SELECT status, revision, (SELECT count(*) FROM knowledge.candidate_events "
                    "WHERE candidate_id = %s) AS events FROM knowledge.candidates WHERE id = %s",
                    (candidate, candidate),
                ).fetchone() == {"status": "rejected", "revision": 2, "events": 1}
                connection.execute(f"SET LOCAL ROLE {ROLE}")

            with connection.transaction(force_rollback=True):
                as_owner(
                    "UPDATE ingest.messages SET edited_at = clock_timestamp() WHERE id = %s",
                    source,
                )
                assert [(row["current"], row["subject"], row["body"]) for row in review()] == [
                    (False, None, None)
                ]
                with pytest.raises(InvalidDecision, match="unavailable sources") as refused:
                    approve()
                assert refused.value.code == "sources"

            with connection.transaction(force_rollback=True):
                add_candidate("rejected", rejected_source)
                with pytest.raises(InvalidDecision, match="rejected") as refused:
                    approve()
                assert refused.value.code == "rejected_match"
                with connection.transaction(force_rollback=True):
                    # The candidate's own edited source is reported before the rejection.
                    as_owner(
                        "UPDATE ingest.messages SET edited_at = clock_timestamp() WHERE id = %s",
                        source,
                    )
                    with pytest.raises(InvalidDecision) as refused:
                        approve()
                    assert refused.value.code == "sources"
                # Once the rejection's own source is erased it no longer blocks the match.
                as_owner(
                    "UPDATE ingest.messages SET body_enc = NULL WHERE id = %s", rejected_source
                )
                assert approve().status == "approved"

            with connection.transaction(force_rollback=True), pytest.MonkeyPatch.context() as patch:
                patch.setattr(knowledge_views, "LIMIT", 1)
                _, second = add_candidate("pending", other_source)
                first_page = views.render_review(connection, lambda rows, more: (rows, more))
                assert [row["ref"] for row in first_page[0]] == [ref] and first_page[1]
                last = first_page[0][-1]
                next_page = views.render_review(
                    connection, lambda rows, more: (rows, more), after=(last["created_us"], ref)
                )
                assert [row["ref"] for row in next_page[0]] == [second] and not next_page[1]
                final = next_page[0][-1]
                assert (
                    views.render_review(
                        connection, lambda rows, _more: rows, after=(final["created_us"], second)
                    )
                    == []
                )
                # Cursors compare exact integers, so the largest accepted key is just past the end.
                limit = 2**63 - 1
                assert (
                    views.render_review(connection, lambda rows, _: rows, after=(limit, limit))
                    == []
                )
                approve()
                as_owner(
                    "INSERT INTO knowledge.notes (origin, subject, body) "
                    "VALUES ('web', 'Manual', 'Synthetic manual note')"
                )
                newest, more = views.render_notes(connection, lambda rows, more: (rows, more))
                assert len(newest) == 1 and more
                older, more = views.render_notes(
                    connection,
                    lambda rows, more: (rows, more),
                    after=(newest[0]["created_us"], newest[0]["id"]),
                )
                assert len(older) == 1 and not more
                assert {newest[0]["subject"], older[0]["subject"]} == {"Fixture", "Manual"}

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
