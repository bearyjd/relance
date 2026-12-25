import html
import os
import re
import secrets
from datetime import UTC, datetime, timedelta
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
from relance.extraction.redactions import DerivedRedactions, SourceEvent
from relance.ingest.retention import expire_bodies
from relance.ingest.store import IngestStore
from relance.knowledge.candidates import Action, CandidateStore
from relance.web import search as search_module
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.knowledge_views import KnowledgeViews
from relance.web.search import MAX_TERM, Matches, SearchStore

ROLE = "relance_candidate_search_fixture"


def test_search_finds_only_pending_candidates_the_review_page_shows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    protector = FieldProtector(secrets.token_bytes(32))
    ingest = IngestStore(url, protector, UUID("00000000-0000-4000-8000-000000000001"))
    search = SearchStore(url, protector)
    store = CandidateStore(url)
    senders: dict[UUID, str] = {}
    conversations: list[UUID] = []
    sent = int(datetime.now(UTC).timestamp() * 1000) - 60_000

    def conversation(title: str) -> UUID:
        sender = str(uuid4())
        scope = ingest.enable(sender, "direct", title, knowledge=True)
        senders[scope] = sender
        conversations.append(scope)
        return scope

    main = conversation("Synthetic main")
    consent, disabled = conversation("Synthetic consent"), conversation("Synthetic disabled")
    retention, purged = conversation("Synthetic retention"), conversation("Synthetic purged")
    offsets: dict[str, int] = {}
    sources: dict[str, UUID] = {}
    keys: dict[str, tuple[UUID, int]] = {}

    def envelope(scope: UUID, **payload: object) -> None:
        ingest.ingest({"sourceUuid": senders[scope], **payload})

    def add(name: str, scope: UUID = main, *, cited: bool = True, body: str = "") -> None:
        offsets[name] = sent + len(offsets) * 10
        message = ingest.ingest(
            {
                "sourceUuid": senders[scope],
                "dataMessage": {"timestamp": offsets[name], "message": f"Source of {name}"},
            }
        )
        assert message is not None
        sources[name] = message
        with psycopg.connect(url) as connection:
            row = connection.execute(
                "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, "
                "confidence) VALUES ('decision', %s, %s, %s, 0.9) RETURNING id, ref",
                (scope, name, body or f"A pelican decision about {name}"),
            ).fetchone()
            assert row is not None
            keys[name] = row[0], row[1]
            for table in ("candidate_sources", "candidate_dependencies"):
                if table == "candidate_sources" and not cited:
                    continue
                connection.execute(
                    f"INSERT INTO knowledge.{table} (candidate_id, message_id, "  # noqa: S608
                    "source_version_set) VALUES (%s, %s, true)",
                    (row[0], message),
                )

    def sql(statement: str, *params: object) -> None:
        with psycopg.connect(url) as connection:
            connection.execute(statement, params)

    def status(name: str) -> str | None:
        with psycopg.connect(url) as connection:
            row = connection.execute(
                "SELECT status FROM knowledge.candidates WHERE id = %s", (keys[name][0],)
            ).fetchone()
        return None if row is None else row[0]

    def found(term: str = "pelican", scope: UUID | None = None) -> set[str]:
        """Search with no more than the web role's rights."""
        with psycopg.connect(url, row_factory=dict_row) as connection:
            connection.execute(f"SET LOCAL ROLE {ROLE}")
            matches, _ = search._find(connection, term, scope, monotonic() + 4)
            connection.rollback()
        return {row["subject"] for row in matches.candidates}

    try:
        with psycopg.connect(url) as connection:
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
        hidden = (
            "approved",
            "rejected",
            "idle",
            "expired",
            "edited",
            "deleted",
            "redacted",
            "retracted",
            "lapsed",
            "withdrawn",
            "uncited",
        )
        for name in ("kept", *hidden):
            add(name, cited=name != "uncited")
        for name, scope in (("consent", consent), ("disabled", disabled)):
            add(name, scope)
        add("aged", retention)
        add("purged", purged)
        everything = {"kept", "consent", "disabled", "aged", "purged", *hidden} - {"uncited"}
        # Every other candidate is found before something hides it.
        assert found() == everything
        assert found("PELICAN decision idle") == {"idle"}
        assert found(scope=consent) == {"consent"}
        assert found("flamingo") == set()

        for name, action in (("approved", Action.APPROVE), ("rejected", Action.REJECT)):
            store.decide(main, keys[name][1], action, expected_revision=1)
        sql(
            "UPDATE knowledge.candidates SET updated_at = now() - interval '31 days' "
            "WHERE id = ANY(%s)",
            [keys["idle"][0], keys["expired"][0]],
        )
        # Idle candidates are hidden before the worker expires them, and afterwards.
        assert status("idle") == "pending" and not found() & {"idle", "expired"}
        assert store.expire() == 2 and status("expired") == "expired"
        envelope(
            main,
            editMessage={
                "targetSentTimestamp": offsets["edited"],
                "dataMessage": {"timestamp": offsets["edited"] + 1, "message": "Changed"},
            },
        )
        envelope(
            main,
            dataMessage={
                "timestamp": offsets["deleted"] + 1,
                "remoteDelete": {"targetTimestamp": offsets["deleted"]},
            },
        )
        # A delete for everyone, then the worker's redaction, which retracts the candidate.
        envelope(
            main,
            dataMessage={
                "timestamp": offsets["retracted"] + 1,
                "remoteDelete": {"targetTimestamp": offsets["retracted"]},
            },
        )
        DerivedRedactions(url).apply(SourceEvent("message.erased", main, sources["retracted"]))
        assert status("retracted") == "retracted"
        # Fresh rows with intact sources, so that only the status filter can hide them.
        for name, final in (("lapsed", "expired"), ("withdrawn", "retracted")):
            sql("UPDATE knowledge.candidates SET status = %s WHERE id = %s", final, keys[name][0])
            assert status(name) == final and name not in found()
        sql(
            "UPDATE knowledge.candidates SET source_redacted = true WHERE id = %s",
            keys["redacted"][0],
        )
        assert ingest.set_knowledge(consent, False)
        assert ingest.disable(disabled)
        sql("UPDATE ingest.conversations SET retention_days = 1 WHERE id = %s", retention)
        sql(
            "UPDATE ingest.messages SET stored_at = now() - interval '2 days' WHERE id = %s",
            sources["aged"],
        )
        assert expire_bodies(url, days=90, now=datetime.now(UTC)) == 1
        # A source that only reached its retention age hides nothing, as on the review page.
        assert found() == {"kept", "aged", "purged"}
        assert found(scope=consent) == set()

        # The review page agrees: it shows the text of exactly these candidates.
        def reviewed() -> set[str]:
            with psycopg.connect(url, row_factory=dict_row) as connection:
                rows = KnowledgeViews().render_review(connection, lambda rows, _: rows)
            return {row["subject"] for row in rows if row["current"]}

        assert reviewed() == {"kept", "aged", "purged"}

        with psycopg.connect(url) as connection:
            seen = connection.execute(
                "SELECT seen FROM core.web_purge_scope('conversation', %s)", (purged,)
            ).fetchone()
            assert seen is not None
            assert connection.execute(
                "SELECT core.web_request_purge('conversation', %s, %s)", (purged, seen[0])
            ).fetchone() == ("accepted",)
        assert found() == {"kept", "aged"}
        with psycopg.connect(url) as connection:
            while connection.execute("SELECT core.advance_purge(100)").fetchone() == (True,):
                connection.commit()
        assert status("purged") is None and found() == {"kept", "aged"}

        # Hostile text is only ever a parameter, and a term at the length limit still runs.
        both = {"kept", "aged"}
        for term, expected in (
            ("pelican'; DROP TABLE knowledge.candidates; --", set()),
            ("pelican | !flamingo & (:*)", set()),
            ("pelican & !| (:*) <->", both),
            ("%_%_%_\\", set()),
            ("'' \"\" <-> ::tsquery", set()),
            (("pelican " * 40)[:MAX_TERM].strip(), None),
            ("x" * MAX_TERM, set()),
        ):
            matches = search.render(term, None, lambda matches, _: matches)
            if expected is not None:
                assert {row["subject"] for row in matches.candidates} == expected, term
                assert found(term) == expected, term
        assert status("kept") == "pending"
        for term in ("x" * (MAX_TERM + 1), "pelican\x00"):
            with pytest.raises(ValueError, match="characters"):
                search.render(term, None, lambda matches, _: matches)

        # Results are capped like the other kinds, newest change first.
        add("newer", body="A pelican <script>alert(1)</script>")
        with monkeypatch.context() as local:
            local.setattr(search_module, "MAX_RESULTS", 1)
            assert found() == {"newer"}

        sessions = MagicMock(spec=Sessions)
        token = secrets.token_urlsafe(32)
        sessions.active.side_effect = lambda value: value == token
        sessions.csrf.return_value = "fixture"
        sessions.authorized_read.side_effect = lambda _token, read: read_with(read)

        def read_with(read: object) -> object:
            with psycopg.connect(url, row_factory=dict_row) as connection:
                return read(connection)  # type: ignore[operator]

        app = create_app(
            ingest,
            sessions,
            MagicMock(),
            ["relance.example.test"],
            search=search,
            knowledge_views=KnowledgeViews(),
        )
        with TestClient(app, base_url="https://relance.example.test") as web:
            web.cookies.set(SESSION, token, domain="relance.example.test")
            form = {"csrf": "fixture", "term": "pelican", "conversation": ""}
            page = web.post("/search", data=form)
            assert page.status_code == 200 and "Pending candidates" in page.text
            assert "<script>" not in page.text and "&lt;script&gt;" in page.text
            assert page.url.query == b""
            assert "No matches" not in page.text
            long = {**form, "term": "pelican" * 5000}
            assert web.post("/search", data=long).status_code in (413, 422)
            # Each review link opens the review page at that candidate.
            links = re.findall(r'href="(/knowledge\?after=[^"]+)"', page.text)
            assert len(links) == 3
            for link, name in zip(links, ("newer", "aged", "kept"), strict=True):
                review = web.get(html.unescape(link))
                first = re.search(r"<h2>(?:<[^>]*>[^<]*</[^>]*>)?\s*(\w+)</h2>", review.text)
                assert first is not None and first[1] == name

        # An erasure between the scan and the final read removes the candidate.
        original = SearchStore._candidates

        def erase_after_first_read(
            connection: psycopg.Connection[DictRow],
            term: str,
            scope: UUID | None,
            deadline: float,
            **limits: list[UUID] | None,
        ) -> list[DictRow]:
            result = original(connection, term, scope, deadline, **limits)
            if limits.get("ids") is None:
                assert len(result) == 3
                envelope(
                    main,
                    dataMessage={
                        "timestamp": offsets["kept"] + 1,
                        "remoteDelete": {"targetTimestamp": offsets["kept"]},
                    },
                )
            return result

        with monkeypatch.context() as local:
            local.setattr(search, "_candidates", erase_after_first_read)
            last: Matches = search.render("pelican", None, lambda matches, _: matches)
        assert [row["subject"] for row in last.candidates] == ["newer", "aged"]

        # A candidate idle for almost the whole period is still found.
        sql(
            "UPDATE knowledge.candidates SET updated_at = now() - %s WHERE id = %s",
            timedelta(days=29, hours=23),
            keys["newer"][0],
        )
        assert found() == {"newer", "aged"}
    finally:
        with psycopg.connect(url) as cleanup:
            cleanup.execute(
                "DELETE FROM knowledge.notes WHERE conversation_id = ANY(%s)", (conversations,)
            )
            cleanup.execute(
                "DELETE FROM knowledge.sink_deliveries entry WHERE NOT EXISTS "
                "(SELECT 1 FROM knowledge.notes note WHERE note.id = entry.note_id)"
            )
            cleanup.execute(
                "DELETE FROM knowledge.candidates WHERE conversation_id = ANY(%s)",
                (conversations,),
            )
            cleanup.execute(
                "DELETE FROM ingest.events WHERE conversation_id = ANY(%s)", (conversations,)
            )
            cleanup.execute(
                "DELETE FROM ingest.conversations WHERE id = ANY(%s) AND NOT purging",
                (conversations,),
            )
