"""Keep phone observations on the ACI that supplied them."""

from alembic import op

revision = "0003"
down_revision = "0001"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE ingest.signal_numbers (
            identity_id uuid PRIMARY KEY REFERENCES ingest.identities ON DELETE CASCADE,
            number_enc bytea NOT NULL,
            key_version integer NOT NULL CHECK (key_version > 0),
            observed_at_ms bigint NOT NULL CHECK (observed_at_ms > 0)
        )
    """)


def downgrade() -> None:
    raise RuntimeError("Restore the pre-upgrade backup to revert this schema")
