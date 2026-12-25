"""Invariant 2: the gateway holds messages before any allowlist applies, so it keeps none of them.

It cannot know which conversations are enabled: every message passes through it in clear. So the
real adapter and app are fed canary messages over a Unix socket, well formed and not, and the
canary must reach no log, exception text, warning, metric, ping or file. Only the routes whose
job is to hand messages or names on may answer with it.
"""

import asyncio
import gc
import inspect
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import traceback
import warnings
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx2
import pytest
from starlette.requests import ClientDisconnect
from starlette.types import Message, Scope

from relance.relay.gateway import link_health, signal
from relance.relay.gateway.app import MAX_BODY, MAX_HELD, GatewayTokens, create_app
from relance.relay.gateway.signal import (
    BUFFERED_FRAMES,
    MAX_FRAME,
    MAX_TEXT,
    NOT_SENT,
    SignalAdapter,
    SignalNotReached,
    SignalUnavailable,
)

CANARY = "Vexillary"  # In every body, name, title, file name and broken frame.
OWNER = UUID("00000000-0000-4000-8000-000000000001")
OTHER = "00000000-0000-4000-8000-000000000002"
NUMBER = "+12025550147"
OWNER_NUMBER = "+12025550101"
STAMP = 4102444800123  # Signal names a message by its sender and time.
# Who wrote, where and when say as much as the text. Group ids and names carry the canary.
MARKS = (CANARY, OTHER, NUMBER[1:], str(STAMP))  # A URL would escape the plus sign.
TOKENS = GatewayTokens("example-ingest-" * 3, "example-self-" * 3, "example-send-" * 3)
GROUP_ID = f"group-{CANARY}"
TOPIC = "https://ntfy.example.test/topic"

Json = dict[str, Any]
Reply = Callable[[int], list[bytes]]
CLOSE = b""  # As a frame of the fake daemon: close the socket here.


# Events that put a string on disk without opening a file for writing, or hand one to another
# program. SQLite opens its file in C, so it raises no "open".
WRITES = (
    "syslog.syslog",
    "sqlite3.connect",
    "os.mkdir",
    "os.rename",  # os.replace too.
    "os.symlink",
    "os.link",
    "os.setxattr",
    "subprocess.Popen",
    "os.system",
    "os.exec",
    "os.posix_spawn",
)
# An audit hook cannot be removed, so there is one and it records only while a test watches.
WRITTEN: list[str] | None = None


def writing(event: str, arguments: tuple[object, ...]) -> str | None:
    """What an audit event writes to, if it can write. Uses nothing outside itself but WRITES."""
    if event in WRITES:
        return f"{event} {arguments}"
    if event == "open":
        path, mode, flags = arguments
        writes = isinstance(flags, int) and flags & 0o1103  # O_WRONLY, RDWR, CREAT, APPEND.
        if writes or set(str(mode or "")) & set("wax+"):
            return str(path)
    return None


def audit(event: str, arguments: tuple[Any, ...]) -> None:
    if WRITTEN is not None and (target := writing(event, arguments)) is not None:
        WRITTEN.append(target)


sys.addaudithook(audit)


class Watch:
    """Everything the process says: every logger at every level, warnings, output and files."""

    def __init__(self, capfd: pytest.CaptureFixture[str]) -> None:
        self.capfd = capfd
        self.said: list[str] = []
        self.events: list[str] = []
        self.pings: list[bytes] = []

    def log(self, record: logging.LogRecord) -> None:
        # The whole record, not the formatted line, which would hide what a call passed in.
        self.said.append(f"{record.__dict__!r}")
        with suppress(Exception):
            self.said.append(record.getMessage())
        if record.exc_info and record.exc_info[0] is not None:
            self.raised(record.exc_info[1])
        if "event" in record.__dict__:
            self.events.append(record.__dict__["event"])

    def raised(self, error: BaseException | None) -> None:
        """The text a traceback would print, chain included, and the arguments."""
        assert error is not None
        self.said.append("".join(traceback.format_exception(error)))
        self.said.append(repr(error.args))

    def answered(self, response: httpx2.Response) -> None:
        self.said.append(f"{dict(response.headers)!r} {response.text}")

    def run(self, scenario: Coroutine[Any, Any, None]) -> None:
        """Run the scenario while watching the files too, then look through everything."""
        global WRITTEN
        # Only now: pytest opens its own capture files between a fixture and its test.
        WRITTEN = []
        gc.freeze()  # Only what the scenario leaves behind needs collecting, which is much faster.
        try:
            with warnings.catch_warnings(record=True) as warned:
                warnings.simplefilter("always")
                asyncio.run(scenario)
                gc.collect()  # Makes a forgotten task or coroutine complain now.
            self.said.extend(str(warning.message) for warning in warned)
            self.clean()
        finally:
            gc.unfreeze()
            WRITTEN = None

    def clean(self) -> None:
        out, err = self.capfd.readouterr()
        for text in (*self.said, out, err):
            assert not [mark for mark in MARKS if mark in text]
        # The one thing that may leave is the fixed alert or highlight text.
        assert set(self.pings) <= {link_health.ALERT.encode(), link_health.PING.encode()}
        assert WRITTEN == []


@pytest.fixture
def watch(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> Watch:
    seen = Watch(capfd)
    # A first import inside a scenario would otherwise write its bytecode, which is not a leak.
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.setattr(logging.Logger, "isEnabledFor", lambda self, level: True)
    monkeypatch.setattr(logging.Logger, "handle", lambda self, record: seen.log(record))
    monkeypatch.setattr(sys, "unraisablehook", lambda args: seen.raised(args.exc_value))
    monkeypatch.setattr(threading, "excepthook", lambda args: seen.raised(args.exc_value))
    return seen


def line(value: object) -> bytes:
    return json.dumps(value).encode() + b"\n"


def reply(**fields: object) -> Reply:
    return lambda request_id: [line({"jsonrpc": "2.0", "id": request_id, **fields})]


def notification(envelope: object, **changes: object) -> bytes:
    params = {"subscription": 0, "result": {"account": str(OWNER), "envelope": envelope}}
    return line({"jsonrpc": "2.0", "method": "receive", "params": params, **changes})


def around(answer: Reply, *after: bytes, before: Sequence[bytes] = ()) -> Reply:
    """The answer with more frames in front of it and behind it."""
    return lambda request_id: [*before, *answer(request_id), *after]


SENT = {
    "timestamp": 1,
    "results": [{"type": "SUCCESS", "recipientAddress": {"uuid": str(OWNER)}}],
}
ANSWERS: dict[str, Reply] = {
    "listAccounts": reply(result=[{"aci": str(OWNER), "number": OWNER_NUMBER}]),
    # Of each: one good row, one that loses its name and three that are left out.
    "listContacts": reply(
        result=[
            {"uuid": OTHER, "number": NUMBER, "name": CANARY},
            {"uuid": OTHER, "number": NUMBER, "name": [CANARY]},
            {"uuid": None, "number": NUMBER, "name": CANARY},
            {"uuid": [CANARY, OTHER], "number": NUMBER},
            CANARY,
        ]
    ),
    "listGroups": reply(
        result=[
            {"id": GROUP_ID, "name": CANARY},
            {"id": GROUP_ID, "name": [CANARY]},
            {"id": None, "name": CANARY},
            {"id": [CANARY]},
            CANARY,
        ]
    ),
    "subscribeReceive": reply(result=0),
    "unsubscribeReceive": reply(result={}),
    "send": reply(result=SENT),
}


@dataclass
class Script:
    """What the fake daemon says instead of, or after, a normal answer."""

    answers: dict[str, Reply] = field(default_factory=dict)
    pushed: list[bytes] = field(default_factory=list)  # Follows the subscription.
    hang_up: bool = False  # Close the socket after the pushed frames.
    pause: float = 0  # Before the pushed frames.
    after: Callable[[], Awaitable[list[bytes]]] | None = None  # More frames, before hanging up.
    greeting: list[bytes] = field(default_factory=list)  # Sent before any request.


@asynccontextmanager
async def daemon(path: Path, script: Script) -> AsyncIterator[None]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            for chunk in script.greeting:
                writer.write(chunk)
            while request := await reader.readline():
                frame = json.loads(request)
                method = frame["method"]
                for chunk in script.answers.get(method, ANSWERS[method])(frame["id"]):
                    if chunk == CLOSE:
                        return
                    writer.write(chunk)
                if method == "subscribeReceive":
                    await asyncio.sleep(script.pause)
                    for chunk in script.pushed:
                        writer.write(chunk)
                    if script.after is not None:
                        for chunk in await script.after():
                            writer.write(chunk)
                    if script.hang_up:
                        return
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    server = await asyncio.start_unix_server(handle, path=path)
    async with server:
        yield


def client_for(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://gateway")


@asynccontextmanager
async def serving(app: Any) -> AsyncIterator[httpx2.AsyncClient]:
    """The app as the server runs it: started before the first request and shut down after."""
    # The transport alone never runs the lifespan.
    async with app.router.lifespan_context(app), client_for(app) as client:
        yield client


async def leave_one_waiting(client: httpx2.AsyncClient, adapter: SignalAdapter) -> None:
    """The relay is away, so from here on a message for it waits in the gateway's memory."""
    path = adapter._socket_path
    adapter._socket_path = path.with_name("earlier.sock")
    async with daemon(
        adapter._socket_path, Script(pushed=[notification(TO_SELF[0])], hang_up=True)
    ):
        response = await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
        assert response.text == ""
    adapter._socket_path = path


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def states(client: httpx2.AsyncClient, watch: Watch) -> None:
    for route in ("/metrics", "/healthz"):
        watch.answered(await client.get(route))


def message(timestamp: int = STAMP, /, **fields: object) -> Json:
    attachment = {"contentType": "application/pdf", "filename": CANARY, "caption": CANARY}
    # The quote names someone too.
    quote = {"id": 1, "authorUuid": OTHER, "authorNumber": NUMBER, "text": CANARY}
    said = {"message": CANARY, "attachments": [attachment], "quote": quote}
    return {"timestamp": timestamp, **said, **fields}


# Every envelope names its sender in each way Signal has, so that each of them is in reach.
def inbound(**fields: object) -> Json:
    sender = {"source": NUMBER, "sourceUuid": OTHER, "sourceNumber": NUMBER, "sourceName": CANARY}
    return {**sender, "timestamp": STAMP, **fields}


def own(**fields: object) -> Json:
    sender = {"source": str(OWNER), "sourceUuid": str(OWNER), "sourceNumber": OWNER_NUMBER}
    return {**sender, "sourceName": CANARY, "timestamp": STAMP, **fields}


def synced(**sent: object) -> Json:
    return own(syncMessage={"sentMessage": sent})


GROUP = {"groupId": GROUP_ID, "groupName": CANARY}
EDIT = {"targetSentTimestamp": STAMP, "dataMessage": message()}
TO_OTHER = {"destination": NUMBER, "destinationUuid": OTHER, "destinationNumber": NUMBER}

# Passed to ingest, which is where the allowlist applies.
FORWARDED = [
    inbound(dataMessage=message()),
    inbound(dataMessage=message(), source=None, sourceNumber=None),
    inbound(dataMessage=message(), source=None),
    inbound(dataMessage=message(groupInfo=GROUP)),
    inbound(dataMessage=message(reaction={"emoji": CANARY})),
    inbound(dataMessage=message(remoteDelete={"timestamp": STAMP})),
    inbound(editMessage=EDIT),
    inbound(storyMessage={"textAttachment": {"text": CANARY}}),
    inbound(callMessage={"offerMessage": {"opaque": CANARY}}),
    inbound(typingMessage={"groupId": CANARY}),
    inbound(receiptMessage={"note": CANARY}),
    synced(**message(**TO_OTHER)),
    synced(**message(groupInfo=GROUP)),
    synced(editMessage=EDIT, **TO_OTHER),
    own(dataMessage=message(groupInfo=GROUP)),
]
# Note to Self, which only the relay reads. The quoted text is cut off.
TO_SELF = [
    own(dataMessage=message()),
    own(dataMessage=message(quote={"id": 0, "authorUuid": OTHER, "text": CANARY}), sourceDevice=0),
    own(dataMessage=message(quote={"id": 1, "authorUuid": CANARY}), sourceDevice=2),
    own(dataMessage=message(quote={"id": CANARY, "authorUuid": OTHER}), sourceDevice=CANARY),
    synced(**message(destinationUuid=str(OWNER))),
    own(dataMessage=message(quote=None)),
]
# None of these is passed on by the subscription or by `classify`.
DROPPED: list[object] = [
    CANARY,
    [CANARY],
    {},
    inbound(dataMessage=message(), sourceUuid=CANARY),
    inbound(dataMessage=message(), sourceUuid=[CANARY]),
    inbound(dataMessage=message(), sourceUuid=f"{{{OTHER}}}"),
    inbound(dataMessage=message(), typingMessage={"groupId": CANARY}),
    inbound(dataMessage=message(), destinationUuid=OTHER),
    inbound(dataMessage=message(), sourceNumber=CANARY),
    inbound(dataMessage=message(), sourceNumber=[CANARY]),
    inbound(dataMessage=message(), sourceNumber=OWNER_NUMBER),
    own(dataMessage=message(), sourceNumber=NUMBER),
    inbound(dataMessage=message(), sourceNumber=None),
    inbound(dataMessage=message(), source=CANARY),
    inbound(dataMessage=message(), source=[CANARY]),
    inbound(dataMessage=CANARY),
    inbound(syncMessage={"sentMessage": message(**TO_OTHER)}),
    own(syncMessage={"sentMessage": message(**TO_OTHER), "readMessages": CANARY}),
    synced(editMessage=EDIT, message=CANARY, **TO_OTHER),
    synced(editMessage={**EDIT, "targetSentTimestamp": CANARY}, **TO_OTHER),
    synced(editMessage={**EDIT, "extra": CANARY}, **TO_OTHER),
    synced(editMessage={**EDIT, "dataMessage": message(**TO_OTHER)}, **TO_OTHER),
    synced(**message(groupInfo=GROUP, **TO_OTHER)),
    synced(**message()),
    synced(**message(destinationUuid=CANARY)),
    synced(**message(**{**TO_OTHER, "destinationNumber": CANARY})),
    synced(**message(destinationUuid=str(OWNER), destinationNumber=NUMBER)),
    inbound(editMessage={**EDIT, "extra": CANARY}),
    inbound(editMessage={**EDIT, "targetSentTimestamp": CANARY}),
    inbound(dataMessage=message(**TO_OTHER)),
    inbound(dataMessage=message(0)),
    inbound(dataMessage=message(typingMessage=CANARY)),
    inbound(dataMessage=message(groupInfo={"groupName": CANARY})),
    own(storyMessage={"textAttachment": {"text": CANARY}}),
    own(dataMessage=message(viewOnce=True)),
    own(dataMessage=message(message=[CANARY])),
    own(dataMessage={"timestamp": STAMP, "attachments": [{"filename": CANARY}]}),
    own(editMessage=EDIT),
]


# A message of which only the first part has arrived: it stays unread, whatever is awaited.
ARRIVING = notification(FORWARDED[0])[:-5]


def test_every_kind_of_message_passes_through_without_a_trace(tmp_path: Path, watch: Watch) -> None:
    async def run() -> None:
        path = tmp_path / "signal.sock"
        frames = [*FORWARDED, *DROPPED, *TO_SELF]
        script = Script(
            answers={"listGroups": around(ANSWERS["listGroups"], ARRIVING)},
            pushed=[notification(frame) for frame in frames],
            hang_up=True,
        )
        async with daemon(path, script):
            app = create_app(SignalAdapter(path, OWNER), TOKENS, verify_owner_on_startup=True)
            async with serving(app) as client:
                # The self stream ends with the ingest stream, so it has to be open first.
                waiting = asyncio.create_task(
                    client.get("/events/self", headers=bearer(TOKENS.self_stream))
                )
                await asyncio.sleep(0.05)
                ingest = await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
                selves = await asyncio.wait_for(waiting, 5)
                listed = await client.get("/conversations", headers=bearer(TOKENS.ingest))
                ping = await client.post("/ping", content=CANARY, headers=bearer(TOKENS.send))
                assert ping.status_code == 204  # No topic, so nothing to publish.
                await states(client, watch)
        # The messages did go through: this is the gateway's job, not a leak.
        rows = ingest.text.splitlines()
        assert len(rows) == len(FORWARDED) and all(CANARY in row for row in rows)
        rows = selves.text.splitlines()
        assert len(rows) == len(TO_SELF) and all(CANARY in row for row in rows)
        assert [(row["type"], row["name"]) for row in listed.json()] == [
            ("direct", CANARY),
            ("direct", ""),
            ("group", CANARY),
            ("group", ""),
        ]

    watch.run(run())
    assert watch.events == ["signal_stream_ended"]


def test_a_full_self_queue_drops_messages_without_a_trace(tmp_path: Path, watch: Watch) -> None:
    async def run() -> None:
        path = tmp_path / "signal.sock"
        pushed = [notification(TO_SELF[0])] * (MAX_HELD + 2)
        async with daemon(path, Script(pushed=pushed, hang_up=True)):
            app = create_app(SignalAdapter(path, OWNER), TOKENS, verify_owner_on_startup=True)
            async with serving(app) as client:
                await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
                await states(client, watch)
            # Shut down with the queue still full.

    watch.run(run())
    assert watch.events.count("self_message_dropped") == 2


def receive_params(received: object, subscription: object = 0) -> Json:
    return {"subscription": subscription, "result": received}


def result(received: object) -> bytes:
    return notification(FRAME, params=receive_params(received))


FRAME = inbound(dataMessage=message())
BROKEN = "Signal connection closed or sent an invalid frame"
INVALID = "Invalid Signal frame"
STRAY = "Unexpected Signal subscription frame"
RECEIVE = "Signal receive failed"

# What can arrive once the subscription is open, and what the adapter says about it.
BAD_FRAMES: dict[str, tuple[list[bytes], str]] = {
    "not JSON": ([f'{{"text": {CANARY}\n'.encode()], BROKEN),
    "not UTF-8": ([b"\xff" + CANARY.encode() + b"\n"], BROKEN),
    "duplicate key": ([f'{{"{CANARY}": 1, "{CANARY}": 2}}\n'.encode()], BROKEN),
    "not a number": ([f'{{"{CANARY}": NaN}}\n'.encode()], BROKEN),
    "infinite number": ([f'{{"{CANARY}": 1e999}}\n'.encode()], BROKEN),
    "endless number": ([f'{{"{CANARY}": {"9" * 5000}}}\n'.encode()], BROKEN),
    "nested too deep": ([f'["{CANARY}",{"[" * 500_000}\n'.encode()], BROKEN),
    "cut off": ([notification(FRAME)[:-5], CLOSE], BROKEN),
    "too long": ([CANARY.encode() + b"x" * MAX_FRAME], BROKEN),
    "not an object": ([line([FRAME])], INVALID),
    "wrong protocol": ([notification(FRAME, jsonrpc=CANARY)], INVALID),
    "not a notification": ([notification(FRAME, method=CANARY)], STRAY),
    "has an id": ([notification(FRAME, id=CANARY)], STRAY),
    "other subscription": (
        [notification(FRAME, params=receive_params({"envelope": FRAME}, CANARY))],
        STRAY,
    ),
    "unknown subscription": (
        [notification(FRAME, params=receive_params({"envelope": FRAME}, 7))],
        STRAY,
    ),
    "params not an object": ([notification(FRAME, params=CANARY)], STRAY),
    "result not an object": ([result(CANARY)], RECEIVE),
    "other account": ([result({"account": CANARY, "envelope": FRAME})], RECEIVE),
    "account not text": ([result({"account": [CANARY], "envelope": FRAME})], RECEIVE),
    "receive exception": (
        [result({"account": str(OWNER), "envelope": FRAME, "exception": {"message": CANARY}})],
        RECEIVE,
    ),
}


# Frames that are well formed enough to be held until the subscription is answered.
HELD = ["other subscription", "unknown subscription", "params not an object"]
HELD += [name for name, (_, said) in BAD_FRAMES.items() if said == RECEIVE]


# Whether link health is on, and then how the ntfy server answers. It is off without a topic.
LINK_HEALTH = {"link health off": None, "alert sent": 200, "alert failed": 500}


def health_for(
    monkeypatch: pytest.MonkeyPatch, watch: Watch, ntfy: int | None
) -> link_health.LinkHealth | None:
    if ntfy is None:
        return None
    fake_ntfy(monkeypatch, watch, ntfy)
    return link_health.LinkHealth(60, TOPIC)


@pytest.mark.parametrize("ntfy", LINK_HEALTH.values(), ids=LINK_HEALTH)
@pytest.mark.parametrize(
    "name,when",
    [
        *((name, "once open") for name in BAD_FRAMES),
        *((name, "early") for name in HELD),
        *((name, "last") for name in BAD_FRAMES),
    ],
)
def test_a_bad_frame_ends_the_stream_without_a_trace(
    name: str,
    when: str,
    ntfy: int | None,
    tmp_path: Path,
    watch: Watch,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad, said = BAD_FRAMES[name]
    health = health_for(monkeypatch, watch, ntfy)

    async def run() -> None:
        path = tmp_path / "signal.sock"
        # A good message first, so that the stream is open and carrying text when it breaks, and
        # one behind the bad frame, which is still unread then.
        behind = [] if CLOSE in bad else [notification(FRAME)]
        frames = [notification(FRAME), *bad, *behind]
        # Unsubscribing and closing fail too if Signal has closed the socket.
        carrying = Script(pushed=frames, hang_up=when == "last" or CLOSE in bad)
        if when == "early":  # Then the one behind is held too, and part of another is unread.
            opened = around(ANSWERS["subscribeReceive"], ARRIVING, before=frames)
            carrying = answering("subscribeReceive", opened)
        async with daemon(path, carrying), asyncio.timeout(10):
            adapter = SignalAdapter(path, OWNER)
            with pytest.raises(SignalUnavailable) as error:
                async for _ in adapter.events():
                    pass
            assert str(error.value) == said
            watch.raised(error.value)
            async with serving(create_app(adapter, TOKENS, health)) as client:
                response = await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
                assert len(response.text.splitlines()) == 1
                await states(client, watch)

    watch.run(run())
    assert watch.events == ["signal_stream_ended", *["link_alert_failed"] * (ntfy == 500)]
    assert watch.pings == [link_health.ALERT.encode()] * (health is not None)


def answering(method: str, answer: Reply) -> Script:
    return Script(answers={method: answer})


def raw(*frames: bytes) -> Reply:
    return lambda request_id: list(frames)


UNANSWERED = "Signal request did not complete"
REJECTED = "Signal rejected the configured operation"
UNEXPECTED = "Unexpected notification from Signal"
UNCONFIRMED = "Signal did not confirm one self delivery"
OWNERS = {"aci": str(OWNER)}
STRANGER = {"aci": OTHER, "number": NUMBER, "name": CANARY}

# Each operation, and the requests it makes in turn.
OPERATIONS = {
    "verify": ["listAccounts"],
    "events": ["listAccounts", "subscribeReceive"],
    "conversations": ["listAccounts", "listContacts", "listGroups"],
    "send": ["listAccounts", "send"],
}


def wrong_id(request_id: object) -> Reply:
    return raw(line({"jsonrpc": "2.0", "id": request_id, "result": FRAME}))


# Answers that fail any request, and what the adapter says. The test adds the messages that
# surround the answer, so that every place that can hold one does.
ANY_REQUEST: dict[str, tuple[Reply, str]] = {
    # The broken frames above, now instead of the answer.
    **{
        name: (raw(*frames), said)
        for name, (frames, said) in BAD_FRAMES.items()
        if said in (BROKEN, INVALID)
    },
    "id not a number": (wrong_id(CANARY), "Invalid Signal response"),
    "id of another request": (wrong_id(7), "Invalid Signal response"),
    "result and error": (reply(result=FRAME, error=FRAME), "Invalid Signal response"),
    "answer with a method": (reply(result=FRAME, method=CANARY), "Invalid Signal response"),
    "refused": (reply(error={"message": CANARY, "data": FRAME}), REJECTED),
    "never answered": (raw(), UNANSWERED),
}

NOT_ONE_ACCOUNT = "Expected exactly one account in the Signal daemon"
BAD_NUMBER = "Signal daemon returned an invalid owner number"
NOT_SUBSCRIBED = "Invalid Signal subscription"
NOT_LISTED = "Invalid Signal conversation listing"
NOT_DELIVERED = "Signal did not confirm self delivery"
EARLY = notification(FRAME)
# Answers that fail only the request they are for.
ONE_REQUEST: dict[str, dict[str, tuple[Reply, str]]] = {
    "listAccounts": {
        "message instead": (raw(EARLY), UNEXPECTED),
        "not a list": (reply(result=FRAME), NOT_ONE_ACCOUNT),
        "second account": (reply(result=[OWNERS, STRANGER]), NOT_ONE_ACCOUNT),
        "wrong account": (
            reply(result=[STRANGER]),
            "Signal daemon account does not match the configured owner",
        ),
        "bad number": (reply(result=[{**OWNERS, "number": CANARY}]), BAD_NUMBER),
        "number not text": (reply(result=[{**OWNERS, "number": [CANARY]}]), BAD_NUMBER),
    },
    "subscribeReceive": {
        "not a number": (reply(result=CANARY), NOT_SUBSCRIBED),
        "negative": (reply(result=-1), NOT_SUBSCRIBED),
        "message with an id": (raw(notification(FRAME, id=1)), UNEXPECTED),
        "too many messages": (raw(*[EARLY] * (BUFFERED_FRAMES + 1)), UNEXPECTED),
    },
    "listContacts": {
        "message instead": (raw(EARLY), UNEXPECTED),
        "message behind": (around(ANSWERS["listContacts"], EARLY), UNEXPECTED),
        "not a list": (reply(result=FRAME), NOT_LISTED),
    },
    "listGroups": {
        "message instead": (raw(EARLY), UNEXPECTED),
        "not a list": (reply(result=FRAME), NOT_LISTED),
    },
    "send": {
        "message instead": (raw(EARLY), UNEXPECTED),
        "unconfirmed": (reply(result=FRAME), UNCONFIRMED),
        "odd results": (reply(result={"timestamp": 1, "results": FRAME}), UNCONFIRMED),
        "two results": (reply(result={**SENT, "results": [CANARY, FRAME]}), UNCONFIRMED),
        "odd timestamp": (reply(result={"timestamp": CANARY, "results": [FRAME]}), UNCONFIRMED),
        "another outcome": (
            reply(
                result={
                    **SENT,
                    "results": [
                        {"type": CANARY, "recipientAddress": {"uuid": OTHER, "number": NUMBER}}
                    ],
                }
            ),
            NOT_DELIVERED,
        ),
        "another recipient": (
            reply(
                result={
                    **SENT,
                    "results": [
                        {"type": "SUCCESS", "recipientAddress": {"uuid": OTHER, "number": NUMBER}}
                    ],
                }
            ),
            NOT_DELIVERED,
        ),
    },
}

# Every bad answer to every request of every operation: (operation, request, answer, message).
BAD_ANSWERS: dict[str, tuple[str, str, Reply, str]] = {
    f"{operation}, {method}: {name}": (operation, method, answer, said)
    for operation, methods in OPERATIONS.items()
    for method in methods
    for name, (answer, said) in {**ANY_REQUEST, **ONE_REQUEST[method]}.items()
} | {
    # Signal is gone by the time the next request is written.
    f"{operation}, {methods[1]}: closed before it": (
        operation,
        "listAccounts",
        around(ANSWERS["listAccounts"], ARRIVING, CLOSE),
        UNANSWERED,
    )
    for operation, methods in OPERATIONS.items()
    if len(methods) > 1
}


def surrounded(answer: Reply, method: str) -> Reply:
    """Whole messages come first, where Signal may send them, and one is still arriving behind."""
    before = [EARLY] if method.endswith("subscribeReceive") else []
    return around(answer, ARRIVING, before=before)


@pytest.mark.parametrize(
    "name,ntfy",
    [
        pytest.param(name, ntfy, id=f"{name}, {setting}" if operation == "events" else name)
        for name, (operation, _, _, said) in BAD_ANSWERS.items()
        for setting, ntfy in LINK_HEALTH.items()
        # Nothing else uses link health, and a time-out has nothing in it to give away.
        if ntfy is None or (operation == "events" and said != UNANSWERED)
    ],
)
def test_a_bad_answer_fails_without_a_trace(
    name: str, ntfy: int | None, tmp_path: Path, watch: Watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    operation, method, answer, said = BAD_ANSWERS[name]
    script = answering(method, surrounded(answer, method))
    if said == NOT_LISTED and method == "listContacts":  # Looked at once both have arrived.
        script = answering("listGroups", around(ANSWERS["listGroups"], ARRIVING))
        script.answers[method] = answer
    health = health_for(monkeypatch, watch, ntfy)
    if said == UNANSWERED:
        monkeypatch.setattr(signal, "TIMEOUT", 0.25)

    async def call(adapter: SignalAdapter) -> None:
        if operation == "verify":
            await adapter.verify_owner()
        elif operation == "conversations":
            await adapter.list_conversations()
        elif operation == "send":
            await adapter.send_self(CANARY)
        else:
            async for _ in adapter.events():
                pass

    async def run() -> None:
        path = tmp_path / "signal.sock"
        async with daemon(path, script), asyncio.timeout(10):
            adapter = SignalAdapter(path, OWNER)
            if health is None:  # The adapter alone does the same with it.
                with pytest.raises(SignalUnavailable) as error:
                    await call(adapter)
                assert str(error.value) == said
                watch.raised(error.value)

            app = create_app(adapter, TOKENS, health, verify_owner_on_startup=operation == "verify")
            if operation == "verify":
                with pytest.raises(SignalUnavailable) as startup:
                    async with app.router.lifespan_context(app):
                        pass
                watch.raised(startup.value)
                async with client_for(app) as client:
                    await states(client, watch)
                return
            async with serving(app) as client:
                await leave_one_waiting(client, adapter)
                if health is not None:
                    health.received()  # So that the next failure alerts again.
                watch.events.clear()
                watch.pings.clear()
                if operation == "events":
                    response = await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
                    assert response.text == ""
                else:
                    if operation == "send":
                        response = await client.post(
                            "/self-message", json={"text": CANARY}, headers=bearer(TOKENS.send)
                        )
                        assert (NOT_SENT in response.headers) == isinstance(
                            error.value, SignalNotReached
                        )
                    else:
                        response = await client.get("/conversations", headers=bearer(TOKENS.ingest))
                    assert response.status_code == 503
                    watch.answered(response)
                await states(client, watch)

    watch.run(run())
    logged = {
        "verify": ["signal_owner_unverified"],
        "events": ["signal_stream_ended", *["link_alert_failed"] * (ntfy == 500)],
    }
    assert watch.events == logged.get(operation, [])
    assert watch.pings == [link_health.ALERT.encode()] * (health is not None)


@pytest.mark.parametrize(
    "operation,method",
    [(operation, method) for operation, methods in OPERATIONS.items() for method in methods]
    + [("send", "the body")],
)
def test_a_request_that_is_cancelled_leaves_no_trace(
    operation: str, method: str, tmp_path: Path, watch: Watch
) -> None:
    """The server stops while a request waits for Signal, or for the rest of its body."""
    routes = {
        "events": ("GET", "/events/ingest", TOKENS.ingest),
        "conversations": ("GET", "/conversations", TOKENS.ingest),
        "send": ("POST", "/self-message", TOKENS.send),
    }

    async def run() -> None:
        path = tmp_path / "signal.sock"
        asked = asyncio.Event()

        def silence(_request_id: int) -> list[bytes]:
            asked.set()
            return []

        script = answering(method, surrounded(silence, method))
        text = f'{{"text": "{CANARY}"}}'.encode()
        parts: list[Message] = [
            {"type": "http.request", "body": text, "more_body": method == "the body"}
        ]

        async def receive() -> Message:
            if parts and operation == "send":
                return parts.pop()
            if method == "the body":
                asked.set()
            await asyncio.Event().wait()
            raise AssertionError("Unexpected wakeup")

        async def send(sent: Message) -> None:
            assert not sent.get("body")

        async with daemon(path, script), asyncio.timeout(10):
            adapter = SignalAdapter(path, OWNER)
            app = create_app(adapter, TOKENS, verify_owner_on_startup=operation == "verify")

            async def use() -> None:
                if operation == "verify":
                    async with app.router.lifespan_context(app):
                        raise AssertionError("Started without an owner")
                verb, route, token = routes[operation]
                scope = {**stream_scope("ingest", token), "method": verb, "path": route}
                await app(scope, receive, send)

            if operation != "verify":  # Nothing can wait before the start.
                async with client_for(app) as client:
                    await leave_one_waiting(client, adapter)
            using = asyncio.create_task(use())
            await asked.wait()
            await asyncio.sleep(0.05)  # Until the messages around the answer are in.
            using.cancel()
            with pytest.raises(asyncio.CancelledError) as error:
                await using
            watch.raised(error.value)

    watch.run(run())


CLOSING = {**ANY_REQUEST, **ONE_REQUEST["subscribeReceive"]}


@pytest.mark.parametrize("name", [*CLOSING, "hang up"])
def test_a_subscription_that_closes_badly_leaves_no_trace(
    name: str, tmp_path: Path, watch: Watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad message ends the stream while others are held and Signal then fails to unsubscribe."""
    monkeypatch.setattr(signal, "TIMEOUT", 0.25)
    frames = [*BAD_FRAMES["other account"][0], notification(FRAME)]
    opened = around(ANSWERS["subscribeReceive"], before=frames)
    script = answering("subscribeReceive", opened)
    if name == "hang up":  # Closing the connection fails too.
        script = replace(script, pushed=[ARRIVING], hang_up=True)
    else:
        answer, _ = CLOSING[name]
        script.answers["unsubscribeReceive"] = surrounded(answer, "unsubscribeReceive")

    async def run() -> None:
        path = tmp_path / "signal.sock"
        async with daemon(path, script), asyncio.timeout(10):
            adapter = SignalAdapter(path, OWNER)
            with pytest.raises(SignalUnavailable) as error:
                async for _ in adapter.events():
                    pass
            assert str(error.value) == RECEIVE
            watch.raised(error.value)
            async with serving(create_app(adapter, TOKENS)) as client:
                response = await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
                assert response.text == ""
                await states(client, watch)

    watch.run(run())


def test_a_message_that_arrives_before_any_request_leaves_no_trace(
    tmp_path: Path, watch: Watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = asyncio.open_unix_connection

    async def busy(*arguments: Any, **options: Any) -> Any:
        connected = await connect(*arguments, **options)
        await asyncio.sleep(0.05)  # Other work goes first, so the message is already there.
        return connected

    monkeypatch.setattr(asyncio, "open_unix_connection", busy)

    async def run() -> None:
        path = tmp_path / "signal.sock"
        async with daemon(path, Script(greeting=[notification(FRAME)] * 2)), asyncio.timeout(10):
            with pytest.raises(SignalNotReached, match=UNEXPECTED) as error:
                await SignalAdapter(path, OWNER).verify_owner()
            watch.raised(error.value)

    watch.run(run())


def test_a_delivered_self_message_leaves_no_trace(tmp_path: Path, watch: Watch) -> None:
    async def run() -> None:
        path = tmp_path / "signal.sock"
        script = answering("send", around(ANSWERS["send"], ARRIVING))
        async with daemon(path, script), asyncio.timeout(10):
            app = create_app(SignalAdapter(path, OWNER), TOKENS, verify_owner_on_startup=True)
            async with serving(app) as client:
                response = await client.post(
                    "/self-message", json={"text": CANARY}, headers=bearer(TOKENS.send)
                )
                assert response.status_code == 200
                assert response.json() == {"timestamp": 1}
                watch.answered(response)
                await states(client, watch)

    watch.run(run())


@pytest.mark.parametrize(
    "chunks,status",
    [
        ([f'{{"text": "{CANARY}", "recipient": "{CANARY}"}}'.encode()], 422),
        ([f'{{"text": {CANARY}'.encode()], 422),
        ([b"\xff" + CANARY.encode()], 422),
        ([CANARY.encode() * MAX_BODY], 413),
        ([CANARY.encode(), CANARY.encode() * MAX_BODY], 413),
        ([f'{{"text": "{CANARY}"}}'.encode()], 401),
    ],
    ids=["extra field", "not JSON", "not UTF-8", "too large", "grows too large", "wrong token"],
)
def test_a_refused_self_message_is_not_repeated(
    chunks: list[bytes], status: int, tmp_path: Path, watch: Watch
) -> None:
    async def body() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    async def run() -> None:
        app = create_app(SignalAdapter(tmp_path / "absent", OWNER), TOKENS)
        token = TOKENS.ingest if status == 401 else TOKENS.send
        async with serving(app) as client:
            response = await client.post("/self-message", content=body(), headers=bearer(token))
            assert response.status_code == status
            watch.answered(response)
            await states(client, watch)

    watch.run(run())


def test_a_sender_that_leaves_halfway_leaves_no_trace(tmp_path: Path, watch: Watch) -> None:
    async def run() -> None:
        adapter = SignalAdapter(tmp_path / "absent", OWNER)
        app = create_app(adapter, TOKENS)
        parts: list[Message] = [
            {"type": "http.request", "body": f'{{"text": "{CANARY}'.encode(), "more_body": True},
            {"type": "http.disconnect"},
        ]

        async def receive() -> Message:
            return parts.pop(0)

        async def send(sent: Message) -> None:
            watch.said.append(repr(sent))

        scope = {**stream_scope("self", TOKENS.send), "method": "POST", "path": "/self-message"}
        async with serving(app) as client:
            await leave_one_waiting(client, adapter)
            with pytest.raises(ClientDisconnect) as error:
                await app(scope, receive, send)
            watch.raised(error.value)
            assert parts == []
            await states(client, watch)

    watch.run(run())


def test_a_self_message_without_a_socket_leaves_no_trace(tmp_path: Path, watch: Watch) -> None:
    async def run() -> None:
        adapter = SignalAdapter(tmp_path / "absent", OWNER)
        with pytest.raises(SignalNotReached) as error:
            await adapter.send_self(CANARY)
        watch.raised(error.value)
        async with serving(create_app(adapter, TOKENS)) as client:
            response = await client.post(
                "/self-message", json={"text": CANARY}, headers=bearer(TOKENS.send)
            )
            assert response.status_code == 503
            assert response.headers[NOT_SENT] == "true"
            watch.answered(response)
            await states(client, watch)

    watch.run(run())


def test_a_request_the_adapter_refuses_to_build_leaves_no_trace(
    tmp_path: Path, watch: Watch
) -> None:
    # The app refuses such a text first, so only the adapter can be asked.
    async def run() -> None:
        path = tmp_path / "signal.sock"
        script = answering("listAccounts", around(ANSWERS["listAccounts"], ARRIVING))
        async with daemon(path, script), asyncio.timeout(10):
            with pytest.raises(ValueError) as error:
                await SignalAdapter(path, OWNER).send_self(CANARY * MAX_TEXT)
            watch.raised(error.value)

    watch.run(run())


def fake_ntfy(monkeypatch: pytest.MonkeyPatch, watch: Watch, status: int = 200) -> Any:
    """Answers for the ntfy server. Returns the client library that the gateway then uses."""

    def ntfy(request: httpx2.Request) -> httpx2.Response:
        watch.pings.append(request.content)
        # Raw, because the repr of the headers hides some values.
        watch.said.append(f"{request.method} {request.url} {request.headers.raw!r}")
        return httpx2.Response(status)

    client_class = httpx2.AsyncClient
    fake = SimpleNamespace(
        AsyncClient=lambda **options: client_class(transport=httpx2.MockTransport(ntfy), **options)
    )
    monkeypatch.setattr(link_health, "httpx2", fake)
    return fake


SEND = {"noteToSelf": True, "notifySelf": False, "message": CANARY}


@pytest.mark.parametrize(
    "method,params",
    [
        ("send", {**SEND, "extra": CANARY}),
        ("send", {**SEND, "noteToSelf": CANARY}),
        ("send", {**SEND, "notifySelf": CANARY}),
        ("send", {**SEND, "message": [CANARY]}),
        ("listContacts", SEND),
        ("unsubscribeReceive", SEND),
        ("unsubscribeReceive", {"subscription": CANARY}),
        ("unsubscribeReceive", {"subscription": -1}),
        (CANARY, SEND),
    ],
)
def test_a_malformed_request_leaves_no_trace(method: str, params: Json, watch: Watch) -> None:
    # No caller builds these, so they are handed over directly.
    async def run() -> None:
        with pytest.raises(ValueError) as error:
            signal.request_frame(1, method, params)
        watch.raised(error.value)

    watch.run(run())


@pytest.mark.parametrize("delivered", [True, False], ids=["ping sent", "ping failed"])
def test_a_silent_link_alerts_without_a_trace(
    delivered: bool, tmp_path: Path, watch: Watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_ntfy(monkeypatch, watch, 200 if delivered else 500)

    async def run() -> None:
        path = tmp_path / "signal.sock"
        frames = [notification(FRAME), notification(TO_SELF[0])]
        async with daemon(path, Script(pushed=frames, hang_up=True, pause=0.2)):
            health = link_health.LinkHealth(0.01, TOPIC)
            app = create_app(SignalAdapter(path, OWNER), TOKENS, health, ping_topic=TOPIC)
            async with serving(app) as client:
                response = await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
                assert CANARY in response.text
                ping = await client.post("/ping", content=CANARY, headers=bearer(TOKENS.send))
                assert ping.status_code == 204
                await states(client, watch)

    watch.run(run())
    # Silent, then ended, then the highlight ping.
    alert = link_health.ALERT.encode()
    assert watch.pings == [alert, alert, link_health.PING.encode()]
    failed = [event for event in watch.events if event.endswith("_failed")]
    assert failed == ([] if delivered else ["link_alert_failed"] * 2 + ["highlight_ping_failed"])


def stream_scope(stream: str, token: str) -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "path": f"/events/{stream}",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
        "query_string": b"",
        "scheme": "http",
        "root_path": "",
    }


async def refused_a_second_reader(
    client: httpx2.AsyncClient, stream: str, token: str, watch: Watch
) -> None:
    response = await client.get(f"/events/{stream}", headers=bearer(token))
    assert response.status_code == 409
    watch.answered(response)


def test_a_reader_that_goes_away_leaves_no_trace(
    tmp_path: Path, watch: Watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(signal, "TIMEOUT", 0.25)

    def early(request_id: int) -> list[bytes]:
        # Two that are dropped, and one for the self queue, so that it is not empty either.
        frames = [{}, DROPPED[-1], TO_SELF[0], FRAME, FRAME]
        return [notification(frame) for frame in frames] + ANSWERS["subscribeReceive"](request_id)

    # One early message is still buffered at the end, and others arrive while unsubscribing.
    script = Script(
        answers={
            "subscribeReceive": early,
            "unsubscribeReceive": raw(notification(FRAME), ARRIVING),
        }
    )

    async def run() -> None:
        path = tmp_path / "signal.sock"
        async with daemon(path, script), asyncio.timeout(10):
            app = create_app(SignalAdapter(path, OWNER), TOKENS)
            scope = stream_scope("ingest", TOKENS.ingest)

            async def receive() -> Message:
                await asyncio.Event().wait()
                raise AssertionError("Unexpected wakeup")

            async def send(sent: Message) -> None:
                if sent["type"] == "http.response.body" and sent.get("body"):
                    assert CANARY.encode() in sent["body"]
                    # The one moment with a message in hand and the link still up.
                    async with client_for(app) as client:
                        await refused_a_second_reader(client, "ingest", TOKENS.ingest, watch)
                        await states(client, watch)
                    raise OSError("Synthetic disconnect")

            async with app.router.lifespan_context(app):
                with pytest.raises(ClientDisconnect) as error:
                    await app(scope, receive, send)
                watch.raised(error.value)

    watch.run(run())


@pytest.mark.parametrize("alerts", [True, False], ids=["link health on", "link health off"])
def test_a_reader_that_hangs_up_between_messages_leaves_no_trace(
    alerts: bool, tmp_path: Path, watch: Watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last message is still in hand while the next one is awaited."""
    sent: list[bytes] = []

    async def run() -> None:
        path = tmp_path / "signal.sock"
        # One for the self queue, the last whole one, and one that is still arriving.
        frames = [notification(TO_SELF[0]), notification(FRAME), ARRIVING]
        async with daemon(path, Script(pushed=frames)), asyncio.timeout(10):
            health = link_health.LinkHealth(60, TOPIC) if alerts else None
            app = create_app(SignalAdapter(path, OWNER), TOKENS, health)
            delivered = asyncio.Event()

            async def receive() -> Message:
                await delivered.wait()
                await asyncio.sleep(0.05)  # Until the stream is waiting for the next one.
                return {"type": "http.disconnect"}

            async def send(message_sent: Message) -> None:
                if message_sent.get("body"):
                    sent.append(message_sent["body"])
                    delivered.set()

            async with serving(app) as client:
                await app(stream_scope("ingest", TOKENS.ingest), receive, send)
                await states(client, watch)

    watch.run(run())
    assert len(sent) == 1 and CANARY.encode() in sent[0]


# What comes once the alert is out. Then the link closes, unless the reader leaves.
AFTER_SILENCE = {
    "the reader leaves": [],
    "a message arrives": [notification(FRAME)],
    "the link drops halfway": [ARRIVING],
    "a frame is not JSON": BAD_FRAMES["not JSON"][0],
    "a frame is not UTF-8": BAD_FRAMES["not UTF-8"][0],
}


@pytest.mark.parametrize("ending", AFTER_SILENCE)
def test_a_link_that_falls_silent_after_a_message_leaves_no_trace(
    ending: str, tmp_path: Path, watch: Watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """How silence usually starts: the last message is in hand when the alert goes out."""
    fake_ntfy(monkeypatch, watch)
    sent: list[bytes] = []

    async def run() -> None:
        path = tmp_path / "signal.sock"
        silent = asyncio.Event()

        async def after() -> list[bytes]:
            await silent.wait()
            return AFTER_SILENCE[ending]

        script = Script(
            pushed=[notification(TO_SELF[0]), notification(FRAME)],
            after=after,
            hang_up=ending != "the reader leaves",
        )
        async with daemon(path, script), asyncio.timeout(10):
            health = link_health.LinkHealth(0.1, TOPIC)
            app = create_app(SignalAdapter(path, OWNER), TOKENS, health)

            async def receive() -> Message:
                while not (sent and watch.pings):
                    await asyncio.sleep(0.01)
                silent.set()
                if ending != "the reader leaves":
                    await asyncio.Event().wait()
                return {"type": "http.disconnect"}

            async def send(message_sent: Message) -> None:
                if message_sent.get("body"):
                    if not sent:
                        watch.pings.clear()  # Only an alert after the message counts.
                    sent.append(message_sent["body"])

            async with serving(app) as client:
                await app(stream_scope("ingest", TOKENS.ingest), receive, send)
                await states(client, watch)

    watch.run(run())
    assert len(sent) == (2 if ending == "a message arrives" else 1)
    assert link_health.ALERT.encode() in watch.pings


@pytest.mark.parametrize("alerts", [True, False], ids=["link health on", "link health off"])
def test_a_reader_that_leaves_before_the_stream_opens_leaves_no_trace(
    alerts: bool, tmp_path: Path, watch: Watch
) -> None:
    """Signal sent a message early and never answered the subscription."""

    async def run() -> None:
        path = tmp_path / "signal.sock"
        early = answering("subscribeReceive", raw(notification(FRAME), ARRIVING))
        async with daemon(path, early), asyncio.timeout(10):
            health = link_health.LinkHealth(60, TOPIC) if alerts else None
            app = create_app(SignalAdapter(path, OWNER), TOKENS, health)

            async def receive() -> Message:
                await asyncio.sleep(0.2)
                return {"type": "http.disconnect"}

            async def send(message_sent: Message) -> None:
                assert not message_sent.get("body")

            async with serving(app) as client:
                await app(stream_scope("ingest", TOKENS.ingest), receive, send)
                await states(client, watch)

    watch.run(run())


@pytest.mark.parametrize("alerts", [True, False], ids=["link health on", "link health off"])
def test_a_stream_that_simply_ends_leaves_no_trace(
    alerts: bool, tmp_path: Path, watch: Watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adapter always ends with an error, but the app also handles a plain end."""
    fake_ntfy(monkeypatch, watch)

    class Ending(SignalAdapter):
        async def events(self) -> AsyncGenerator[tuple[signal.Stream, Json], None]:
            yield "self", TO_SELF[0]
            yield "ingest", FRAME

    async def run() -> None:
        health = link_health.LinkHealth(60, TOPIC) if alerts else None
        app = create_app(Ending(tmp_path / "absent", OWNER), TOKENS, health)
        async with serving(app) as client:
            response = await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
            assert CANARY in response.text
            await states(client, watch)

    watch.run(run())
    assert watch.pings == ([link_health.ALERT.encode()] if alerts else [])


# An account without a number is allowed too.
@pytest.mark.parametrize("account", [OWNERS, {**OWNERS, "number": OWNER_NUMBER}])
def test_a_message_that_arrives_before_the_subscription_leaves_no_trace(
    account: Json, tmp_path: Path, watch: Watch
) -> None:
    """It waits unread behind the account answer while each operation starts."""

    accounts = around(reply(result=[account]), notification(FRAME))

    async def run() -> None:
        path = tmp_path / "signal.sock"
        script = replace(answering("listAccounts", accounts), hang_up=True)
        async with daemon(path, script), asyncio.timeout(10):
            app = create_app(SignalAdapter(path, OWNER), TOKENS, verify_owner_on_startup=True)
            async with serving(app) as client:
                ingest = await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
                assert CANARY in ingest.text
                for response in (
                    await client.get("/conversations", headers=bearer(TOKENS.ingest)),
                    await client.post(
                        "/self-message", json={"text": CANARY}, headers=bearer(TOKENS.send)
                    ),
                ):
                    assert response.status_code == 503
                    watch.answered(response)
                await states(client, watch)

    watch.run(run())


def test_held_self_messages_stay_in_memory_whatever_comes_next(
    tmp_path: Path, watch: Watch
) -> None:
    """The relay is away, so the queue is not empty while every route is used."""

    async def run() -> None:
        path = tmp_path / "signal.sock"
        pushed = [notification(TO_SELF[0]), notification(FRAME)]
        tokens = replace(TOKENS, discovery="example-discovery-" * 3)
        app = create_app(SignalAdapter(path, OWNER), tokens)
        async with serving(app) as client:

            async def use(status: int) -> None:
                listed = await client.get("/conversations", headers=bearer(str(tokens.discovery)))
                sent = await client.post(
                    "/self-message", json={"text": CANARY}, headers=bearer(TOKENS.send)
                )
                assert (listed.status_code, sent.status_code) == (status, status)
                refused = await client.post(
                    "/self-message", content=CANARY, headers=bearer(TOKENS.send)
                )
                assert refused.status_code == 422
                ping = await client.post("/ping", headers=bearer(TOKENS.send))
                assert ping.status_code == 204
                for response in (sent, refused, ping, *([listed] if status != 200 else [])):
                    watch.answered(response)
                for method, route in (
                    ("GET", "/events/ingest"),
                    ("GET", "/events/self"),
                    ("GET", "/conversations"),
                    ("POST", "/self-message"),
                    ("POST", "/ping"),
                ):
                    response = await client.request(method, route, headers=bearer("wrong"))
                    assert response.status_code == 401
                    watch.answered(response)
                await states(client, watch)

            async with daemon(path, Script(pushed=pushed, hang_up=True)), asyncio.timeout(10):
                for _ in range(2):  # The second time, the queue is not empty from the start.
                    await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
                await use(200)
            await use(503)  # Now Signal is gone.
            await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
            waiting = asyncio.create_task(
                client.get("/events/self", headers=bearer(TOKENS.self_stream))
            )
            await asyncio.sleep(0.05)
            await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
            held = await asyncio.wait_for(waiting, 5)
            assert len(held.text.splitlines()) == 2

    watch.run(run())


def test_a_self_reader_that_goes_away_leaves_no_trace(tmp_path: Path, watch: Watch) -> None:
    async def run() -> None:
        path = tmp_path / "signal.sock"
        frames = [notification(TO_SELF[0])] * 2  # One in hand, one still queued.
        async with daemon(path, Script(pushed=frames, hang_up=True)), asyncio.timeout(10):
            app = create_app(SignalAdapter(path, OWNER), TOKENS)

            async def receive() -> Message:
                await asyncio.Event().wait()
                raise AssertionError("Unexpected wakeup")

            async def send(message_sent: Message) -> None:
                if message_sent.get("body"):
                    assert CANARY.encode() in message_sent["body"]
                    async with client_for(app) as client:
                        await refused_a_second_reader(client, "self", TOKENS.self_stream, watch)
                    raise OSError("Synthetic disconnect")

            async with serving(app) as client:
                await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
                with pytest.raises(ClientDisconnect) as error:
                    await app(stream_scope("self", TOKENS.self_stream), receive, send)
                watch.raised(error.value)

    watch.run(run())


# A handle opened before a scenario starts raises no event during it, so the start is watched
# in a fresh interpreter, where the import has not happened yet.
def opened_for_writing(code: str, environment: dict[str, str]) -> str:
    program = "\n".join(
        [
            "import sys",
            f"WRITES = {WRITES!r}",
            inspect.getsource(writing),
            "seen = []",
            "sys.addaudithook(lambda *event: seen.append(writing(*event)))",
            code,
            "print([target for target in seen if target is not None])",
        ]
    )
    # -B: a first import would otherwise write its bytecode.
    done = subprocess.run(
        [sys.executable, "-B", "-c", program],
        env={**os.environ, **environment},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


START = """
import asyncio
from relance.relay.gateway.app import from_env
app = from_env()
async def run():
    async with app.router.lifespan_context(app):
        pass
asyncio.run(run())
"""


@pytest.mark.parametrize("mode", ["simulator", "live"])  # Only live checks the owner on startup.
def test_starting_the_gateway_opens_nothing_for_writing(mode: str, tmp_path: Path) -> None:
    environment = {
        "RELANCE_DEPLOY_MODE": mode,
        "RELANCE_SIGNAL_SOCKET": str(tmp_path / "signal.sock"),
        "RELANCE_SIGNAL_OWNER_ACI": str(OWNER),
        "RELANCE_SIGNAL_NOTIFY_SELF": "false",
        "RELANCE_NTFY_HIGHLIGHTS": "true",
        "RELANCE_NTFY_TOPIC_URL": TOPIC,
    }
    for name, token in (
        ("INGEST", TOKENS.ingest),
        ("SELF", TOKENS.self_stream),
        ("SEND", TOKENS.send),
        ("DISCOVERY", "example-discovery-" * 3),
    ):
        (tmp_path / name).write_text(token)
        environment[f"RELANCE_GATEWAY_{name}_TOKEN_FILE"] = str(tmp_path / name)

    async def start() -> str:
        async with daemon(tmp_path / "signal.sock", Script()):
            return await asyncio.to_thread(opened_for_writing, START, environment)

    assert asyncio.run(start()) == "[]"
    # And it would see a handle or a database opened then.
    for code in ("open(PATH, 'a')", "import sqlite3\nsqlite3.connect(PATH)"):
        path = str(tmp_path / "kept")
        assert path in opened_for_writing(code.replace("PATH", repr(path)), {})


def test_the_watch_sees_every_way_out(
    tmp_path: Path, watch: Watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without this, an empty watch would pass for a clean gateway."""

    def caught() -> None:
        try:
            raise ValueError(CANARY)
        except ValueError:
            logging.getLogger("elsewhere").debug("fixed", exc_info=True)

    def database() -> None:
        with closing(sqlite3.connect(tmp_path / "frames.db")):
            pass

    async def forgotten() -> None:
        async def fail() -> None:
            raise RuntimeError(CANARY)

        task = asyncio.create_task(fail())
        await asyncio.wait({task})

    async def ping(topic: str = TOPIC, **options: Any) -> None:
        async with library.AsyncClient() as client:
            await client.post(topic, content=link_health.PING.encode(), **options)

    def failing(call: Callable[..., object], *arguments: object) -> Callable[[], None]:
        def way() -> None:
            with suppress(OSError):  # The event is raised before the call is refused.
                call(*arguments)

        return way

    absent = str(tmp_path / "absent")
    ways: list[Callable[[], object]] = [
        lambda: logging.getLogger("relance.relay.gateway.signal").debug("%s", CANARY.encode()),
        lambda: logging.getLogger("elsewhere").debug("fixed", extra={"frame": CANARY}),
        caught,
        lambda: print(CANARY),
        lambda: print(CANARY, file=sys.stderr),
        lambda: warnings.warn(CANARY, stacklevel=1),
        lambda: watch.raised(RuntimeError(CANARY)),
        lambda: watch.pings.append(CANARY.encode()),
        lambda: (tmp_path / "frame").write_bytes(b"anything"),
        database,
        lambda: (tmp_path / "a directory").mkdir(),
        failing(os.rename, absent, tmp_path / "renamed"),
        failing(os.replace, absent, tmp_path / "replaced"),
        lambda: (tmp_path / "symlink").symlink_to(absent),
        failing(os.link, absent, tmp_path / "linked"),
        failing(os.setxattr, absent, "user.note", b"anything"),
        lambda: subprocess.run(["true"], check=True),
        lambda: os.system("true"),  # noqa: S605, S607 - a fixed word, to raise the event.
        failing(os.execv, absent, ["absent"]),
        failing(os.posix_spawn, absent, ["absent"], {}),
    ]

    async def scenario(way: Callable[[], object]) -> None:
        way()

    library = fake_ntfy(monkeypatch, watch)
    watch.run(ping())  # A fixed text to the topic is the one thing that may leave.
    scenarios = [
        *(scenario(way) for way in ways),
        forgotten(),
        ping(headers={"Title": CANARY}),
        ping(headers={"Authorization": CANARY}),
        ping(params={"from": NUMBER}),
        ping(f"{TOPIC}/{CANARY}"),
    ]
    for scenario_run in scenarios:
        with pytest.raises(AssertionError):
            watch.run(scenario_run)
        watch.said.clear()
        watch.pings.clear()
