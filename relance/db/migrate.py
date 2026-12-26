"""Apply the PostgreSQL schema using Alembic."""

import os
from collections.abc import Callable
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.util import CommandError
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import SQLAlchemyError

# Held while the schema changes. A backup takes the shared form.
LOCK = (72, 1)


def upgrade(connection: Connection, revision: str = "head") -> None:
    """Apply the migrations up to a revision, in the caller's transaction."""
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).with_name("migrations")))
    config.attributes["connection"] = connection
    command.upgrade(config, revision)


def migrate(
    database_url: str,
    *,
    before: Callable[[Connection], None] | None = None,
    after: Callable[[Connection], None] | None = None,
) -> None:
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql":
        raise ValueError("Relance requires a PostgreSQL database")
    engine = create_engine(
        url.set(drivername="postgresql+psycopg"),
        isolation_level="READ COMMITTED",
        hide_parameters=True,
    )
    try:
        with engine.begin() as connection:
            # Serialize upgrades from simultaneous starts of the same stack.
            connection.execute(text("SET LOCAL search_path TO pg_catalog, public"))
            connection.exec_driver_sql("SELECT pg_catalog.pg_advisory_xact_lock(%s, %s)", LOCK)
            if before is not None:
                before(connection)
            upgrade(connection)
            if after is not None:
                after(connection)
    finally:
        engine.dispose()


if __name__ == "__main__":
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL must be set")
    try:
        migrate(url)
    except (SQLAlchemyError, CommandError, OSError, ValueError):
        raise SystemExit("PostgreSQL migration failed") from None
