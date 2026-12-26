"""Consume the owner's Note to Self and post to it, without ever answering ourselves.

Two independent checks stop a loop. Every relay message starts with TAG, which no command
can, so an echo is recognised even if the relay crashed before recording its timestamp. Every
recorded timestamp is also refused as a command.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx2
import psycopg

from relance.ingest.envelope import Json
from relance.ingest.pull import IngestUnavailable, stream_frames
from relance.ingest.store import timestamp
from relance.json_wire import decode_wire
from relance.logs import log_event

from .commands import Command, Quoted, parse
from .gateway.signal import NOT_SENT
from .store import LIMITED, Ref, RelayStore

logger = logging.getLogger(__name__)

TAG = "Relance: "
MAX_MESSAGE = 1800
MAX_AGE_MS = 24 * 60 * 60 * 1000
RETRY_INTERVAL = 2.0
PING_WITHIN = 5.0  # Longer than the gateway allows the ntfy server.
FAILED = "That command failed. Check the web before sending it again."
TOO_MANY = "Too many commands. Wait a minute, then send it again."
ZONE = ZoneInfo("UTC")  # The owner's choice, recorded in docs/DECISIONS.md.


class RelayUnavailable(RuntimeError):
    """The gateway did not confirm a message, so it may or may not have been sent."""


class NotSent(RelayUnavailable):
    """The message certainly never reached Signal, so sending it again cannot repeat it."""


@dataclass(frozen=True)
class Message:
    """Something to tell the owner. The type and references are recorded, never the text."""

    type: str
    text: str = field(repr=False)
    refs: tuple[Ref, ...] = ()


# Runs one command and returns its acknowledgement. The references are those of the relay
# message the owner quoted; `Command.quoted` says whether there was one.
Dispatcher = Callable[[Command, tuple[Ref, ...]], Awaitable[Message | None]]


@dataclass(frozen=True)
class SelfText:
    sent_ts_ms: int
    text: str = field(repr=False)
    quotes: bool
    quoted_ts_ms: int | None  # None if what it quotes is not the owner's.


def self_text(frame: Json, owner: str) -> SelfText | None:
    """Read a self-stream frame, or None unless the owner's account wrote it."""
    data = frame.get("dataMessage")
    if frame.get("sourceUuid") != owner or not isinstance(data, dict):
        return None
    sent, text, quote = timestamp(data.get("timestamp")), data.get("message"), data.get("quote")
    if sent is None or not isinstance(text, str):
        return None
    quoted = None
    if isinstance(quote, dict) and quote.get("authorUuid") == owner:
        quoted = timestamp(quote.get("id"))
    return SelfText(sent, text, isinstance(quote, dict), quoted)


def utc_now() -> datetime:
    return datetime.now(UTC)


class Relay:
    def __init__(
        self,
        store: RelayStore,
        client: httpx2.AsyncClient,
        send_token: str,
        owner: UUID,
        *,
        dispatch: Dispatcher | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._store = store
        self._client = client
        self._headers = {"Authorization": f"Bearer {send_token}"}
        self._owner = str(owner)
        self._dispatch = dispatch
        self._clock = clock

    async def post(self, message: Message) -> None:
        """Send to Note to Self at most once.

        The intent is committed first. If anything fails after that, the row keeps a null
        timestamp and the message is not sent again, because it may have been delivered.
        """
        text = TAG + message.text
        if len(text) > MAX_MESSAGE:
            raise ValueError("Relay message is too long")
        outbound = await asyncio.to_thread(self._store.begin, message.type, message.refs)
        await self.transmit(outbound, message.text)

    async def transmit(self, outbound: int, text: str) -> None:
        """Send the text of an intent that is already committed. Never call it twice for one."""
        try:
            response = await self._client.post(
                "/self-message", json={"text": TAG + text}, headers=self._headers
            )
        except (httpx2.ConnectError, httpx2.ConnectTimeout) as error:
            raise NotSent("The gateway was not reached") from error
        if response.status_code == 503 and response.headers.get(NOT_SENT) == "true":
            raise NotSent("The gateway did not reach Signal")
        response.raise_for_status()
        try:
            body = decode_wire(response.content)
        except (ValueError, RecursionError):
            body = None
        sent = timestamp(body.get("timestamp")) if isinstance(body, dict) else None
        if sent is None:
            raise RelayUnavailable("The gateway returned no timestamp")
        await asyncio.to_thread(self._store.confirm, outbound, sent)

    async def ping(self) -> None:
        """Ask the gateway for the optional content-free ping. Its failure changes nothing."""
        try:
            async with asyncio.timeout(PING_WITHIN):
                response = await self._client.post("/ping", headers=self._headers)
            response.raise_for_status()
        except Exception as error:  # The highlight is already out.
            log_event(logger, logging.WARNING, "highlight_ping_not_requested", error=type(error))

    async def handle(self, frame: Json) -> None:
        """Run the command in one self-stream frame, at most once ever."""
        message = self_text(frame, self._owner)
        if message is None or message.text.startswith(TAG):
            return
        now = self._clock()
        stale = abs(now.timestamp() * 1000 - message.sent_ts_ms) > MAX_AGE_MS
        # "tomorrow" counts from when the owner wrote it, not from a late delivery.
        written = now if stale else datetime.fromtimestamp(message.sent_ts_ms / 1000, UTC)
        # Text that is no command in any reading never reaches the database.
        if parse(message.text, now=written, zone=ZONE, quoted=True) is None:
            return
        if await asyncio.to_thread(self._store.sent_refs, message.sent_ts_ms) is not None:
            return
        refs = None
        if message.quoted_ts_ms is not None:
            refs = await asyncio.to_thread(self._store.sent_refs, message.quoted_ts_ms)
        command = parse(message.text, now=written, zone=ZONE, quoted=refs is not None)
        if command is None:
            return

        # Claimed before it runs: a crash can lose a command but never repeat one.
        outcome = "received" if self._dispatch else "unsupported"
        claimed = await asyncio.to_thread(
            self._store.claim,
            message.sent_ts_ms,
            command.verb.value,
            "expired" if stale else outcome,
        )
        if claimed == LIMITED:
            await self._acknowledge(Message("ack", TOO_MANY))
        if claimed is not True or stale or self._dispatch is None:
            return
        # A phone clock ahead of ours must not vouch for changes made since.
        command = replace(command, written=min(written, now))
        if message.quotes:
            command = replace(command, quoted=Quoted.UNKNOWN if refs is None else Quoted.RELAY)
        try:
            reply = await self._dispatch(command, refs or ())
            outcome = "done"
        except Exception as error:  # One failing command must not stop the next one.
            log_event(logger, logging.ERROR, "command_failed", error=type(error))
            outcome = "failed"
            reply = Message("ack", FAILED)
        await asyncio.to_thread(self._store.finish, message.sent_ts_ms, outcome)
        if reply is not None:
            await self._acknowledge(reply)

    async def _acknowledge(self, reply: Message) -> None:
        try:
            await self.post(reply)
        except (httpx2.HTTPError, RelayUnavailable, psycopg.Error, ValueError) as error:
            log_event(logger, logging.WARNING, "acknowledgement_not_confirmed", error=type(error))


async def deliver(relay: Relay, frame: Json) -> None:
    """Handle one frame, waiting out a database outage. The gateway will not send it again.

    A claim that was already committed makes the next attempt a repeat, so nothing runs twice.
    """
    while True:
        try:
            return await relay.handle(frame)
        except psycopg.Error as error:
            log_event(logger, logging.WARNING, "self_message_waiting", error=type(error))
        await asyncio.sleep(RETRY_INTERVAL)


async def follow(relay: Relay, store: RelayStore, client: httpx2.AsyncClient, token: str) -> None:
    """Read the self stream while PostgreSQL is available, reconnecting forever."""
    while True:
        if await asyncio.to_thread(store.ready):
            try:
                async with client.stream(
                    "GET",
                    "/events/self",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=httpx2.Timeout(5.0, read=None),  # Often idle for hours.
                ) as response:
                    response.raise_for_status()
                    async for frame in stream_frames(response):
                        await deliver(relay, frame)
            except (httpx2.HTTPError, IngestUnavailable) as error:
                log_event(logger, logging.WARNING, "self_stream_interrupted", error=type(error))
        await asyncio.sleep(RETRY_INTERVAL)
