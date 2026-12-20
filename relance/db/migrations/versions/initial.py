"""Create the initial Relance schemas."""

from pathlib import Path

from alembic import op

revision = "0001"
down_revision = None


def upgrade() -> None:
    schema = Path(__file__).with_name("0001_initial.sql").read_text(encoding="utf-8")
    op.get_bind().exec_driver_sql(schema)


def downgrade() -> None:
    raise RuntimeError("Restore the pre-upgrade backup to remove the initial schema")
