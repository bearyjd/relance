"""Restricted JSON-RPC adapter for the owner's dedicated signal-cli daemon."""

import asyncio
import json
import logging
import re
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from relance.json_wire import decode_wire
from relance.logs import log_event

logger = logging.getLogger(__name__)
Json = dict[str, Any]
Stream = Literal["ingest", "self"]
# A contact list is one frame, and a large one is several megabytes.
MAX_FRAME = 16 * 1024 * 1024
TIMEOUT = 5
# signal-cli refreshes stale profiles over the network before it lists contacts, so those
# calls get this many times the usual limit.
LISTING_PATIENCE = 12
LISTINGS = {"listContacts", "listGroups"}
# An unlinked account sends a subscriber nothing at all, so it is asked for this often.
ACCOUNT_CHECK_SECONDS = 300
BUFFERED_FRAMES = 16
MAX_TEXT = 4096
NOT_SENT = "relance-not-sent"  # Response header: Signal was never asked to send.
NO_PARAMS = {
    "listAccounts",
    "listContacts",
    "listGroups",
    "version",
    "sendSyncRequest",
    "subscribeReceive",
}


class SignalUnavailable(RuntimeError):
    """The socket cannot be used safely or is temporarily unavailable."""


class SignalNotReached(SignalUnavailable):
    """The failure came before any operation was requested."""


class SignalRefused(SignalUnavailable):
    """signal-cli answered the request with an error."""


class SignalNotSubscribed(SignalUnavailable):
    """signal-cli refused to start receiving, so it handed nothing over."""


def request_frame(request_id: int, method: str, params: Json) -> bytes:
    if method in NO_PARAMS:
        valid = not params
    elif method == "unsubscribeReceive":
        subscription = params.get("subscription")
        valid = set(params) == {"subscription"} and type(subscription) is int and subscription >= 0
    elif method == "send":
        message = params.get("message")
        valid = (
            set(params) == {"noteToSelf", "notifySelf", "message"}
            and params["noteToSelf"] is True
            and type(params["notifySelf"]) is bool
            and isinstance(message, str)
            and 0 < len(message) <= MAX_TEXT
        )
    else:
        valid = False
    if not valid:
        raise ValueError("Unsupported Signal request")
    return (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            },
            ensure_ascii=True,
        )
        + "\n"
    ).encode("ascii")


def object_or_empty(value: object) -> Json:
    return value if isinstance(value, dict) else {}


def aci_or_none(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        canonical = str(UUID(value))
    except ValueError:
        return None
    return canonical if canonical == value else None


DESTINATION_KEYS = {"destination", "destinationUuid", "destinationNumber"}
VARIANTS = {
    "dataMessage",
    "editMessage",
    "syncMessage",
    "storyMessage",
    "callMessage",
    "receiptMessage",
    "typingMessage",
}
METADATA = {
    "source",
    "sourceUuid",
    "sourceNumber",
    "sourceName",
    "sourceDevice",
    "timestamp",
    "serverReceivedTimestamp",
    "serverDeliveredTimestamp",
    "isUnidentifiedSender",
}


E164 = re.compile(r"\+[1-9][0-9]{7,14}")


def matches_address(
    aci: str,
    number: object,
    legacy: object,
    owner_aci: str,
    identifiers: set[str],
) -> bool:
    if number is not None and (not isinstance(number, str) or not E164.fullmatch(number)):
        return False
    owner = aci == owner_aci
    if number is not None and (number in identifiers) != owner:
        return False
    return legacy is None or (isinstance(legacy, str) and legacy in (aci, number))


def display_name(row: Json) -> str:
    """The saved name, or what the person calls themselves. A new link often has only the latter."""
    profile = object_or_empty(row.get("profile"))
    for source, keys in (
        (row, ("name",)),
        (row, ("nickName",)),
        (row, ("givenName", "familyName")),
        (profile, ("givenName", "familyName")),
    ):
        parts = [part for key in keys if isinstance(part := source.get(key), str) and part]
        if parts:
            return " ".join(parts)
    return ""


def one_message_failed(exception: object) -> bool:
    """signal-cli could not read one message, such as one with no session yet.

    It names the error's class. Anything else, a lost authorization among them, ends the stream.
    """
    kind = object_or_empty(exception).get("type")
    return isinstance(kind, str) and kind.startswith(
        ("Protocol", "InvalidMetadata", "InvalidMessage", "UntrustedIdentity", "SelfSend")
    )


def positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def classify(
    envelope: Json,
    owner_aci: str,
    identifiers: set[str],
) -> tuple[Stream, Json] | None:
    source = aci_or_none(envelope.get("sourceUuid"))
    variants = envelope.keys() & VARIANTS
    if source is None or len(variants) != 1 or envelope.keys() & DESTINATION_KEYS:
        return None
    own = source == owner_aci
    if not matches_address(
        source,
        envelope.get("sourceNumber"),
        envelope.get("source"),
        owner_aci,
        identifiers,
    ):
        return None
    variant = next(iter(variants))
    value = object_or_empty(envelope[variant])
    if not value:
        return None
    selected = {key: envelope[key] for key in METADATA if key in envelope}

    if variant == "syncMessage":
        if not own or set(value) != {"sentMessage"}:
            return None
        sent = object_or_empty(value["sentMessage"])
        data = sent
        if "editMessage" in sent:
            if sent.keys() - (DESTINATION_KEYS | {"editMessage"}):
                return None
            edit = object_or_empty(sent["editMessage"])
            if set(edit) != {"targetSentTimestamp", "dataMessage"} or not positive_int(
                edit["targetSentTimestamp"]
            ):
                return None
            data = object_or_empty(edit["dataMessage"])
            if data.keys() & DESTINATION_KEYS:
                return None
        destination = aci_or_none(sent.get("destinationUuid"))
        if "groupInfo" in data:
            if any(sent.get(key) is not None for key in DESTINATION_KEYS):
                return None
            own_direct = False
        else:
            if destination is None or not matches_address(
                destination,
                sent.get("destinationNumber"),
                sent.get("destination"),
                owner_aci,
                identifiers,
            ):
                return None
            own_direct = destination == owner_aci
        is_edit = "editMessage" in sent
    elif variant in {"editMessage", "dataMessage"}:
        is_edit = variant == "editMessage"
        if is_edit and (
            set(value) != {"targetSentTimestamp", "dataMessage"}
            or not positive_int(value["targetSentTimestamp"])
        ):
            return None
        data = object_or_empty(value.get("dataMessage")) if is_edit else value
        if data.keys() & DESTINATION_KEYS:
            return None
        # Direct owner-authored data is delivered to the same account in a dedicated daemon.
        own_direct = own and "groupInfo" not in data
    else:
        return ("ingest", {**selected, variant: value}) if not own else None

    if (
        not positive_int(data.get("timestamp"))
        or data.keys() & VARIANTS
        or (
            "groupInfo" in data
            and not isinstance(object_or_empty(data["groupInfo"]).get("groupId"), str)
        )
    ):
        return None
    if not own_direct:
        return "ingest", {**selected, variant: value}

    text = data.get("message")
    if is_edit or not isinstance(text, str) or data.get("viewOnce", False) is not False:
        return None
    filtered = {"timestamp": data["timestamp"], "message": text}
    quote = object_or_empty(data.get("quote"))
    quote_id = quote.get("id")
    quote_author = aci_or_none(quote.get("authorUuid"))
    if type(quote_id) is int and quote_id > 0 and quote_author is not None:
        filtered["quote"] = {"id": quote_id, "authorUuid": quote_author}
    device = selected.get("sourceDevice")
    return "self", {
        "sourceUuid": owner_aci,
        "sourceDevice": device if type(device) is int and device > 0 else None,
        "timestamp": data["timestamp"],
        "dataMessage": filtered,
    }


# Whether the receive subscription is open. "unknown" while nothing is asking to receive.
LINK_STATES = ("up", "down", "unknown")


class SignalConnection:
    """One sequential JSON-RPC client. A receive stream owns its socket."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._buffered: deque[Json] = deque()
        self._request_id = 0

    async def _read(self) -> Json:
        try:
            frame = decode_wire(await self._reader.readuntil(b"\n"))
        except (
            OSError,
            ValueError,
            RecursionError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            raise SignalUnavailable("Signal connection closed or sent an invalid frame") from None
        if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
            raise SignalUnavailable("Invalid Signal frame")
        return frame

    async def _call(self, method: str, **params: Any) -> object:
        self._request_id += 1
        request_id = self._request_id
        encoded = request_frame(request_id, method, params)
        try:
            patience = LISTING_PATIENCE if method in LISTINGS else 1
            async with asyncio.timeout(TIMEOUT * patience):
                self._writer.write(encoded)
                await self._writer.drain()
                while True:
                    frame = await self._read()
                    if frame.get("method") != "receive":
                        break
                    if (
                        method not in {"subscribeReceive", "unsubscribeReceive"}
                        or "id" in frame
                        or len(self._buffered) >= BUFFERED_FRAMES
                    ):
                        raise SignalUnavailable("Unexpected notification from Signal")
                    self._buffered.append(frame)
        except (TimeoutError, OSError):
            raise SignalUnavailable("Signal request did not complete") from None
        if (
            type(frame.get("id")) is not int
            or frame["id"] != request_id
            or ("result" in frame) == ("error" in frame)
            or "method" in frame
        ):
            raise SignalUnavailable("Invalid Signal response")
        if "error" in frame:
            raise SignalRefused("Signal rejected the configured operation")
        return frame["result"]

    async def owner(self, configured_aci: str) -> set[str]:
        rows = await self._call("listAccounts")
        if not isinstance(rows, list) or len(rows) != 1:
            raise SignalUnavailable("Expected exactly one account in the Signal daemon")
        account = object_or_empty(rows[0])
        if account.get("aci") != configured_aci:
            raise SignalUnavailable("Signal daemon account does not match the configured owner")
        number = account.get("number")
        if number is not None and (not isinstance(number, str) or not E164.fullmatch(number)):
            raise SignalUnavailable("Signal daemon returned an invalid owner number")
        return {configured_aci} if number is None else {configured_aci, number}

    async def send_self(self, owner_aci: str, text: str, *, notify: bool) -> int:
        response = object_or_empty(
            await self._call("send", noteToSelf=True, notifySelf=notify, message=text)
        )
        timestamp = response.get("timestamp")
        results = response.get("results")
        if type(timestamp) is not int or not isinstance(results, list) or len(results) != 1:
            raise SignalUnavailable("Signal did not confirm one self delivery")
        outcome = object_or_empty(results[0])
        recipient = object_or_empty(outcome.get("recipientAddress"))
        if outcome.get("type") != "SUCCESS" or recipient.get("uuid") != owner_aci:
            raise SignalUnavailable("Signal did not confirm self delivery")
        return timestamp

    async def list_conversations(self) -> list[Json]:
        contacts = await self._call("listContacts")
        groups = await self._call("listGroups")
        if not isinstance(contacts, list) or not isinstance(groups, list):
            raise SignalUnavailable("Invalid Signal conversation listing")
        rows = []
        for entries, key, kind in ((contacts, "uuid", "direct"), (groups, "id", "group")):
            for entry in entries:
                row = object_or_empty(entry)
                identifier = row.get(key)
                if isinstance(identifier, str):
                    rows.append({"id": identifier, "type": kind, "name": display_name(row)})
        return rows

    async def _next(self, check: Callable[[], Awaitable[None]] | None) -> Json:
        if self._buffered:
            return self._buffered.popleft()
        while True:
            try:
                # Cancelling a read takes nothing from the stream, so no frame is lost.
                async with asyncio.timeout(ACCOUNT_CHECK_SECONDS):
                    return await self._read()
            except TimeoutError:
                if check is not None:
                    await check()

    async def subscribe(
        self,
        identifiers: set[str],
        opened: Callable[[], None] = lambda: None,
        check: Callable[[], Awaitable[None]] | None = None,
    ) -> AsyncGenerator[Json, None]:
        try:
            subscription = await self._call("subscribeReceive")
        except SignalRefused as error:
            if self._buffered:  # Something was handed over all the same, and is lost now.
                raise
            raise SignalNotSubscribed(str(error)) from None
        if type(subscription) is not int or subscription < 0:
            raise SignalUnavailable("Invalid Signal subscription")
        try:
            opened()
            while True:
                frame = await self._next(check)
                params = object_or_empty(frame.get("params"))
                if (
                    frame.get("method") != "receive"
                    or "id" in frame
                    or type(params.get("subscription")) is not int
                    or params["subscription"] != subscription
                ):
                    raise SignalUnavailable("Unexpected Signal subscription frame")
                result = object_or_empty(params.get("result"))
                account = result.get("account")
                if not isinstance(account, str) or account not in identifiers:
                    raise SignalUnavailable("Signal receive failed")
                if "exception" in result:
                    if not one_message_failed(result["exception"]):
                        raise SignalUnavailable("Signal receive failed")
                    # The subscription goes on, and ending it would lose what follows.
                    log_event(logger, logging.WARNING, "signal_message_unreadable")
                    continue
                envelope = object_or_empty(result.get("envelope"))
                if envelope:
                    yield envelope
        finally:
            # Closing the connection also removes its subscriptions on signal-cli.
            with suppress(SignalUnavailable):
                await self._call("unsubscribeReceive", subscription=subscription)


class SignalAdapter:
    def __init__(self, socket_path: Path, owner_aci: UUID, *, notify_self: bool = False) -> None:
        self._socket_path = socket_path
        self._owner_aci = str(owner_aci)
        self._notify_self = notify_self
        self.link = "unknown"

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[tuple[SignalConnection, set[str]]]:
        try:
            async with asyncio.timeout(TIMEOUT):
                reader, writer = await asyncio.open_unix_connection(
                    self._socket_path, limit=MAX_FRAME
                )
        except (OSError, TimeoutError):
            raise SignalNotReached("Signal socket is unavailable") from None
        try:
            connection = SignalConnection(reader, writer)
            try:
                identifiers = await connection.owner(self._owner_aci)
            except SignalUnavailable as error:
                raise SignalNotReached(str(error)) from None
            yield connection, identifiers
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def send_self(self, text: str) -> int:
        async with self._connect() as (connection, _):
            return await connection.send_self(self._owner_aci, text, notify=self._notify_self)

    async def verify_owner(self) -> None:
        """Check the sole daemon account without subscribing or sending."""
        async with self._connect():
            pass

    async def list_conversations(self) -> list[Json]:
        async with self._connect() as (connection, _):
            return await connection.list_conversations()

    async def events(self) -> AsyncGenerator[tuple[Stream, Json], None]:
        try:
            async with self._connect() as (connection, identifiers):
                subscription = connection.subscribe(identifiers, self._opened, self._still_linked)
                async with aclosing(subscription) as events:
                    async for event in events:
                        classified = classify(event, self._owner_aci, identifiers)
                        if classified is not None:
                            yield classified
        except (SignalUnavailable, TimeoutError):
            self.link = "down"
            raise
        finally:
            if self.link == "up":
                self.link = "unknown"

    async def _still_linked(self) -> None:
        try:
            await self.verify_owner()
        except SignalNotReached as error:
            # The stream was open, so what was on its way counts as interrupted.
            raise SignalUnavailable(str(error)) from None

    def _opened(self) -> None:
        self.link = "up"
