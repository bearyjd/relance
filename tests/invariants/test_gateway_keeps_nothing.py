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
from contextlib import asynccontextmanager, closing, nullcontext, suppress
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
MARKS = (CANARY, OTHER, NUMBER, str(STAMP))
TOKENS = GatewayTokens("example-ingest-" * 3, "example-self-" * 3, "example-send-" * 3)
GROUP_ID = f"group-{CANARY}"
TOPIC = "https://ntfy.example.test/topic"

Json = dict[str, Any]
Reply = Callable[[int], list[bytes]]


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
        try:
            with warnings.catch_warnings(record=True) as warned:
                warnings.simplefilter("always")
                asyncio.run(scenario)
                gc.collect()  # Makes a forgotten task or coroutine complain now.
            self.said.extend(str(warning.message) for warning in warned)
            self.clean()
        finally:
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
    # Of each: one good row, one that loses its name and two that are left out.
    "listContacts": reply(
        result=[
            {"uuid": OTHER, "number": NUMBER, "name": CANARY},
            {"uuid": OTHER, "name": [CANARY]},
            {"uuid": None, "number": NUMBER, "name": CANARY},
            CANARY,
        ]
    ),
    "listGroups": reply(
        result=[
            {"id": GROUP_ID, "name": CANARY},
            {"id": GROUP_ID, "name": [CANARY]},
            {"id": None, "name": CANARY},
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
    return {"timestamp": timestamp, "message": CANARY, "attachments": [attachment], **fields}


def inbound(**fields: object) -> Json:
    return {"sourceUuid": OTHER, "sourceName": CANARY, **fields}


def own(**fields: object) -> Json:
    return {"sourceUuid": str(OWNER), "sourceName": CANARY, **fields}


def synced(**sent: object) -> Json:
    return own(syncMessage={"sentMessage": sent})


GROUP = {"groupId": GROUP_ID, "groupName": CANARY}
EDIT = {"targetSentTimestamp": STAMP, "dataMessage": message()}
TO_OTHER = {"destinationUuid": OTHER}

# Passed to ingest, which is where the allowlist applies.
FORWARDED = [
    inbound(dataMessage=message()),
    inbound(dataMessage=message(), source=NUMBER, sourceNumber=NUMBER, timestamp=STAMP),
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
    own(dataMessage=message(quote={"id": 1, "authorUuid": OTHER, "text": CANARY})),
    own(dataMessage=message(quote={"id": 0, "authorUuid": OTHER, "text": CANARY}), sourceDevice=0),
    own(dataMessage=message(quote={"id": 1, "authorUuid": CANARY}), sourceDevice=2),
    synced(**message(destinationUuid=str(OWNER))),
]
# None of these is passed on by the subscription or by `classify`.
DROPPED: list[object] = [
    CANARY,
    [CANARY],
    {},
    {"sourceUuid": CANARY, "dataMessage": message()},
    {"sourceUuid": [CANARY], "dataMessage": message()},
    {"sourceUuid": OTHER.replace("-", ""), "dataMessage": message()},
    inbound(dataMessage=message(), typingMessage={"groupId": CANARY}),
    inbound(dataMessage=message(), destinationUuid=OTHER),
    inbound(dataMessage=message(), sourceNumber=CANARY),
    inbound(dataMessage=message(), sourceNumber=[CANARY]),
    inbound(dataMessage=message(), sourceNumber=OWNER_NUMBER),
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
    synced(**message(destinationNumber=CANARY, **TO_OTHER)),
    inbound(editMessage={**EDIT, "extra": CANARY}),
    inbound(editMessage={**EDIT, "targetSentTimestamp": CANARY}),
    inbound(dataMessage=message(**TO_OTHER)),
    inbound(dataMessage=message(0)),
    inbound(dataMessage=message(typingMessage=CANARY)),
    inbound(dataMessage=message(groupInfo={"groupName": CANARY})),
    own(storyMessage={"textAttachment": {"text": CANARY}}),
    own(dataMessage=message(viewOnce=True)),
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


def pushed(frame: bytes, *, hang_up: bool = False) -> Script:
    return Script(pushed=[frame], hang_up=hang_up)


def result(envelope: object) -> bytes:
    params = {"subscription": 0, "result": envelope}
    return line({"jsonrpc": "2.0", "method": "receive", "params": params})


FRAME = inbound(dataMessage=message())
BROKEN = "Signal connection closed or sent an invalid frame"
STRAY = "Unexpected Signal subscription frame"
RECEIVE = "Signal receive failed"

# What can arrive once the subscription is open, and what the adapter says about it.
BAD_FRAMES: dict[str, tuple[Script, str]] = {
    "not JSON": (pushed(f'{{"text": {CANARY}\n'.encode()), BROKEN),
    "not UTF-8": (pushed(b"\xff" + CANARY.encode() + b"\n"), BROKEN),
    "duplicate key": (pushed(f'{{"{CANARY}": 1, "{CANARY}": 2}}\n'.encode()), BROKEN),
    "not a number": (pushed(f'{{"{CANARY}": NaN}}\n'.encode()), BROKEN),
    "infinite number": (pushed(f'{{"{CANARY}": 1e999}}\n'.encode()), BROKEN),
    "endless number": (pushed(f'{{"{CANARY}": {"9" * 5000}}}\n'.encode()), BROKEN),
    "nested too deep": (pushed(f'["{CANARY}",{"[" * 500_000}\n'.encode()), BROKEN),
    "cut off": (pushed(notification(FRAME)[:-5], hang_up=True), BROKEN),
    "too long": (pushed(CANARY.encode() + b"x" * MAX_FRAME), BROKEN),
    "not an object": (pushed(line([CANARY])), "Invalid Signal frame"),
    "wrong protocol": (pushed(line({"jsonrpc": CANARY})), "Invalid Signal frame"),
    "not a notification": (pushed(notification(FRAME, method=CANARY)), STRAY),
    "has an id": (pushed(notification(FRAME, id=CANARY)), STRAY),
    "other subscription": (pushed(notification(FRAME, params={"subscription": CANARY})), STRAY),
    "unknown subscription": (
        pushed(notification(FRAME, params={"subscription": 7, "result": CANARY})),
        STRAY,
    ),
    "params not an object": (pushed(notification(FRAME, params=CANARY)), STRAY),
    "result not an object": (pushed(result(CANARY)), RECEIVE),
    "other account": (pushed(result({"account": CANARY, "envelope": FRAME})), RECEIVE),
    "receive exception": (
        pushed(result({"account": str(OWNER), "exception": {"message": CANARY}})),
        RECEIVE,
    ),
}


# Frames that are well formed enough to be held until the subscription is answered.
HELD = ["other subscription", "unknown subscription", "params not an object"]
HELD += [name for name, (_, said) in BAD_FRAMES.items() if said == RECEIVE]


@pytest.mark.parametrize(
    "name,early", [*((name, False) for name in BAD_FRAMES), *((name, True) for name in HELD)]
)
def test_a_bad_frame_ends_the_stream_without_a_trace(
    name: str, early: bool, tmp_path: Path, watch: Watch
) -> None:
    script, said = BAD_FRAMES[name]

    async def run() -> None:
        path = tmp_path / "signal.sock"
        # A good message first, so that the stream is open and carrying text when it breaks, and
        # one behind the bad frame, which is still unread then.
        behind = [] if script.hang_up else [notification(FRAME)]
        frames = [notification(FRAME), *script.pushed, *behind]
        carrying = replace(script, pushed=frames)
        if early:  # Then the one behind is held too, and part of another is unread.
            opened = around(ANSWERS["subscribeReceive"], ARRIVING, before=frames)
            carrying = answering("subscribeReceive", opened)
        async with daemon(path, carrying), asyncio.timeout(10):
            adapter = SignalAdapter(path, OWNER)
            with pytest.raises(SignalUnavailable) as error:
                async for _ in adapter.events():
                    pass
            assert str(error.value) == said
            watch.raised(error.value)
            async with serving(create_app(adapter, TOKENS)) as client:
                response = await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
                assert len(response.text.splitlines()) == 1
                await states(client, watch)

    watch.run(run())
    assert watch.events == ["signal_stream_ended"]


def answering(method: str, answer: Reply) -> Script:
    return Script(answers={method: answer})


def raw(*frames: bytes) -> Reply:
    return lambda request_id: list(frames)


UNANSWERED = "Signal request did not complete"
REJECTED = "Signal rejected the configured operation"
UNEXPECTED = "Unexpected notification from Signal"
UNCONFIRMED = "Signal did not confirm one self delivery"
OWNERS = {"aci": str(OWNER)}

# Answers that fail a request: the operation that meets them and what the adapter says. The test
# adds the messages that surround the answer, so that every place that can hold one does.
BAD_ANSWERS: dict[str, tuple[str, Script, str]] = {
    "message before the account": (
        "verify",
        answering("listAccounts", raw(notification(FRAME))),
        UNEXPECTED,
    ),
    "broken answer": ("verify", answering("listAccounts", raw(CANARY.encode() + b"\n")), BROKEN),
    "other id": (
        "verify",
        answering("listAccounts", raw(line({"jsonrpc": "2.0", "id": CANARY, "result": []}))),
        "Invalid Signal response",
    ),
    "other number": (
        "verify",
        answering("listAccounts", raw(line({"jsonrpc": "2.0", "id": 7, "result": CANARY}))),
        "Invalid Signal response",
    ),
    "result and error": (
        "verify",
        answering("listAccounts", reply(result=CANARY, error=CANARY)),
        "Invalid Signal response",
    ),
    "answer with a method": (
        "verify",
        answering("listAccounts", reply(result=CANARY, method=CANARY)),
        "Invalid Signal response",
    ),
    "accounts not a list": (
        "verify",
        answering("listAccounts", reply(result=CANARY)),
        "Expected exactly one account in the Signal daemon",
    ),
    "second account": (
        "verify",
        answering("listAccounts", reply(result=[OWNERS, {"aci": CANARY}])),
        "Expected exactly one account in the Signal daemon",
    ),
    "wrong account": (
        "verify",
        answering("listAccounts", reply(result=[{"aci": CANARY}])),
        "Signal daemon account does not match the configured owner",
    ),
    "bad owner number": (
        "verify",
        answering("listAccounts", reply(result=[{**OWNERS, "number": CANARY}])),
        "Signal daemon returned an invalid owner number",
    ),
    "owner number not text": (
        "verify",
        answering("listAccounts", reply(result=[{**OWNERS, "number": [CANARY]}])),
        "Signal daemon returned an invalid owner number",
    ),
    "subscription refused": (
        "events",
        answering("subscribeReceive", reply(error={"message": CANARY})),
        REJECTED,
    ),
    "subscription not a number": (
        "events",
        answering("subscribeReceive", reply(result=CANARY)),
        "Invalid Signal subscription",
    ),
    "negative subscription": (
        "events",
        answering("subscribeReceive", reply(result=-1)),
        "Invalid Signal subscription",
    ),
    "subscription answered with another id": (
        "events",
        answering("subscribeReceive", raw(line({"jsonrpc": "2.0", "id": 7, "result": 0}))),
        "Invalid Signal response",
    ),
    "subscription answered without a numeric id": (
        "events",
        answering("subscribeReceive", raw(line({"jsonrpc": "2.0", "id": CANARY, "result": 0}))),
        "Invalid Signal response",
    ),
    "subscription result and error": (
        "events",
        answering("subscribeReceive", reply(result=0, error=CANARY)),
        "Invalid Signal response",
    ),
    "subscription answer with a method": (
        "events",
        answering("subscribeReceive", reply(result=0, method=CANARY)),
        "Invalid Signal response",
    ),
    # The broken frames above, now instead of the answer.
    **{
        f"subscription answer {name}": (
            "events",
            Script(answers={"subscribeReceive": raw(*script.pushed)}, hang_up=script.hang_up),
            said,
        )
        for name, (script, said) in BAD_FRAMES.items()
        if said in (BROKEN, "Invalid Signal frame")
    },
    "early message with an id": (
        "events",
        answering("subscribeReceive", raw(notification(FRAME, id=1))),
        UNEXPECTED,
    ),
    "too many messages early": (
        "events",
        answering("subscribeReceive", raw(*[notification(FRAME)] * (BUFFERED_FRAMES + 1))),
        UNEXPECTED,
    ),
    "listing refused": (
        "conversations",
        answering("listContacts", reply(error={"message": CANARY})),
        REJECTED,
    ),
    "listing not a list": (
        "conversations",
        answering("listGroups", reply(result=CANARY)),
        "Invalid Signal conversation listing",
    ),
    "contacts not a list": (
        "conversations",
        Script(
            answers={
                "listContacts": reply(result=CANARY),
                "listGroups": ANSWERS["listGroups"],  # Asked before either is looked at.
            }
        ),
        "Invalid Signal conversation listing",
    ),
    "message between the listings": (
        "conversations",
        answering("listContacts", around(ANSWERS["listContacts"], notification(FRAME))),
        UNEXPECTED,
    ),
    "message during a listing": (
        "conversations",
        answering("listContacts", raw(notification(FRAME))),
        UNEXPECTED,
    ),
    "send refused": ("send", answering("send", reply(error={"message": CANARY})), REJECTED),
    "send unconfirmed": ("send", answering("send", reply(result=CANARY)), UNCONFIRMED),
    "send to another": (
        "send",
        answering("send", reply(result={"timestamp": 1, "results": [{"type": CANARY}]})),
        "Signal did not confirm self delivery",
    ),
    "send with odd results": (
        "send",
        answering("send", reply(result={"timestamp": 1, "results": CANARY})),
        UNCONFIRMED,
    ),
    "send with two results": (
        "send",
        answering("send", reply(result={"timestamp": 1, "results": [CANARY, CANARY]})),
        UNCONFIRMED,
    ),
    "send reached another": (
        "send",
        answering(
            "send",
            reply(
                result={
                    "timestamp": 1,
                    "results": [{"type": "SUCCESS", "recipientAddress": {"uuid": OTHER}}],
                }
            ),
        ),
        "Signal did not confirm self delivery",
    ),
    "message during a send": (
        "send",
        answering("send", raw(notification(FRAME))),
        UNEXPECTED,
    ),
    "account never answered": ("verify", answering("listAccounts", raw()), UNANSWERED),
    "subscription never answered": ("events", answering("subscribeReceive", raw()), UNANSWERED),
    "listing never answered": ("conversations", answering("listGroups", raw()), UNANSWERED),
    "send never answered": ("send", answering("send", raw()), UNANSWERED),
}


def surrounded(script: Script, method: str) -> Script:
    """Whole messages come first, where Signal may send them, and one is still arriving behind."""
    before = [notification(FRAME)] if method.endswith("subscribeReceive") else []
    answer = around(script.answers[method], ARRIVING, before=before)
    return replace(script, answers={**script.answers, method: answer})


@pytest.mark.parametrize("name", list(BAD_ANSWERS))
def test_a_bad_answer_fails_without_a_trace(
    name: str, tmp_path: Path, watch: Watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    operation, script, said = BAD_ANSWERS[name]
    script = surrounded(script, list(script.answers)[-1])
    if said == UNANSWERED:
        monkeypatch.setattr(signal, "TIMEOUT", 0.5)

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
            with pytest.raises(SignalUnavailable) as error:
                await call(adapter)
            assert str(error.value) == said
            watch.raised(error.value)

            app = create_app(adapter, TOKENS, verify_owner_on_startup=operation == "verify")
            if operation == "verify":
                with pytest.raises(SignalUnavailable) as startup:
                    async with app.router.lifespan_context(app):
                        pass
                watch.raised(startup.value)
                async with client_for(app) as client:
                    await states(client, watch)
                return
            async with serving(app) as client:
                watch.events.clear()
                await leave_one_waiting(client, adapter)
                if operation == "events":
                    response = await client.get("/events/ingest", headers=bearer(TOKENS.ingest))
                    assert response.text == ""
                else:
                    if operation == "send":
                        response = await client.post(
                            "/self-message", json={"text": CANARY}, headers=bearer(TOKENS.send)
                        )
                    else:
                        response = await client.get("/conversations", headers=bearer(TOKENS.ingest))
                    assert response.status_code == 503
                    watch.answered(response)
                await states(client, watch)

    watch.run(run())
    ended = "signal_stream_ended"  # Once for the message that is left waiting.
    logged = {"verify": ["signal_owner_unverified"], "events": [ended, ended]}
    assert watch.events == logged.get(operation, [ended])


CLOSING = {
    name: script.answers["subscribeReceive"]
    for name, (operation, script, _) in BAD_ANSWERS.items()
    if operation == "events"
}


@pytest.mark.parametrize("name", [*CLOSING, "hang up"])
def test_a_subscription_that_closes_badly_leaves_no_trace(
    name: str, tmp_path: Path, watch: Watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad message ends the stream while others are held and Signal then fails to unsubscribe."""
    monkeypatch.setattr(signal, "TIMEOUT", 0.5)
    frames = [*BAD_FRAMES["other account"][0].pushed, notification(FRAME)]
    opened = around(ANSWERS["subscribeReceive"], before=frames)
    script = answering("subscribeReceive", opened)
    if name == "hang up":  # Closing the connection fails too.
        script = replace(script, pushed=[ARRIVING], hang_up=True)
    else:
        script.answers["unsubscribeReceive"] = CLOSING[name]
        script = surrounded(script, "unsubscribeReceive")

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
    "body,status",
    [
        (f'{{"text": "{CANARY}", "recipient": "{CANARY}"}}'.encode(), 422),
        (f'{{"text": {CANARY}'.encode(), 422),
        (b"\xff" + CANARY.encode(), 422),
        (CANARY.encode() * MAX_BODY, 413),
        (f'{{"text": "{CANARY}"}}'.encode(), 401),
    ],
    ids=["extra field", "not JSON", "not UTF-8", "too large", "wrong token"],
)
def test_a_refused_self_message_is_not_repeated(
    body: bytes, status: int, tmp_path: Path, watch: Watch
) -> None:
    async def run() -> None:
        app = create_app(SignalAdapter(tmp_path / "absent", OWNER), TOKENS)
        token = TOKENS.ingest if status == 401 else TOKENS.send
        async with serving(app) as client:
            response = await client.post("/self-message", content=body, headers=bearer(token))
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


# Ways to fail before Signal is asked to send, with the whole text in hand.
UNREACHED: dict[str, Script | None] = {
    "no socket": None,
    "wrong account": answering("listAccounts", reply(result=[{"aci": CANARY}])),
    "broken account answer": answering("listAccounts", raw(CANARY.encode() + b"\n")),
}


@pytest.mark.parametrize("name", list(UNREACHED))
def test_a_self_message_that_never_reaches_signal_leaves_no_trace(
    name: str, tmp_path: Path, watch: Watch
) -> None:
    script = UNREACHED[name]

    async def run() -> None:
        path = tmp_path / "signal.sock"
        listening = nullcontext() if script is None else daemon(path, script)
        async with listening, asyncio.timeout(10):
            adapter = SignalAdapter(path, OWNER)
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


def fake_ntfy(monkeypatch: pytest.MonkeyPatch, watch: Watch, status: int = 200) -> None:
    def ntfy(request: httpx2.Request) -> httpx2.Response:
        watch.pings.append(request.content)
        return httpx2.Response(status)

    client_class = httpx2.AsyncClient
    fake = SimpleNamespace(
        AsyncClient=lambda **options: client_class(transport=httpx2.MockTransport(ntfy), **options)
    )
    monkeypatch.setattr(link_health, "httpx2", fake)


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
    monkeypatch.setattr(signal, "TIMEOUT", 0.5)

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


@pytest.mark.parametrize("ending", ["the reader leaves", "the link drops", "a message arrives"])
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
            return [notification(FRAME)] if ending == "a message arrives" else []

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


def test_the_watch_sees_every_way_out(tmp_path: Path, watch: Watch) -> None:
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

    for scenario_run in (*(scenario(way) for way in ways), forgotten()):
        with pytest.raises(AssertionError):
            watch.run(scenario_run)
        watch.said.clear()
        watch.pings.clear()
