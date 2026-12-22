"""Record what the relay sent and which commands it has seen, without any message text."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import psycopg

Kind = Literal["item", "candidate"]


@dataclass(frozen=True)
class Ref:
    """The number behind `done 12` or `approve 5`. The two sequences are separate."""

    kind: Kind
    number: int
    # When the owner was shown it, for references read back from a sent message.
    shown_at: datetime | None = field(default=None, compare=False)


def connect(database_url: str, **options: Any) -> psycopg.Connection[Any]:
    return psycopg.connect(
        database_url,
        connect_timeout=3,
        options="-c statement_timeout=5000",
        tcp_user_timeout=5000,
        keepalives_idle=5,
        keepalives_interval=2,
        keepalives_count=2,
        **options,
    )


class RelayStore:
    def __init__(self, database_url: str) -> None:
        self._database_url = database_url

    def _connect(self) -> psycopg.Connection:
        return connect(self._database_url)

    def ready(self) -> bool:
        try:
            with self._connect() as connection:
                connection.execute("SELECT 1 FROM relay.commands LIMIT 0")
                row = connection.execute(
                    "SELECT NOT current_setting('transaction_read_only')::boolean"
                ).fetchone()
        except psycopg.Error:
            return False
        return row == (True,)

    def begin(self, kind: str, refs: Sequence[Ref]) -> int:
        """Commit the intent to send. Its timestamp stays null until Signal confirms."""
        with self._connect() as connection:
            row = connection.execute(
                "INSERT INTO relay.outbound (type) VALUES (%s) RETURNING id", (kind,)
            ).fetchone()
            if row is None:
                raise RuntimeError("PostgreSQL returned no outbound row")
            number = int(row[0])
            for ref in refs:
                connection.execute(
                    "INSERT INTO relay.outbound_refs (outbound_id, ref_type, ref) "
                    "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                    (number, ref.kind, ref.number),
                )
        return number

    def confirm(self, outbound: int, sent_ts_ms: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE relay.outbound SET sent_ts_ms = %s WHERE id = %s AND sent_ts_ms IS NULL",
                (sent_ts_ms, outbound),
            )

    def sent_refs(self, sent_ts_ms: int) -> tuple[Ref, ...] | None:
        """Return what a relay message referred to, or None if the relay did not send it."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT r.ref_type, r.ref, o.created_at FROM relay.outbound o "
                "LEFT JOIN relay.outbound_refs r ON r.outbound_id = o.id "
                "WHERE o.sent_ts_ms = %s ORDER BY r.ref_type, r.ref",
                (sent_ts_ms,),
            ).fetchall()
        if not rows:
            return None
        return tuple(Ref(kind, number, at) for kind, number, at in rows if kind is not None)

    def claim(self, received_ts_ms: int, verb: str, outcome: str) -> bool:
        """Record a command once. False means this timestamp was seen before."""
        with self._connect() as connection:
            row = connection.execute(
                "INSERT INTO relay.commands (received_ts_ms, verb, outcome) VALUES (%s, %s, %s) "
                "ON CONFLICT (received_ts_ms) DO NOTHING RETURNING received_ts_ms",
                (received_ts_ms, verb, outcome),
            ).fetchone()
        return row is not None

    def finish(self, received_ts_ms: int, outcome: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE relay.commands SET outcome = %s WHERE received_ts_ms = %s",
                (outcome, received_ts_ms),
            )
