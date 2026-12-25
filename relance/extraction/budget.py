"""Count every model call before it starts, and refuse the ones over the owner's daily limit."""

import logging
import os
import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import psycopg

from relance.db.limits import LIMITS
from relance.db.rate import utc_now
from relance.logs import log_event

from .schedule import TIMEZONE

logger = logging.getLogger(__name__)
DEFAULT_CALLS = 200
# A segment can need five sizes of 30, 15, 7, 3 and 1 messages, each asked twice. With fewer
# calls than that, one segment could use up every day and never finish.
MIN_CALLS = 10
MAX_CALLS = 100_000


class BudgetSpent(RuntimeError):
    """Today's model calls are used up. Nothing was counted and nothing may be called."""


def daily_calls() -> int:
    """Read the setting. A value that is not a plain number in range stops the service."""
    value = os.environ.get("RELANCE_DAILY_MODEL_CALLS", str(DEFAULT_CALLS))
    if not re.fullmatch(r"[1-9][0-9]{1,5}", value) or int(value) > MAX_CALLS:
        raise ValueError(
            f"RELANCE_DAILY_MODEL_CALLS must be a whole number from {MIN_CALLS} to {MAX_CALLS}"
        )
    return int(value)


def current(day: date, calls: int, today: date) -> tuple[date, int]:
    """Return the day a stored count belongs to now, and the count.

    Only a later day starts at zero. A clock that went back, or a worker that read it just before
    midnight, keeps the count. A day far ahead comes from a wrong clock: its count then holds
    until the end of tomorrow at most.
    """
    if day < today:
        return today, 0
    return min(day, today + timedelta(days=1)), calls


class CallBudget:
    """One count for all workers, extraction and drafts together, kept in PostgreSQL."""

    def __init__(
        self,
        url: str,
        calls: int = DEFAULT_CALLS,
        *,
        zone: ZoneInfo | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._url = url
        self.calls = calls
        self._zone = zone or ZoneInfo(TIMEZONE)
        self._clock = clock

    def _today(self) -> date:
        return self._clock().astimezone(self._zone).date()

    def _settle(self, connection: psycopg.Connection) -> int:
        """Lock the count, save the day it belongs to now, and return the calls used.

        A day far ahead must be stored as tomorrow. Bounded only on reading, tomorrow would move
        on every day and the limit would hold until the wrong day came.
        """
        connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        row = connection.execute("SELECT day, calls FROM core.model_calls FOR UPDATE").fetchone()
        if row is None:
            raise RuntimeError("The model call count is not initialized")
        settled = current(row[0], row[1], self._today())
        if settled != (row[0], row[1]):
            connection.execute("UPDATE core.model_calls SET day = %s, calls = %s", settled)
        return settled[1]

    def take(self) -> None:
        """Commit one call. Only if this returns may the model be called, and only once.

        A crash afterwards leaves a call counted that was never made, never the reverse.
        """
        with psycopg.connect(self._url, **LIMITS) as connection:
            used = self._settle(connection)
            allowed = used < self.calls
            if allowed:
                connection.execute("UPDATE core.model_calls SET calls = %s", (used + 1,))
        if not allowed:
            raise BudgetSpent("Today's model calls are used up")
        if used + 1 == self.calls:
            log_event(logger, logging.WARNING, "model_calls_used_up")

    def available(self) -> bool:
        """Tell a worker whether a call is left, before it leases work. Nothing is counted."""
        with psycopg.connect(self._url, **LIMITS) as connection:
            return self._settle(connection) < self.calls

    def spent_until(self) -> datetime | None:
        """When calls are allowed again, or None if one is allowed now. Read only, for Settings."""
        with psycopg.connect(self._url, **LIMITS) as connection:
            row = connection.execute("SELECT day, calls FROM core.model_calls").fetchone()
        if row is None:
            raise RuntimeError("The model call count is not initialized")
        day, used = current(row[0], row[1], self._today())
        if used < self.calls:
            return None
        return datetime.combine(day + timedelta(days=1), time(), self._zone)
