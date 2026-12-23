import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

import relance.db.migrate as migrate_module
from relance.db.migrate import migrate


@pytest.fixture
def earlier_database() -> Iterator[str]:
    original = os.environ["DATABASE_URL"]
    database = f"relance_quotes_{uuid4().hex}"
    with psycopg.connect(original, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        try:
            url = make_url(original).set(database=database)
            engine = create_engine(url.set(drivername="postgresql+psycopg"))
            config = Config()
            migrations = Path(migrate_module.__file__).with_name("migrations")
            config.set_main_option("script_location", str(migrations))
            with engine.begin() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, "0023")
            engine.dispose()
            yield url.render_as_string(hide_password=False)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))


def test_upgrade_marks_replies_that_already_lost_their_quote(earlier_database: str) -> None:
    conversation, reply, plain = uuid4(), uuid4(), uuid4()
    with psycopg.connect(earlier_database) as connection:
        connection.execute(
            "INSERT INTO ingest.conversations (id, channel, external_id, type, title) "
            "VALUES (%s, 'signal', 'synthetic', 'direct', 'Synthetic')",
            (conversation,),
        )
        for stamp, message in enumerate((reply, plain), start=1):
            connection.execute(
                "INSERT INTO ingest.messages (id, conversation_id, channel, from_me, author_key, "
                "sent_ts_ms, sent_at, kind, body_enc, writer_revision) "
                "VALUES (%s, %s, 'signal', true, 'me', %s, now(), 'text', 'synthetic', 4)",
                (message, conversation, stamp),
            )
        connection.execute(
            "INSERT INTO ingest.events (type, conversation_id, message_id) VALUES "
            "('message.quote_erased', %(scope)s, %(reply)s), "
            "('message.created', %(scope)s, %(plain)s)",
            {"scope": conversation, "reply": reply, "plain": plain},
        )

    migrate(earlier_database)
    with psycopg.connect(earlier_database) as connection:
        rows = connection.execute("SELECT id, quote_lost FROM ingest.messages").fetchall()
    assert dict(rows) == {reply: True, plain: False}
