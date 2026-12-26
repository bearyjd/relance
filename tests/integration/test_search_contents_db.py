import os
import secrets
from time import monotonic
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import DictRow, dict_row

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.store import IngestStore
from relance.web import search as search_module
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.search import (
    MAX_SEARCH_BODY_BYTES,
    Matches,
    SearchStore,
    SearchTimedOut,
    SearchUnavailable,
)


def test_search_scopes_body_decryption_and_excludes_disabled_derivatives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    protector = FieldProtector(secrets.token_bytes(32))
    ingest = IngestStore(url, protector, UUID("00000000-0000-4000-8000-000000000001"))
    active_sender, disabled = str(uuid4()), str(uuid4())
    first = ingest.enable(active_sender, "direct", "Synthetic visible", knowledge=True)
    second = ingest.enable(disabled, "direct", "Synthetic disabled", knowledge=True)
    active_id = ingest.ingest(
        {
            "sourceUuid": active_sender,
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
    context = ingest.ingest(
        {
            "sourceUuid": active_sender,
            "dataMessage": {"timestamp": 1760000000001, "message": "Hidden when deleted"},
        }
    )
    assert active_id is not None and hidden_id is not None and context is not None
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
        connection.execute(
            "INSERT INTO crm.item_dependencies (item_id, message_id) "
            "SELECT id, %s FROM crm.items WHERE conversation_id = %s",
            (context, first),
        )
        candidate = uuid4()
        connection.execute(
            "INSERT INTO knowledge.candidates "
            "(id, kind, conversation_id, subject, body, confidence, status) "
            "VALUES (%s, 'decision', %s, 'Fixture', 'Derived fixture needle', 0.9, 'approved')",
            (candidate, first),
        )
        connection.execute(
            "INSERT INTO knowledge.candidate_dependencies VALUES (%s, %s)", (candidate, context)
        )
        connection.execute(
            "INSERT INTO knowledge.notes (candidate_id, conversation_id, origin, subject, body) "
            "VALUES (%s, %s, 'candidate', 'Derived note', 'Derived fixture needle')",
            (candidate, first),
        )
        orphan = uuid4()
        connection.execute(
            "INSERT INTO knowledge.candidates "
            "(id, kind, conversation_id, subject, body, confidence, status) "
            "VALUES (%s, 'decision', %s, 'Orphan', 'Unlinked fixture needle', 0.9, 'approved')",
            (orphan, first),
        )
        connection.execute(
            "INSERT INTO knowledge.notes (candidate_id, conversation_id, origin, subject, body) "
            "VALUES (%s, %s, 'candidate', 'Unlinked note', 'Unlinked fixture needle')",
            (orphan, first),
        )
    large = ingest.ingest(
        {
            "sourceUuid": active_sender,
            "dataMessage": {
                "timestamp": 1760000000005,
                "message": "Fixture needle " + "a" * MAX_SEARCH_BODY_BYTES,
            },
        }
    )
    assert large is not None
    search = SearchStore(url, protector)
    try:
        assert ingest.disable(second)
        general = search.render("fixture needle", None, lambda matches, _: matches)
        assert general.messages == []
        assert [row["conversation_id"] for row in general.items] == [first]
        assert [row["conversation_id"] for row in general.notes] == [first, first]

        def check_locked_response(matches: Matches, choices: list[DictRow]) -> Matches:
            assert [row["id"] for row in choices] == [first]
            with psycopg.connect(url) as write, pytest.raises(psycopg.errors.LockNotAvailable):
                write.execute(
                    "SELECT id FROM ingest.conversations WHERE id = %s FOR UPDATE NOWAIT", (first,)
                )
            return matches

        with monkeypatch.context() as local:
            body = search._body

            def bounded_decryption(row: DictRow) -> str:
                assert row["id"] != large
                return body(row)

            local.setattr(search, "_body", bounded_decryption)
            scoped = search.render("FIXTURE NEEDLE", first, check_locked_response)
        assert [row["id"] for row in scoped.messages] == [active_id]
        assert scoped.scan_limited
        assert "Fixture needle" in scoped.messages[0]["excerpt"]
        with psycopg.connect(url, row_factory=dict_row) as role_connection:
            role_connection.execute("CREATE ROLE relance_search_fixture NOLOGIN")
            role_connection.execute(
                "CREATE OR REPLACE VIEW core.compose_deployment AS SELECT '{}'::jsonb AS value"
            )
            for grant in GRANTS:
                if "relance_web" in grant:
                    role_connection.execute(
                        grant.replace(
                            "relance_ingest, relance_web", "relance_search_fixture"
                        ).replace("relance_web", "relance_search_fixture")
                    )
            role_connection.execute("SET LOCAL ROLE relance_search_fixture")
            restricted, _ = search._find(role_connection, "fixture needle", first, monotonic() + 4)
            assert [row["id"] for row in restricted.messages] == [active_id]
            role_connection.rollback()
        with monkeypatch.context() as local:
            local.setattr(search_module, "SEARCH_SECONDS", 0.25)
            opened: list[psycopg.Connection[DictRow]] = []

            def slow_read(
                tx: psycopg.Connection[DictRow], *_args: object
            ) -> tuple[Matches, list[DictRow]]:
                opened.append(tx)
                start = monotonic()
                try:
                    tx.execute("SELECT pg_sleep(2)")
                except SearchTimedOut:
                    assert tx.closed and monotonic() - start < 1.5
                    raise
                raise AssertionError("The wait deadline did not interrupt the read")

            local.setattr(search, "_find", slow_read)
            for _ in range(search_module.MAX_CONCURRENT_SEARCHES + 1):
                with pytest.raises(SearchTimedOut):
                    search.render("fixture needle", first, lambda matches, _: matches)
            assert len(opened) == search_module.MAX_CONCURRENT_SEARCHES + 1
            assert all(tx.closed for tx in opened)
        original = search._derived

        def erase_during_search(
            connection: psycopg.Connection[DictRow],
            term: str,
            conversation: UUID | None,
            deadline: float,
            *,
            item_ids: list[UUID] | None = None,
            note_ids: list[UUID] | None = None,
            visible: list[UUID] | None = None,
        ) -> tuple[list[DictRow], list[DictRow]]:
            result = original(
                connection,
                term,
                conversation,
                deadline,
                item_ids=item_ids,
                note_ids=note_ids,
                visible=visible,
            )
            if item_ids is None:
                monkeypatch.undo()
                ingest.ingest(
                    {
                        "sourceUuid": active_sender,
                        "dataMessage": {
                            "timestamp": 1760000000002,
                            "remoteDelete": {
                                "timestamp": 1760000000002,
                                "targetTimestamp": 1760000000001,
                            },
                        },
                    }
                )
            return result

        monkeypatch.setattr(search, "_derived", erase_during_search)
        interrupted = search.render("fixture needle", None, lambda matches, _: matches)
        assert interrupted.items == [] and [row["subject"] for row in interrupted.notes] == ["Note"]
        after = search.render("fixture needle", first, lambda matches, _: matches)
        assert after.items == []
        assert [row["subject"] for row in after.notes] == ["Note"]
        assert [row["id"] for row in after.messages] == [active_id]
        with psycopg.connect(url) as change:
            change.execute("UPDATE ingest.messages SET body_enc = NULL WHERE id = %s", (large,))
        collect_ids = search._message_ids

        with monkeypatch.context() as local:
            oversized = protector.protect(
                "message", active_id, "Fixture needle " + "a" * MAX_SEARCH_BODY_BYTES
            )

            def enlarge_selected_message(
                tx: psycopg.Connection[DictRow], scope: UUID, term: str, deadline: float
            ) -> tuple[list[UUID], bool]:
                ids, limited = collect_ids(tx, scope, term, deadline)
                assert active_id in ids and not limited
                with psycopg.connect(url) as change:
                    change.execute(
                        "SELECT id FROM ingest.conversations WHERE id = %s FOR UPDATE",
                        (scope,),
                    )
                    original = change.execute(
                        "SELECT body_enc FROM ingest.messages WHERE id = %s", (active_id,)
                    ).fetchone()
                    assert original is not None
                    original_body.append(original[0])
                    change.execute(
                        "UPDATE ingest.messages SET body_enc = %s WHERE id = %s",
                        (oversized, active_id),
                    )
                return ids, limited

            original_body: list[bytes] = []
            local.setattr(search, "_message_ids", enlarge_selected_message)
            enlarged = search.render("fixture needle", first, lambda matches, _: matches)
            assert enlarged.messages == [] and enlarged.scan_limited
            with psycopg.connect(url) as change:
                change.execute(
                    "UPDATE ingest.messages SET body_enc = %s WHERE id = %s",
                    (original_body[0], active_id),
                )

        def erase_selected_message(
            tx: psycopg.Connection[DictRow], scope: UUID, term: str, deadline: float
        ) -> tuple[list[UUID], bool]:
            ids, limited = collect_ids(tx, scope, term, deadline)
            assert active_id in ids
            ingest.ingest(
                {
                    "sourceUuid": active_sender,
                    "dataMessage": {
                        "timestamp": 1760000000003,
                        "remoteDelete": {
                            "timestamp": 1760000000003,
                            "targetTimestamp": 1760000000000,
                        },
                    },
                }
            )
            return ids, limited

        monkeypatch.setattr(search, "_message_ids", erase_selected_message)
        sessions = MagicMock(spec=Sessions)
        sessions.active.return_value = True
        sessions.csrf.return_value = "synthetic"
        app = create_app(ingest, sessions, MagicMock(), ["relance.example.test"], search=search)
        with TestClient(app, base_url="https://relance.example.test") as browser:
            browser.cookies.set(SESSION, secrets.token_urlsafe(32), domain="relance.example.test")
            response = browser.post(
                "/search",
                data={"csrf": "synthetic", "term": "Fixture needle", "conversation": str(first)},
            )
            assert response.status_code == 200
            assert str(active_id) not in response.text
            assert "Earlier" not in response.text
        monkeypatch.undo()
        # Disable after one real batch, with the cursor and outer transaction still open.
        # Its savepoint lock must already have been released, and the next batch must
        # see the committed revocation before it can decrypt another body.
        pending = ingest.ingest(
            {
                "sourceUuid": active_sender,
                "dataMessage": {"timestamp": 1760000000006, "message": "Fixture needle"},
            }
        )
        assert pending is not None
        followup = ingest.ingest(
            {
                "sourceUuid": active_sender,
                "dataMessage": {"timestamp": 1760000000007, "message": "Fixture needle again"},
            }
        )
        assert followup is not None
        take_batch = search._message_batch

        read_batches: list[list[UUID]] = []

        def disable_between_batches(
            tx: psycopg.Connection[DictRow],
            scope: UUID,
            ids: list[UUID],
            term: str,
            deadline: float,
        ) -> tuple[list[UUID], bool]:
            read_batches.append(ids)
            if len(read_batches) == 1:
                assert ids == [followup]
                result = take_batch(tx, scope, ids, term, deadline)
                assert result[0] == [followup]
                assert ingest.disable(first)
                never_decrypt = MagicMock(
                    side_effect=AssertionError("Disabled bodies were decrypted")
                )
                monkeypatch.setattr(search, "_body", never_decrypt)
                return result
            assert ids == [pending]
            with pytest.raises(SearchUnavailable):
                take_batch(tx, scope, ids, term, deadline)
            raise SearchUnavailable

        monkeypatch.setattr(search_module, "MESSAGE_BATCH", 1)
        monkeypatch.setattr(search, "_message_batch", disable_between_batches)
        with pytest.raises(SearchUnavailable):
            search.render("fixture needle", first, lambda matches, _: matches)
        assert read_batches == [[followup], [pending]]
        with pytest.raises(SearchUnavailable):
            search.render("fixture needle", second, lambda matches, _: matches)
    finally:
        with psycopg.connect(url) as connection:
            scopes = [first, second]
            connection.execute(
                "DELETE FROM knowledge.notes WHERE conversation_id = ANY(%s)", (scopes,)
            )
            connection.execute("DELETE FROM crm.items WHERE conversation_id = ANY(%s)", (scopes,))
            connection.execute(
                "DELETE FROM knowledge.candidates WHERE conversation_id = ANY(%s)", (scopes,)
            )
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = ANY(%s)", (scopes,)
            )
            connection.execute("DELETE FROM ingest.conversations WHERE id = ANY(%s)", (scopes,))
