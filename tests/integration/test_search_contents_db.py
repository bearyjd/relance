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
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.search import MAX_SEARCH_BODY_BYTES, Matches, SearchStore, SearchUnavailable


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
        collect_ids = search._message_ids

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
        # Insert another matching synthetic message and disable the conversation after
        # the cursor captures its ID. No decrypt may occur after disable commits.
        pending = ingest.ingest(
            {
                "sourceUuid": active_sender,
                "dataMessage": {"timestamp": 1760000000004, "message": "Fixture needle"},
            }
        )
        assert pending is not None
        take_batch = search._message_batch

        def disable_before_batch(
            tx: psycopg.Connection[DictRow],
            scope: UUID,
            ids: list[UUID],
            term: str,
            deadline: float,
        ) -> tuple[list[UUID], bool]:
            assert pending in ids
            assert ingest.disable(first)
            return take_batch(tx, scope, ids, term, deadline)

        never_decrypt = MagicMock(side_effect=AssertionError("Disabled bodies were decrypted"))
        monkeypatch.setattr(search, "_body", never_decrypt)
        monkeypatch.setattr(search, "_message_batch", disable_before_batch)
        with pytest.raises(SearchUnavailable):
            search.render("fixture needle", first, lambda matches, _: matches)
        never_decrypt.assert_not_called()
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
