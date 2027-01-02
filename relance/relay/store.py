"""Record what the relay sent and which commands it has seen, without any message text."""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final, Literal

import psycopg
from psycopg.rows import dict_row

from relance.db.limits import LIMITS
from relance.db.rate import admit, utc_now
from relance.logs import log_event

logger = logging.getLogger(__name__)

Highlight = Literal["digest", "alert", "stale", "candidates", "weekly"]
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


@dataclass(frozen=True)
class Item:
    ref: int
    kind: str
    channel: str
    name: str = field(repr=False)
    summary: str = field(repr=False)
    due_at: datetime | None
    vip: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class Candidate:
    ref: int
    name: str = field(repr=False)
    subject: str = field(repr=False)


@dataclass(frozen=True)
class Snapshot:
    """What a highlight may be written from. It never holds a message body."""

    items: tuple[Item, ...] = ()  # Oldest first.
    candidates: tuple[Candidate, ...] = ()
    told: frozenset[str] = frozenset()  # Keys this kind of highlight has already covered.


@dataclass(frozen=True)
class Draft:
    text: str = field(repr=False)
    refs: tuple[Ref, ...] = ()
    keys: tuple[str, ...] = ()  # What later highlights of this kind must not repeat.


@dataclass(frozen=True)
class TakenDraft:
    """The answer to one `draft N`. No reply means that there is no draft."""

    item: Ref
    channel: str | None
    reply: str | None = field(repr=False)
    over_budget: bool = False  # No model call was left today to write one.


@dataclass(frozen=True)
class TakenSuggestion:
    """The answer to one request for a message to a person. No reply means there is none."""

    name: str = field(repr=False)
    channel: str | None
    reply: str | None = field(repr=False)
    over_budget: bool = False


def insert_outbound(connection: psycopg.Connection, kind: str, refs: Sequence[Ref]) -> int:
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
            return insert_outbound(connection, kind, refs)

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

    def claim_highlight(
        self,
        kind: Highlight,
        slot: str | None,
        *,
        now: datetime,
        since: datetime,
        day_start: datetime,
        cap: int,
        compose: Callable[..., Draft | None],
        follow: Callable[[psycopg.Connection], object] | None = None,
    ) -> tuple[int, Draft] | None:
        """Commit the intent to send one highlight, or return None if there is none to send.

        One transaction reads, decides and records under a lock, so two relays cannot send the
        same highlight or pass the cap together.
        """
        with self._connect() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(72, 3)")
            told = frozenset(
                key
                for (key,) in connection.execute(
                    "SELECT key FROM relay.highlights WHERE kind = %s", (kind,)
                )
            )
            if slot in told:
                return None
            sent = connection.execute(
                "SELECT count(DISTINCT outbound_id) FROM relay.highlights WHERE claimed_at >= %s",
                (day_start,),
            ).fetchone()
            if sent is None or sent[0] >= cap:
                return None
            # Each version comes from the query that read the text, for a later quote-reply.
            versions: dict[Ref, str] = {}
            with connection.cursor(row_factory=dict_row) as cursor:
                items = []
                for row in cursor.execute("SELECT * FROM relay.open_items(%s, %s)", (since, now)):
                    versions[Ref("item", row["ref"])] = row.pop("version")
                    items.append(Item(**row))
                candidates = []
                for row in cursor.execute("SELECT * FROM relay.pending_candidates(%s)", (now,)):
                    versions[Ref("candidate", row["ref"])] = row.pop("version")
                    candidates.append(Candidate(**row))
            snapshot = Snapshot(tuple(items), tuple(candidates), told)
            # Names and dates of people go beside the snapshot, in the same transaction.
            draft = self._composed(connection, snapshot, compose, follow)
            keys = (() if slot is None else (slot,)) + (() if draft is None else draft.keys)
            outbound = None
            if draft is not None:
                refs = [replace(ref, version=versions.get(ref)) for ref in draft.refs]
                outbound = insert_outbound(connection, kind, refs)
            for key in keys:
                connection.execute(
                    "INSERT INTO relay.highlights (kind, key, outbound_id, claimed_at) "
                    "VALUES (%s, %s, %s, %s)",
                    (kind, key, outbound, now),
                )
        return None if draft is None or outbound is None else (outbound, draft)

    @staticmethod
    def _composed(
        connection: psycopg.Connection,
        snapshot: Snapshot,
        compose: Callable[..., Draft | None],
        follow: Callable[[psycopg.Connection], object] | None,
    ) -> Draft | None:
        """Write the highlight, without its people if they cannot be read or written."""
        if follow is not None:
            try:
                with connection.transaction():  # A savepoint: the claim goes on if this fails.
                    return compose(snapshot, people=follow(connection))
            except Exception as error:  # No list of people may hold back a highlight.
                log_event(logger, logging.ERROR, "follow_ups_failed", error=type(error))
        return compose(snapshot)

    def take_draft(self) -> tuple[int, TakenDraft] | None:
        """Remove one answered request and commit the intent to send it, in one transaction."""
        with self._connect() as connection:
            connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            row = connection.execute("SELECT * FROM relay.take_draft()").fetchone()
            if row is None:
                return None
            number, channel, version, reply, over_budget = row
            # Without a draft the item may have changed, so a quote-reply must not vouch for it.
            item = Ref("item", number, None if reply is None else version)
            taken = TakenDraft(item, channel, reply, over_budget)
            return insert_outbound(connection, "draft", [item]), taken

    def take_suggestion(self) -> tuple[int, TakenSuggestion] | None:
        """As take_draft, for a suggested message to a person."""
        with self._connect() as connection:
            connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            row = connection.execute("SELECT * FROM relay.take_suggestion()").fetchone()
            if row is None:
                return None
            return insert_outbound(connection, "draft", []), TakenSuggestion(*row)

    def release_highlight(self, outbound: int) -> None:
        """Forget a highlight that certainly was not sent, so that it is tried again."""
        with self._connect() as connection:
            connection.execute("DELETE FROM relay.highlights WHERE outbound_id = %s", (outbound,))
