"""Revision 0039 applied to a database at 0038 that already holds people."""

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
    database = f"relance_follow_upgrade_{uuid4().hex}"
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
                command.upgrade(config, "0038")
            engine.dispose()
            yield url.render_as_string(hide_password=False)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))


def test_upgrade_lists_the_people_already_there(earlier_database: str) -> None:
    contact, identity, chat = uuid4(), uuid4(), uuid4()
    with psycopg.connect(earlier_database) as connection:
        connection.execute(
            "INSERT INTO ingest.contacts (id, display_name) VALUES (%s, 'Dana Example')",
            (contact,),
        )
        connection.execute(
            "INSERT INTO ingest.identities (id, contact_id, channel, kind, value) "
            "VALUES (%s, %s, 'signal', 'aci', 'synthetic')",
            (identity, contact),
        )
        connection.execute(
            "INSERT INTO ingest.conversations (id, channel, external_id, type, title, enabled) "
            "VALUES (%s, 'signal', 'synthetic', 'direct', 'Dana Example', true)",
            (chat,),
        )
        connection.execute(
            "INSERT INTO ingest.messages (id, conversation_id, channel, from_me, "
            "author_identity_id, author_key, sent_ts_ms, sent_at, kind, body_enc, "
            "writer_revision) VALUES (%s, %s, 'signal', false, %s, %s, 1, "
            "'2026-01-01T00:00:00Z', 'text', 'synthetic', 4)",
            (uuid4(), chat, identity, str(identity)),
        )
        connection.execute(
            "INSERT INTO crm.contact_profiles (contact_id, tier, notes) VALUES (%s, 1, 'kept')",
            (contact,),
        )
        connection.execute("SELECT core.append_audit('command.open', NULL, '{}')")

    migrate(earlier_database)
    with psycopg.connect(earlier_database) as connection:
        assert connection.execute(
            "SELECT contact_id, tier, settled, reachable, later_on FROM crm.follow_people()"
        ).fetchall() == [(contact, 1, False, True, None)]
        # The profile form and the audit log still take what they took, and the new verbs.
        assert connection.execute(
            "SELECT crm.web_save_profile(%s, 2, '', '', '', '{}', 'edited', NULL, NULL)",
            (contact,),
        ).fetchone() == (True,)
        connection.execute("SELECT core.append_audit('command.skip', NULL, '{}')")


def test_upgrade_keeps_skips_with_the_identity_they_were_made_on(earlier_database: str) -> None:
    engine = create_engine(make_url(earlier_database).set(drivername="postgresql+psycopg"))
    config = Config()
    migrations = Path(migrate_module.__file__).with_name("migrations")
    config.set_main_option("script_location", str(migrations))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0039")
    engine.dispose()
    kept, gone, own, moved = uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(earlier_database) as connection:
        for contact in (kept, gone):
            connection.execute(
                "INSERT INTO ingest.contacts (id, display_name) VALUES (%s, 'Dana Example')",
                (contact,),
            )
        for identity, value in ((own, "one"), (moved, "two")):
            connection.execute(
                "INSERT INTO ingest.identities (id, contact_id, channel, kind, value) "
                "VALUES (%s, %s, 'signal', 'aci', %s)",
                (identity, kept, value),
            )
        connection.execute(
            "INSERT INTO ingest.merge_log (source_contact_id, target_contact_id, "
            "moved_identity_ids) VALUES (%s, %s, %s)",
            (gone, kept, [moved]),
        )
        for contact, day in ((kept, 2), (gone, 1)):
            connection.execute(
                "INSERT INTO crm.follow_ups (contact_id, skipped_upto) VALUES (%s, %s)",
                (contact, f"2026-01-0{day}T00:00:00Z"),
            )

    migrate(earlier_database)
    with psycopg.connect(earlier_database) as connection:
        found = connection.execute("SELECT identity_id, upto FROM crm.answered").fetchall()
        assert {identity: upto.day for identity, upto in found} == {own: 2, moved: 1}
