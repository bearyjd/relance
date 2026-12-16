"""The design schema loads into a real, empty Postgres. P1 replaces it with migrations."""

import os
from pathlib import Path

import psycopg

SCHEMA = Path(__file__).resolve().parents[2] / "docs" / "SCHEMA.sql"


def test_schema_loads() -> None:
    # No skip: a missing database must fail the build, not hide the test.
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        connection.execute(SCHEMA.read_bytes())
        row = connection.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema IN ('ingest', 'crm', 'knowledge', 'relay', 'core')"
        ).fetchone()
        assert row is not None and row[0] > 20
        connection.rollback()
