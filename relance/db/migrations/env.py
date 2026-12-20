"""Run migrations through the transaction supplied by relance.db.migrate."""

from alembic import context
from sqlalchemy.engine import Connection

connection = context.config.attributes.get("connection")
if not isinstance(connection, Connection):
    raise RuntimeError("Run migrations with python -m relance.db.migrate")

context.configure(connection=connection, version_table_schema="public")
with context.begin_transaction():
    context.run_migrations()
