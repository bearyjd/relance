"""Exercise runtime migrations and storage on the disposable CI PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from alembic.config import Config
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import text

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "docs" / "SCHEMA.sql"
MIGRATION = ROOT / "relance" / "db" / "migrations" / "versions" / "0001_initial.sql"


def test_documented_initial_schema_matches_migration() -> None:
    assert SCHEMA.read_bytes().split(b"\n", 1)[1] == MIGRATION.read_bytes().split(b"\n", 1)[1]


def test_schema_loads() -> None:
    database_url = os.environ["DATABASE_URL"]
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(migrate, [database_url, database_url]))
    migrate(database_url)
    with psycopg.connect(database_url) as connection:
        assert connection.execute("SELECT version_num FROM public.alembic_version").fetchone() == (
            "0012",
        )
        row = connection.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema IN ('ingest', 'crm', 'knowledge', 'relay', 'core')"
        ).fetchone()
        assert row is not None and row[0] > 20

        protector = FieldProtector(AESGCM.generate_key(bit_length=256))
        conversation, message, attachment = uuid4(), uuid4(), uuid4()
        body = "synthetic body never stored in clear text"
        filename = "synthetic-name.pdf"
        connection.execute(
            "INSERT INTO ingest.conversations (id, channel, external_id, type, title, enabled) "
            "VALUES (%s, 'signal', %s, 'direct', 'Example', true)",
            (conversation, str(conversation)),
        )
        connection.execute(
            "INSERT INTO ingest.messages (id, conversation_id, channel, from_me, author_key, "
            "sent_ts_ms, sent_at, kind, body_enc, key_version, writer_revision) "
            "VALUES (%s, %s, 'signal', true, 'me', 0, now(), 'attachment', %s, %s, 4)",
            (
                message,
                conversation,
                protector.protect("message", message, body),
                protector.key_version,
            ),
        )
        connection.execute(
            "INSERT INTO ingest.attachments (id, message_id, content_type, filename_enc) "
            "VALUES (%s, %s, 'application/pdf', %s)",
            (attachment, message, protector.protect("filename", attachment, filename)),
        )
        stored = connection.execute(
            "SELECT body_enc, filename_enc, m.key_version, a.key_version FROM ingest.messages m "
            "JOIN ingest.attachments a ON a.message_id = m.id WHERE m.id = %s",
            (message,),
        ).fetchone()
        assert stored is not None
        stored_body, stored_filename, version, filename_version = stored
        assert protector.reveal("message", message, stored_body, key_version=version) == body
        assert protector.reveal(
            "filename", attachment, stored_filename, key_version=filename_version
        ) == (filename)
        with connection.cursor().copy(
            "COPY (SELECT row_to_json(m), row_to_json(a) FROM ingest.messages m "
            "JOIN ingest.attachments a ON a.message_id = m.id WHERE m.id = %s) TO STDOUT",
            (message,),
        ) as exported:
            dump = b"".join(bytes(chunk) for chunk in exported)
        assert dump and body.encode() not in dump and filename.encode() not in dump
        connection.commit()
    try:
        migrate(database_url)
        with psycopg.connect(database_url) as connection:
            assert connection.execute(
                "SELECT body_enc FROM ingest.messages WHERE id = %s", (message,)
            ).fetchone() == (stored_body,)
    finally:
        with psycopg.connect(database_url) as connection:
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (conversation,))


def test_migration_failure_rolls_back_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = os.environ["DATABASE_URL"]

    def failing_upgrade(config: Config, revision: str) -> None:
        connection = config.attributes["connection"]
        connection.execute(text("CREATE TABLE public.relance_fixture_rollback (id integer)"))
        raise RuntimeError("Synthetic migration failure")

    monkeypatch.setattr("relance.db.migrate.command.upgrade", failing_upgrade)
    with pytest.raises(RuntimeError, match="Synthetic migration failure"):
        migrate(database_url)
    with psycopg.connect(database_url) as connection:
        row = connection.execute("SELECT to_regclass('public.relance_fixture_rollback')").fetchone()
        assert row == (None,)
