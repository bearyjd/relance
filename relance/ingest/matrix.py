"""Read bridged WhatsApp rooms from a Matrix homeserver. Untested against the live service.

Only GET requests to three client API paths can leave this module: the request hook refuses
anything else. No read receipt, typing notice, presence, join or message is ever sent.
"""

import asyncio
import json
import logging
import re
import sys
from collections.abc import Iterable, Set
from urllib.parse import quote, urlsplit

import httpx2
import psycopg

from relance.json_wire import decode_wire
from relance.logs import log_event

from .matrix_events import USER_ID, Event, Redaction, identifier, mapping, parse
from .matrix_store import MatrixStore, Room

LOGGER = logging.getLogger(__name__)
API = "/_matrix/client/v3"
# The whole of what the adapter may ask for. Each is a read in the client-server API.
READS = re.compile(
    r"/_matrix/client/v3/(sync"
    r"|rooms/[^/]+/messages"
    r"|rooms/[^/]+/state/m\.room\.member/[^/]+)\Z"
)
TYPES = ["m.room.message", "m.sticker", "m.room.redaction"]
NOTHING: dict[str, list[str]] = {"types": []}
SYNC_FILTER = json.dumps(
    {
        "presence": NOTHING,
        "account_data": NOTHING,
        "room": {
            "account_data": NOTHING,
            "ephemeral": NOTHING,
            "state": NOTHING,
            "timeline": {"limit": 100, "types": TYPES},
        },
    }
)
HISTORY_FILTER = json.dumps({"types": TYPES})
REDACTION_FILTER = json.dumps({"types": ["m.room.redaction"]})
WAIT_MS = 10_000
MAX_PAGES = 100  # pages of messages kept from one gap
MAX_REDACTION_PAGES = 10_000  # only a homeserver that never ends its history reaches this
# Text held from one gap. Senders choose the size of a message, so pages alone do not bound
# the memory, and a process killed at its limit would read the same gap again.
MAX_GAP_BYTES = 64 * 1024 * 1024
MAX_RESPONSE = 32 * 1024 * 1024
RETRY_SECONDS = 5.0
PAUSE_SECONDS = 1.0


class BridgeUnavailable(RuntimeError):
    """The homeserver refused, or its answer was not usable. Messages never quote it."""


class ForbiddenRequest(RuntimeError):
    """Something other than one of the reads was about to leave."""


async def only_reads(request: httpx2.Request) -> None:
    path = request.url.raw_path.decode("ascii").partition("?")[0]
    if request.method != "GET" or READS.match(path) is None:
        raise ForbiddenRequest("The Matrix adapter only reads")


def checked_origin(origin: str) -> str:
    """The token travels with every request, so plain HTTP stays on this host or network."""
    parts = urlsplit(origin)
    host = parts.hostname or ""
    local = host in ("127.0.0.1", "::1") or (host != "" and "." not in host and ":" not in host)
    if (
        parts.scheme not in ("https", "http")
        or not host
        or parts.username is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or (parts.scheme == "http" and not local)
    ):
        raise ValueError("The Matrix origin must be https://host[:port]")
    return origin.rstrip("/")


class MatrixReader:
    def __init__(
        self, origin: str, token: str, *, transport: httpx2.AsyncBaseTransport | None = None
    ) -> None:
        if not token:
            raise ValueError("The Matrix adapter needs an access token")
        self._client = httpx2.AsyncClient(
            base_url=checked_origin(origin),
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx2.Timeout(10.0, read=WAIT_MS / 1000 + 20),
            event_hooks={"request": [only_reads]},
            trust_env=False,
            transport=transport,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _read(self, path: str, params: dict[str, str]) -> object | None:
        """Return the decoded answer, or None where the homeserver has nothing there."""
        body = bytearray()
        async with self._client.stream("GET", path, params=params) as response:
            if response.status_code == 404:
                return None
            if response.status_code != 200:
                raise BridgeUnavailable("The homeserver refused a read")
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_RESPONSE:
                    raise BridgeUnavailable("A homeserver response was too large")
        try:
            return decode_wire(body)
        except (ValueError, RecursionError):
            raise BridgeUnavailable("A homeserver response was not valid JSON") from None

    async def sync(self, since: str | None) -> tuple[dict[str, object], str]:
        """Return the joined rooms and the token to continue from."""
        # `set_presence` keeps the account from being shown as online for reading.
        params = {"filter": SYNC_FILTER, "set_presence": "offline", "timeout": "0"}
        if since is not None:
            params |= {"since": since, "timeout": str(WAIT_MS)}
        answer = mapping(await self._read(f"{API}/sync", params))
        next_batch = answer.get("next_batch")
        if not isinstance(next_batch, str) or not next_batch:
            raise BridgeUnavailable("A sync response had no token")
        return mapping(mapping(answer.get("rooms")).get("join")), next_batch

    async def history(
        self, room: str, start: str, stop: str | None, *, deletions_only: bool = False
    ) -> tuple[list[object], str]:
        """One page of older events, newest first, and the token for the page before it."""
        wanted = REDACTION_FILTER if deletions_only else HISTORY_FILTER
        params = {"dir": "b", "from": start, "limit": "100", "filter": wanted}
        if stop is not None:
            params["to"] = stop
        path = f"{API}/rooms/{quote(room, safe='')}/messages"
        answer = mapping(await self._read(path, params))
        chunk, end = answer.get("chunk"), answer.get("end")
        if not isinstance(chunk, list):
            raise BridgeUnavailable("A history response had no events")
        return chunk, end if isinstance(end, str) else ""

    async def display_name(self, room: str, user: str) -> str:
        if identifier(user, USER_ID) is None:
            return ""
        path = f"{API}/rooms/{quote(room, safe='')}/state/m.room.member/{quote(user, safe='')}"
        name = mapping(await self._read(path, {})).get("displayname")
        return name if isinstance(name, str) else ""


def _reduced(values: Iterable[object], store: MatrixStore) -> list[Event]:
    """Keep only what would be stored, so that the homeserver's own objects can be freed."""
    return [event for value in values if (event := parse(value, store.own, store.bots)) is not None]


def _size(events: list[Event]) -> int:
    return sum(sys.getsizeof(event.body) for event in events if not isinstance(event, Redaction))


async def _timeline(
    reader: MatrixReader,
    store: MatrixStore,
    room_id: str,
    room: Room,
    joined: object,
    since: str | None,
) -> list[Event]:
    """The room's new events in order, fetching the ones a busy room left out of the sync."""
    timeline = mapping(mapping(joined).get("timeline"))
    listed = timeline.get("events")
    events = _reduced(listed if isinstance(listed, list) else [], store)
    start = timeline.get("prev_batch")
    # With no earlier position there is nothing stored to delete, so a disabled room has no gap.
    if timeline.get("limited") is not True or (since is None and not room.enabled):
        return events
    older: list[Event] = []
    pages = held = 0
    deletions_only = False
    while isinstance(start, str) and start:
        if pages == MAX_PAGES + MAX_REDACTION_PAGES:
            raise BridgeUnavailable("A room's history did not end")
        if not deletions_only and (pages >= MAX_PAGES or held >= MAX_GAP_BYTES):
            # Too far behind to keep every message. Deletions are still read to the end, because
            # the cursor moves past this gap.
            deletions_only = True
            log_event(LOGGER, logging.WARNING, "bridge_history_cut_short")
        previous = start
        chunk, start = await reader.history(room_id, previous, since, deletions_only=deletions_only)
        pages += 1
        reduced = _reduced(chunk, store)
        held += _size(reduced)
        older += reduced
        # A page can be empty and still lead further back. Only a repeated token cannot.
        if start == previous:
            break
        stamp = mapping(chunk[-1] if chunk else None).get("origin_server_ts")
        if since is None and type(stamp) is int and stamp < room.since_ms:
            break
    return older[::-1] + events


async def sync_once(reader: MatrixReader, store: MatrixStore) -> None:
    since = await asyncio.to_thread(store.cursor)
    joined, next_batch = await reader.sync(since)
    # Read after the response, so a room enabled during the wait is not skipped.
    rooms = await asyncio.to_thread(store.rooms)
    for room_id in list(joined):
        # Taken out of the response, so that a room's raw events are freed once it is stored.
        content = joined.pop(room_id)
        room = rooms.get(room_id)
        if room is None:
            continue
        parsed = await _timeline(reader, store, room_id, room, content, since)
        if not parsed:
            continue
        names = {
            sender: await reader.display_name(room_id, sender)
            for sender in await asyncio.to_thread(store.new_senders, room_id, parsed)
        }
        await asyncio.to_thread(store.apply, room_id, parsed, names)
    # Saved last: after a crash the same events are read again, and storing them twice is a no-op.
    await asyncio.to_thread(store.save_cursor, next_batch)


async def follow_rooms(reader: MatrixReader, store: MatrixStore) -> None:
    try:
        while True:
            pause = PAUSE_SECONDS
            try:
                await sync_once(reader, store)
            except (BridgeUnavailable, httpx2.HTTPError, psycopg.Error) as error:
                # The class only: these errors can carry addresses, room IDs or message text.
                log_event(LOGGER, logging.WARNING, "bridge_read_failed", error=type(error))
                pause = RETRY_SECONDS
            except Exception as error:
                log_event(LOGGER, logging.ERROR, "bridge_failed", error=type(error))
                pause = RETRY_SECONDS
            await asyncio.sleep(pause)
    finally:
        await reader.close()


def user_ids(value: str) -> Set[str]:
    users = {user.strip() for user in value.split(",") if user.strip()}
    if not users or any(identifier(user, USER_ID) is None for user in users):
        raise ValueError("List Matrix user IDs, separated by commas")
    return users
