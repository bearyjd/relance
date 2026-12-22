"""Keep the login and command rate limits in fixed rows that survive a restart."""

from alembic import op

revision = "0018"
down_revision = "0017"


def upgrade() -> None:
    # The rows are created here and no service role may add one, so storage cannot grow.
    op.execute("""
        CREATE TABLE core.login_attempts (
            bucket    text PRIMARY KEY CHECK (bucket IN ('known', 'unknown')),
            attempts  timestamptz[] NOT NULL DEFAULT '{}' CHECK (cardinality(attempts) <= 5)
        )
    """)
    op.execute("INSERT INTO core.login_attempts (bucket) VALUES ('known'), ('unknown')")
    op.execute("""
        CREATE TABLE relay.command_rate (
            id        boolean PRIMARY KEY DEFAULT true CHECK (id),
            attempts  timestamptz[] NOT NULL DEFAULT '{}' CHECK (cardinality(attempts) <= 20),
            told_at   timestamptz
        )
    """)
    op.execute("INSERT INTO relay.command_rate DEFAULT VALUES")


def downgrade() -> None:
    op.execute("DROP TABLE relay.command_rate")
    op.execute("DROP TABLE core.login_attempts")
