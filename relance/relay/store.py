"""Record what the relay sent and which commands it has seen, without any message text."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Literal

import psycopg

from relance.db.limits import LIMITS
from relance.db.rate import admit, utc_now

Kind = Literal["item", "candidate"]

# Far above what the owner types, and low enough to stop a runaway client.
COMMAND_LIMIT = 20
COMMAND_WINDOW = timedelta(seconds=60)
# A new command that was recorded and must not run, and the owner has not been told this window.
LIMITED: Final = "limited"


@dataclass(frozen=True)
class Ref:
    """The number behind `done 12` or `approve 5`. The two sequences are separate."""

    kind: Kind
    number: int
    # The opaque version a message shows. Read it in the same query as the shown text.
    version: str | None = field(default=None, compare=False)


def connect(database_url: str, **options: Any) -> psycopg.Connection[Any]:
    return psycopg.connect(database_url, **LIMITS, **options)


class RelayStore:
    def __init__(self, database_url: str, *, clock: Callable[[], datetime] = utc_now) -> None:
        self._database_url = database_url
        self._clock = clock

    def _connect(self) -> psycopg.Connection:
        return connect(self._database_url)

    def ready(self) -> bool:
        try:
            with self._connect() as connection:
                connection.execute("SELECT 1 FROM relay.commands LIMIT 0")
                connection.execute("SELECT 1 FROM relay.command_rate LIMIT 0")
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
                    "INSERT INTO relay.outbound_refs (outbound_id, ref_type, ref, version) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (number, ref.kind, ref.number, ref.version),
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
                "SELECT r.ref_type, r.ref, r.version FROM relay.outbound o "
                "LEFT JOIN relay.outbound_refs r ON r.outbound_id = o.id "
                "WHERE o.sent_ts_ms = %s ORDER BY r.ref_type, r.ref",
                (sent_ts_ms,),
            ).fetchall()
        if not rows:
            return None
        return tuple(Ref(*row) for row in rows if row[0] is not None)

    def claim(self, received_ts_ms: int, verb: str, outcome: str) -> bool | Literal["limited"]:
        """Record a command once. Only True means it is new and may run.

        A command that would run takes a place in the rate limit in the same transaction.
        Over the limit it is recorded as limited, so a redelivery cannot run it later.
        False covers a repeated timestamp and a refusal the owner has already heard about.
        """
        with self._connect() as connection:
            row = connection.execute(
                "INSERT INTO relay.commands (received_ts_ms, verb, outcome) VALUES (%s, %s, %s) "
                "ON CONFLICT (received_ts_ms) DO NOTHING RETURNING received_ts_ms",
                (received_ts_ms, verb, outcome),
            ).fetchone()
            if row is None:
                return False
            if outcome != "received":
                return True
            rate = connection.execute(
                "SELECT attempts, told_at FROM relay.command_rate FOR UPDATE"
            ).fetchone()
            allowed, tell = False, False
            if rate is not None:
                now = self._clock()
                attempts, allowed = admit(rate[0], now, limit=COMMAND_LIMIT, window=COMMAND_WINDOW)
                told = rate[1]
                tell = not allowed and (told is None or not now - COMMAND_WINDOW < told <= now)
                connection.execute(
                    "UPDATE relay.command_rate SET attempts = %s, told_at = %s",
                    (attempts, now if tell else told),
                )
            if allowed:
                return True
            connection.execute(
                "UPDATE relay.commands SET outcome = 'limited' WHERE received_ts_ms = %s",
                (received_ts_ms,),
            )
        return LIMITED if tell else False

    def finish(self, received_ts_ms: int, outcome: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE relay.commands SET outcome = %s WHERE received_ts_ms = %s",
                (outcome, received_ts_ms),
            )
