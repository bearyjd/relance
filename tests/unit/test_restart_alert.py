"""A restart can lose messages on their way, so the owner is told, but at most once an hour."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx2
import pytest
from fastapi import FastAPI
from starlette.types import Message, Scope

from relance.relay.gateway import link_health
from relance.relay.gateway.app import GatewayTokens, create_app, from_env
from relance.relay.gateway.link_health import ALERT, INTERRUPTED, LinkHealth
from relance.relay.gateway.signal import SignalAdapter, SignalNotReached, SignalUnavailable

OWNER = UUID("00000000-0000-4000-8000-000000000001")
TOKENS = GatewayTokens("example-ingest-" * 3, "example-self-" * 3, "example-send-" * 3)
TOPIC = "https://ntfy.example/private-topic"
NOTICE = INTERRUPTED.encode()
HOUR = 3600
real_sleep = asyncio.sleep


def play(scenario: Coroutine[Any, Any, None]) -> None:
    asyncio.run(asyncio.wait_for(scenario, 10))  # A gateway that waits fails instead of hanging.


async def settle() -> None:
    for _ in range(50):
        await real_sleep(0)


class Clock:
    """Wall-clock time that moves only when a test says so."""

    def __init__(self) -> None:
        self.now = 500_000.0 * HOUR + 10  # Just past a full hour.

    async def sleep(self, delay: float) -> None:
        # Long sleeps end a second early, as the system clock can drift from the loop's.
        due = self.now + (delay - 1 if delay > 2 else delay)
        while self.now < due:
            await real_sleep(0)

    async def advance(self, seconds: float) -> None:
        await settle()
        self.now += seconds
        await settle()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(link_health, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)
    return clock


def fake_ntfy(
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[..., Any] = lambda request: httpx2.Response(200),
) -> list[httpx2.Request]:
    requests: list[httpx2.Request] = []

    def ntfy(request: httpx2.Request) -> Any:
        requests.append(request)
        return answer(request)

    client_type = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx2.MockTransport(ntfy), **kwargs),
    )
    return requests


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], FastAPI]:
    """Builds the app from the settings, as each new gateway process does."""
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "simulator")
    monkeypatch.setenv("RELANCE_SIGNAL_SOCKET", str(tmp_path / "absent.sock"))
    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", str(OWNER))
    monkeypatch.delenv("RELANCE_NTFY_HIGHLIGHTS", raising=False)
    monkeypatch.delenv("RELANCE_GATEWAY_DISCOVERY_TOKEN_FILE", raising=False)
    for name, token in (
        ("INGEST", TOKENS.ingest),
        ("SELF", TOKENS.self_stream),
        ("SEND", TOKENS.send),
    ):
        (tmp_path / name).write_text(token)
        monkeypatch.setenv(f"RELANCE_GATEWAY_{name}_TOKEN_FILE", str(tmp_path / name))

    def build(topic: str) -> FastAPI:
        monkeypatch.setenv("RELANCE_NTFY_TOPIC_URL", topic)
        return from_env()

    return build


def test_a_restart_is_told_once_with_a_fixed_text(
    gateway: Callable[[str], FastAPI], clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = fake_ntfy(monkeypatch)

    async def run() -> None:
        app = gateway(TOPIC)
        async with app.router.lifespan_context(app):
            await clock.advance(HOUR - 11)  # The sleep ends here, a second before the hour.
            assert not requests
            await clock.advance(1)
            assert len(requests) == 1
            for _ in range(5):
                await clock.advance(HOUR)

    play(run())
    (request,) = requests
    assert (request.method, str(request.url), request.content) == ("POST", TOPIC, NOTICE)
    assert NOTICE == b"Relance: intake interrupted, check Signal"
    assert set(request.headers) == {
        "host",
        "accept",
        "accept-encoding",
        "connection",
        "user-agent",
        "content-length",
    }


def test_a_restart_loop_sends_at_most_one_alert_an_hour(
    gateway: Callable[[str], FastAPI], clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = fake_ntfy(monkeypatch)
    sent_after: list[int] = []

    async def run() -> None:
        for _ in range(3):
            for _ in range(12):  # Twelve lives of five minutes, so every hour is crossed once.
                app = gateway(TOPIC)
                async with app.router.lifespan_context(app):
                    await clock.advance(HOUR / 12)
            sent_after.append(len(requests))

    play(run())
    assert sent_after == [1, 2, 3]
    assert {request.content for request in requests} == {NOTICE}


class Link(SignalAdapter):
    """Hands over one message, then stays silent until told to fail."""

    def __init__(self) -> None:
        super().__init__(Path("unused"), OWNER)
        self.failed = asyncio.Event()
        self.reachable = True

    async def events(self) -> AsyncIterator[Any]:  # type: ignore[override]
        if not self.reachable:
            raise SignalNotReached("Example failure")
        yield "ingest", {"text": "Example"}
        await self.failed.wait()
        raise SignalUnavailable("Example failure")


@asynccontextmanager
async def reading(app: FastAPI, *, message: bool = True) -> AsyncIterator[list[bytes]]:
    """Ingest attached to its stream. It leaves at the end, unless the stream ended first."""
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "path": "/events/ingest",
        "headers": [(b"authorization", f"Bearer {TOKENS.ingest}".encode())],
        "query_string": b"",
        "scheme": "http",
        "root_path": "",
    }
    received: list[bytes] = []
    arrived, leave = asyncio.Event(), asyncio.Event()

    async def receive() -> Message:
        await leave.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message.get("body"):
            received.append(message["body"])
            arrived.set()

    stream = asyncio.create_task(app(scope, receive, send))
    try:
        async with asyncio.timeout(2):
            await (arrived.wait() if message else asyncio.wait({stream}))
        yield received
    finally:
        leave.set()
        async with asyncio.timeout(2):
            await stream


@pytest.mark.parametrize("topic,expected", [(TOPIC, [NOTICE, NOTICE]), ("", [])])
def test_ingest_leaving_is_told_too_and_nothing_goes_out_without_a_topic(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, topic: str, expected: list[bytes]
) -> None:
    requests = fake_ntfy(monkeypatch)

    async def run() -> None:
        app = create_app(Link(), TOKENS, restart_topic=topic)
        async with app.router.lifespan_context(app):
            await clock.advance(HOUR)  # The start itself.
            for _ in range(4):
                async with reading(app):
                    pass
            for _ in range(3):
                await clock.advance(HOUR)

    play(run())
    assert [request.content for request in requests] == expected


def test_a_gateway_without_a_topic_starts_silently(
    gateway: Callable[[str], FastAPI], clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = fake_ntfy(monkeypatch)

    async def run() -> None:
        app = gateway("")
        async with app.router.lifespan_context(app):
            await clock.advance(3 * HOUR)

    play(run())
    assert not requests


def test_a_failed_link_raises_the_link_alert_alone(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = fake_ntfy(monkeypatch)

    async def run() -> None:
        link = Link()
        app = create_app(link, TOKENS, LinkHealth(60, TOPIC), restart_topic=TOPIC)
        async with app.router.lifespan_context(app):
            await clock.advance(HOUR)
            async with reading(app):
                link.failed.set()
                await settle()
            await clock.advance(HOUR)

    play(run())
    assert [request.content for request in requests] == [NOTICE, ALERT.encode()]


@pytest.mark.parametrize("ntfy_answers", [True, False])
def test_a_link_that_fails_after_a_silence_alert_is_told_once(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, ntfy_answers: bool
) -> None:
    status = 200 if ntfy_answers else 500
    requests = fake_ntfy(monkeypatch, lambda request: httpx2.Response(status))

    async def run() -> None:
        link = Link()
        app = create_app(link, TOKENS, LinkHealth(0.05, TOPIC), restart_topic=TOPIC)
        async with app.router.lifespan_context(app):
            await clock.advance(HOUR)
            async with reading(app):
                while len(requests) < 2:  # The silence alert, which holds back the next one.
                    await real_sleep(0.01)
                link.failed.set()
                await settle()
            link.reachable = False
            for _ in range(3):  # signal-cli stays away, so nothing more can be lost.
                async with reading(app, message=False):
                    await settle()
                await clock.advance(HOUR)

    play(run())
    assert [request.content for request in requests] == [NOTICE, ALERT.encode(), NOTICE]


@pytest.mark.parametrize(
    "answer,lost",
    [
        ("refused", False),
        # signal-cli may have started to hand messages over, so these still count.
        ("message, then refused", True),
        ("closed", True),
        ("invalid", True),
    ],
)
def test_only_a_plain_refusal_to_receive_loses_nothing(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: str, lost: bool
) -> None:
    requests = fake_ntfy(monkeypatch)
    tries: list[str] = []

    async def signal_cli(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        def write(**fields: object) -> None:
            writer.write(json.dumps({"jsonrpc": "2.0", **fields}).encode() + b"\n")

        while line := await reader.readline():
            request = json.loads(line)
            if request["method"] == "listAccounts":
                write(id=request["id"], result=[{"aci": str(OWNER), "number": None}])
                continue
            tries.append(request["method"])
            if answer == "message, then refused":
                write(method="receive", params={"subscription": 0, "result": {}})
            if answer == "invalid":
                write(id=request["id"], result="Example")
            elif answer != "closed":
                write(id=request["id"], error={"code": -1, "message": "Example"})
            else:
                break
        writer.close()

    async def run() -> None:
        path = tmp_path / "signal.sock"
        app = create_app(
            SignalAdapter(path, OWNER), TOKENS, LinkHealth(60, TOPIC), restart_topic=TOPIC
        )
        server = await asyncio.start_unix_server(signal_cli, path)
        async with server, app.router.lifespan_context(app):
            await clock.advance(HOUR)
            for _ in range(3):
                async with reading(app, message=False):
                    pass
                await clock.advance(HOUR)

    play(run())
    assert tries == ["subscribeReceive"] * 3
    # The link alert goes out once either way. Later tries add a notice only for a possible loss.
    later = [NOTICE, NOTICE] if lost else []
    assert [request.content for request in requests] == [NOTICE, ALERT.encode(), *later]


def test_a_reader_leaving_during_the_link_alert_is_told_later(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stall(request: httpx2.Request) -> httpx2.Response:
        if request.content == ALERT.encode():
            await asyncio.Event().wait()
        return httpx2.Response(200)

    requests = fake_ntfy(monkeypatch, stall)

    async def run() -> None:
        link = Link()
        app = create_app(link, TOKENS, LinkHealth(60, TOPIC), restart_topic=TOPIC)
        async with app.router.lifespan_context(app):
            await clock.advance(HOUR)
            async with reading(app):
                link.failed.set()
                await settle()
            await clock.advance(HOUR)

    play(run())
    assert [request.content for request in requests] == [NOTICE, ALERT.encode(), NOTICE]


def test_an_unexpected_stream_error_is_told_too(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = fake_ntfy(monkeypatch)

    class Broken(Link):
        async def events(self) -> AsyncIterator[Any]:  # type: ignore[override]
            yield "ingest", {"text": "Example"}
            raise RuntimeError("Example defect")

    async def run() -> None:
        app = create_app(Broken(), TOKENS, LinkHealth(60, TOPIC), restart_topic=TOPIC)
        async with app.router.lifespan_context(app):
            await clock.advance(HOUR)
            with pytest.raises(ExceptionGroup):
                async with reading(app):
                    await settle()
            await clock.advance(HOUR)

    play(run())
    assert [request.content for request in requests] == [NOTICE, NOTICE]


def unreachable(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError(f"cannot reach {request.url}")


@pytest.mark.parametrize("answer", [None, unreachable, lambda request: httpx2.Response(500)])
def test_a_slow_or_failing_ntfy_server_never_holds_up_messages(
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: Callable[..., Any] | None,
) -> None:
    timeout = asyncio.Event()

    async def stall(request: httpx2.Request) -> httpx2.Response:
        await timeout.wait()
        raise httpx2.ReadTimeout(f"no answer from {request.url}")

    requests = fake_ntfy(monkeypatch, answer or stall)
    monkeypatch.setattr(link_health, "PUBLISH_WITHIN", 30)  # The test says when it is over.

    async def run() -> None:
        app = create_app(Link(), TOKENS, restart_topic=TOPIC)
        async with app.router.lifespan_context(app):
            await clock.advance(HOUR)
            assert len(requests) == 1
            async with reading(app) as received:
                assert [json.loads(frame) for frame in received] == [{"text": "Example"}]
                # A slow server has still not answered here.
                assert len(caplog.records) == (0 if answer is None else 1)
            timeout.set()
            # The alert after a failed one is still sent.
            await clock.advance(HOUR)
            assert len(requests) == len(caplog.records) == 2

    play(run())
    assert {record.__dict__["event"] for record in caplog.records} == {"restart_alert_failed"}
    assert "private-topic" not in caplog.text and "ntfy.example" not in caplog.text
