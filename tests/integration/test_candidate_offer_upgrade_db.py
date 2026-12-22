import os
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

import relance.db.migrate as migrate_module
from relance.db.migrate import migrate

MIGRATIONS = Path(migrate_module.__file__).with_name("migrations")


@pytest.fixture
def legacy_database() -> Iterator[str]:
    original = os.environ["DATABASE_URL"]
    database = f"relance_offers_{uuid4().hex}"
    with psycopg.connect(original, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        url = make_url(original).set(database=database).render_as_string(hide_password=False)
        try:
            yield url
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))


def upgrade_to(url: str, revision: str) -> None:
    engine = create_engine(make_url(url).set(drivername="postgresql+psycopg"))
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, revision)
    finally:
        engine.dispose()


def cite(connection: psycopg.Connection, candidate: UUID, message: UUID, quoted: int) -> None:
    connection.execute(
        "INSERT INTO knowledge.candidate_sources (candidate_id, message_id, source_version_set, "
        "source_edited_at, source_quote_author_key, source_quote_ts_ms) "
        "VALUES (%s, %s, true, NULL, 'synthetic-author', %s)",
        (candidate, message, quoted),
    )


def test_upgrade_backfills_only_offers_with_a_known_quote_revision(legacy_database: str) -> None:
    url = legacy_database
    upgrade_to(url, "0011")
    known, refreshed, message = uuid4(), uuid4(), uuid4()
    with psycopg.connect(url) as connection:
        for candidate in (known, refreshed):
            connection.execute(
                "INSERT INTO knowledge.candidates "
                "(id, kind, conversation_id, subject, body, confidence) "
                "VALUES (%s, 'decision', %s, 'Synthetic', 'Synthetic fixture', 0.9)",
                (candidate, uuid4()),
            )
        cite(connection, known, message, 10)
        # A refresh replaces citations, so a quote change at the same edit time leaves two
        # offers whose earlier quote is no longer known.
        cite(connection, refreshed, message, 10)
        connection.execute(
            "DELETE FROM knowledge.candidate_sources WHERE candidate_id = %s", (refreshed,)
        )
        cite(connection, refreshed, message, 20)
        assert connection.execute("SELECT count(*) FROM knowledge.candidate_offers").fetchone() == (
            3,
        )

    migrate(url)
    with psycopg.connect(url) as connection:
        rows = connection.execute(
            "SELECT candidate_id, quote_digest IS NULL, "
            "quote_digest = knowledge.quote_digest('synthetic-author', 10) "
            "FROM knowledge.candidate_offers ORDER BY candidate_id, quote_digest NULLS FIRST"
        ).fetchall()
        assert sorted(rows) == sorted(
            [(known, False, True), (refreshed, True, None), (refreshed, True, None)]
        )
