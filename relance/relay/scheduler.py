"""Send highlights when their rules allow. PostgreSQL remembers what was sent, never memory."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from functools import partial

import httpx2
import psycopg

from relance.logs import log_event

from . import follow_ups
from .highlights import Composer, Rules
from .service import MAX_MESSAGE, TAG, NotSent, Relay, RelayUnavailable, utc_now
from .store import Highlight, RelayStore

logger = logging.getLogger(__name__)

TICK = 30.0
STOP_WITHIN = 5.0
# When the daily cap leaves room for only some, earlier ones win.
ORDER: tuple[Highlight, ...] = ("digest", "alert", "weekly", "stale", "candidates")
EVERYTHING = timedelta(days=36500)


class Scheduler:
    def __init__(
        self,
        relay: Relay,
        store: RelayStore,
        rules: Rules,
        origin: str,
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._relay = relay
        self._store = store
        self._rules = rules
        self._composer = Composer(rules, origin, MAX_MESSAGE - len(TAG))
        self._clock = clock
        self._stopping = asyncio.Event()

    async def tick(self) -> None:
        """Send whatever is due now, each kind at most once, then ping once if any arrived.

        The ping comes last so that it never delays a highlight. Only a confirmed send counts.
        """
        confirmed: list[Highlight] = []
        try:
            await self._send_due(confirmed)
        finally:
            if confirmed and not self._stopping.is_set() and not self._rules.quiet(self._clock()):
                await self._relay.ping()

    async def _send_due(self, confirmed: list[Highlight]) -> None:
        for kind in ORDER:
            now = self._clock()  # Read again each time: the last send may have been slow.
            if self._stopping.is_set() or self._rules.quiet(now):
                return
            slot = None if kind == "alert" else self._rules.slot(kind, now)
            if kind != "alert" and slot is None:
                continue
            claimed = await asyncio.to_thread(
                self._store.claim_highlight,
                kind,
                slot,
                now=now,
                since=now - (self._rules.alert_within if kind == "alert" else EVERYTHING),
                day_start=self._rules.day_start(now),
                cap=self._rules.daily_cap,
                compose=partial(self._composer.compose, kind, now),
                follow=partial(follow_ups.read, now=now, mondays_only=True)
                if kind == "digest"
                else None,
            )
            if claimed is None:
                continue
            outbound, draft = claimed
            try:
                await self._relay.transmit(outbound, draft.text)
            except NotSent:
                log_event(logger, logging.WARNING, "highlight_not_sent")
                await asyncio.to_thread(self._store.release_highlight, outbound)
                return
            except (httpx2.HTTPError, RelayUnavailable, psycopg.Error) as error:
                # It may have been delivered, so it stays claimed.
                log_event(logger, logging.WARNING, "highlight_not_confirmed", error=type(error))
            else:
                confirmed.append(kind)

    async def run(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.tick()
            except Exception as error:  # One bad tick must not end the schedule.
                log_event(logger, logging.ERROR, "highlights_scheduler_failed", error=type(error))
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), TICK)

    async def stop(self, task: asyncio.Task[None]) -> None:
        """Let a claimed highlight finish sending, because cancelling it would lose it."""
        self._stopping.set()
        await asyncio.wait({task}, timeout=STOP_WITHIN)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
