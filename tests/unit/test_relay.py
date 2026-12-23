import asyncio
import threading
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import httpx2
import psycopg
import pytest
import uvicorn
from fastapi.testclient import TestClient

from relance.ingest import pull
from relance.ingest.store import IngestStore
from relance.relay import app as relay_app
from relance.relay import service
from relance.relay.actions import CommandRunner
from relance.relay.commands import Command, Quoted, Verb
from relance.relay.gateway.app import GatewayTokens
from relance.relay.gateway.app import create_app as create_gateway
from relance.relay.gateway.signal import SignalAdapter, Stream
from relance.relay.scheduler import Scheduler
from relance.relay.service import (
    MAX_MESSAGE,
    TAG,
    Message,
    NotSent,
    Relay,
    RelayUnavailable,
    follow,
)
from relance.relay.store import Ref, RelayStore

OWNER = UUID("00000000-0000-4000-8000-000000000001")
OTHER = "00000000-0000-4000-8000-000000000002"
NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)
DAY_MS = 24 * 60 * 60 * 1000
SENT = NOW_MS - 5000


def frame(text: object, stamp: object = NOW_MS, **quote: object) -> dict[str, Any]:
    data = {"timestamp": stamp, "message": text, **({"quote": quote} if quote else {})}
    return {"sourceUuid": str(OWNER), "sourceDevice": 1, "timestamp": stamp, "dataMessage": data}


def make_store() -> MagicMock:
    store = MagicMock(spec=RelayStore)
    store.begin.return_value = 7
    store.claim.return_value = True
    store.claim_highlight.return_value = None
    store.sent_refs.side_effect = lambda stamp: (Ref("item", 12),) if stamp == SENT else None
    return store


class Harness:
    def __init__(
        self, *, reply: Message | None = None, error: Exception | None = None, runs: bool = True
    ) -> None:
        self.store = make_store()
        self.executed: list[tuple[Command, tuple[Ref, ...]]] = []
        self.posted: list[httpx2.Request] = []
        self.respond: Callable[[], httpx2.Response] = lambda: httpx2.Response(
            200, json={"timestamp": NOW_MS + 1}
        )

        async def dispatch(command: Command, refs: tuple[Ref, ...]) -> Message | None:
            self.executed.append((command, refs))
            if error is not None:
                raise error
            return reply

        self.dispatch = dispatch if runs else None

    def run(self, *frames: dict[str, Any], post: Message | None = None) -> None:
        def gateway(request: httpx2.Request) -> httpx2.Response:
            self.store.begin.assert_called()  # The intent is recorded before anything is sent.
            self.posted.append(request)
            return self.respond()

        async def work() -> None:
            async with httpx2.AsyncClient(
                transport=httpx2.MockTransport(gateway), base_url="http://gateway"
            ) as client:
                relay = Relay(
                    self.store,
                    client,
                    "example",
                    OWNER,
                    dispatch=self.dispatch,
                    clock=lambda: NOW,
                )
                if post is not None:
                    await relay.post(post)
                for item in frames:
                    await relay.handle(item)

        asyncio.run(work())


def test_a_post_is_tagged_and_records_its_timestamp_and_references() -> None:
    harness = Harness()
    harness.run(post=Message("digest", "Example", (Ref("item", 12), Ref("candidate", 5))))
    harness.store.begin.assert_called_once_with("digest", (Ref("item", 12), Ref("candidate", 5)))
    [request] = harness.posted
    assert request.url.path == "/self-message"
    assert request.headers["authorization"] == "Bearer example"
    assert request.content == b'{"text":"Relance: Example"}'
    harness.store.confirm.assert_called_once_with(7, NOW_MS + 1)


@pytest.mark.parametrize(
    "respond,error",
    [
        (lambda: httpx2.Response(503), httpx2.HTTPStatusError),
        (lambda: httpx2.Response(200, content=b"not json"), RelayUnavailable),
        (lambda: httpx2.Response(200, json={"timestamp": True}), RelayUnavailable),
        (lambda: httpx2.Response(200, json=[]), RelayUnavailable),
    ],
)
def test_an_unconfirmed_post_is_neither_recorded_as_sent_nor_repeated(
    respond: Callable[[], httpx2.Response], error: type[Exception]
) -> None:
    harness = Harness()
    harness.respond = respond
    with pytest.raises(error):
        harness.run(post=Message("digest", "Example"))
    assert len(harness.posted) == 1
    harness.store.confirm.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        httpx2.ConnectError("synthetic"),
        httpx2.ConnectTimeout("synthetic"),
        httpx2.Response(503, headers={"relance-not-sent": "true"}),
    ],
)
def test_a_message_that_never_left_is_told_apart(failure: Exception | httpx2.Response) -> None:
    harness = Harness()

    def respond() -> httpx2.Response:
        if isinstance(failure, Exception):
            raise failure
        return failure

    harness.respond = respond
    with pytest.raises(NotSent):
        harness.run(post=Message("digest", "Example"))
    harness.store.confirm.assert_not_called()


def test_nothing_is_sent_when_the_intent_cannot_be_recorded_or_the_text_is_too_long() -> None:
    harness = Harness()
    with pytest.raises(ValueError, match="too long"):
        harness.run(post=Message("digest", "a" * (MAX_MESSAGE - len(TAG) + 1)))
    harness.store.begin.assert_not_called()
    harness.store.begin.side_effect = psycopg.OperationalError
    with pytest.raises(psycopg.OperationalError):
        harness.run(post=Message("digest", "Example"))
    assert not harness.posted


def test_a_command_is_claimed_then_run_then_acknowledged() -> None:
    harness = Harness(reply=Message("ack", "Done: 12"))
    harness.run(frame("done 12"))
    assert harness.executed == [(Command(Verb.DONE, ref=12), ())]
    harness.store.claim.assert_called_once_with(NOW_MS, "done", "received")
    harness.store.finish.assert_called_once_with(NOW_MS, "done")
    assert len(harness.posted) == 1


@pytest.mark.parametrize(
    "stamp,outcome",
    [
        (NOW_MS - DAY_MS, "received"),
        (NOW_MS - DAY_MS - 1, "expired"),
        (NOW_MS + DAY_MS + 1, "expired"),
    ],
)
def test_a_command_more_than_a_day_away_is_recorded_but_not_run(stamp: int, outcome: str) -> None:
    harness = Harness()
    harness.run(frame("done 12", stamp))
    harness.store.claim.assert_called_once_with(stamp, "done", outcome)
    assert bool(harness.executed) is (outcome == "received")


def test_a_repeated_command_is_not_run() -> None:
    harness = Harness()
    harness.store.claim.side_effect = [True, False]
    harness.run(frame("done 12"), frame("done 12"))
    assert len(harness.executed) == 1


def test_a_recorded_relay_timestamp_is_never_a_command() -> None:
    harness = Harness()
    harness.run(frame("done 12", SENT))  # Untagged, so only the recorded timestamp stops it.
    assert not harness.executed
    harness.store.claim.assert_not_called()


def test_tagged_text_is_refused_even_if_the_grammar_would_accept_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service, "parse", lambda *_, **__: Command(Verb.OPEN))
    harness = Harness()
    harness.run(frame(TAG + "open"))
    assert not harness.executed
    harness.run(frame("open"))
    assert len(harness.executed) == 1


def test_a_quote_passes_the_references_of_a_known_relay_message_only() -> None:
    harness = Harness()
    owner = str(OWNER)
    harness.run(
        frame("done", id=SENT, authorUuid=owner),
        frame("done", id=SENT + 1, authorUuid=owner),
        frame("done", id=SENT, authorUuid=OTHER),
        frame("done"),
    )
    assert harness.executed == [(Command(Verb.DONE), (Ref("item", 12),))]


def test_a_numbered_quote_reply_is_never_taken_for_a_typed_command() -> None:
    harness = Harness()
    harness.store.sent_refs.side_effect = lambda stamp: () if stamp == SENT else None
    owner = str(OWNER)
    harness.run(
        frame("done 12", id=SENT, authorUuid=owner),
        frame("done 12", id=SENT + 1, authorUuid=owner),
        frame("done 12", id=SENT, authorUuid=OTHER),
        frame("done 12", id="unreadable", authorUuid=owner),
        frame("done 12"),
    )
    lost = Quoted.UNKNOWN
    states = [command.quoted for command, _ in harness.executed]
    assert states == [Quoted.RELAY, lost, lost, lost, Quoted.NOTHING]


@pytest.mark.parametrize(
    "bad",
    [
        {**frame("done 12"), "sourceUuid": OTHER},
        {"sourceUuid": str(OWNER)},
        frame(None),
        frame("done 12", 0),
        frame("done 12", 2**63),
        frame("Did you see the example?"),
    ],
)
def test_anything_but_the_owners_command_touches_nothing(bad: dict[str, Any]) -> None:
    harness = Harness()
    harness.run(bad)
    assert not harness.executed
    assert not harness.store.method_calls


def test_a_relative_day_counts_from_when_it_was_written() -> None:
    harness = Harness()
    harness.run(frame("snooze 12 tomorrow", NOW_MS - DAY_MS + 1))
    [(command, _)] = harness.executed
    assert command.until == datetime(2026, 3, 4, 7, 0, tzinfo=UTC)
    assert command.written == NOW - timedelta(days=1) + timedelta(milliseconds=1)


def test_a_phone_clock_ahead_does_not_vouch_for_later_changes() -> None:
    harness = Harness()
    harness.run(frame("done 12", NOW_MS + 60_000))
    [(command, _)] = harness.executed
    assert command.written == NOW


def test_without_a_dispatcher_a_command_is_recorded_as_unsupported() -> None:
    harness = Harness(runs=False)
    harness.run(frame("done 12"))
    harness.store.claim.assert_called_once_with(NOW_MS, "done", "unsupported")
    harness.store.finish.assert_not_called()


def test_failures_are_contained_and_logged_without_text(caplog: pytest.LogCaptureFixture) -> None:
    broken = Harness(error=RuntimeError("private fixture"))
    broken.run(frame("note private fixture"), frame("done 12", NOW_MS + 1))
    assert len(broken.executed) == 2
    broken.store.finish.assert_called_with(NOW_MS + 1, "failed")
    assert [request.content for request in broken.posted] == [
        b'{"text":"Relance: That command failed. Check the web before sending it again."}'
    ] * 2
    offline = Harness(reply=Message("ack", "private fixture"))
    offline.respond = lambda: httpx2.Response(503)
    offline.run(frame("done 12"))
    offline.store.finish.assert_called_once_with(NOW_MS, "done")
    assert len(caplog.records) == 3 and "private fixture" not in caplog.text
    assert "private fixture" not in repr(Message("ack", "private fixture"))


class Once(httpx2.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"a":1}\n{"a":2}\n'


def test_the_follower_waits_for_the_database_and_reconnects(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(service, "RETRY_INTERVAL", 0)
    store, relay, finished = make_store(), MagicMock(spec=Relay), asyncio.Event()
    store.ready.side_effect = [False, True, True, True]
    seen: list[object] = []
    responses = iter([httpx2.Response(409), httpx2.Response(200, stream=Once())])

    async def handle(item: dict[str, Any]) -> None:
        seen.append(item)
        if len(seen) == 2:
            finished.set()

    relay.handle = handle

    def gateway(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/events/self"
        assert request.headers["authorization"] == "Bearer example"
        assert store.ready.call_count > 1
        return next(responses)

    async def run() -> None:
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(gateway), base_url="http://gateway"
        ) as client:
            task = asyncio.create_task(follow(relay, store, client, "example"))
            await asyncio.wait_for(finished.wait(), 5)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert seen == [{"a": 1}, {"a": 2}]
    assert "HTTPStatusError" in caplog.text


def test_a_frame_waits_for_the_database_and_never_runs_twice(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(service, "RETRY_INTERVAL", 0)

    async def deliver(harness: Harness) -> None:
        async with httpx2.AsyncClient() as client:
            relay = Relay(
                harness.store,
                client,
                "example",
                OWNER,
                dispatch=harness.dispatch,
                clock=lambda: NOW,
            )
            await service.deliver(relay, frame("note private fixture"))

    before = Harness()
    before.store.claim.side_effect = [psycopg.OperationalError, True]
    asyncio.run(deliver(before))
    assert len(before.executed) == 1
    after = Harness()  # The database fails once the command has run.
    after.store.claim.side_effect = [True, False]
    after.store.finish.side_effect = psycopg.OperationalError
    asyncio.run(deliver(after))
    assert len(after.executed) == 1
    assert "OperationalError" in caplog.text and "private fixture" not in caplog.text


def test_a_command_written_during_an_outage_arrives_when_ingest_reconnects_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pull, "PROBE_INTERVAL", 0.01)
    monkeypatch.setattr(service, "RETRY_INTERVAL", 0.2)
    outages = 3
    tokens = GatewayTokens("example-ingest-" * 3, "example-self-" * 3, "example-send-" * 3)
    store, finished = make_store(), asyncio.Event()
    ingest = MagicMock(spec=IngestStore)
    ingest.writer_ready.return_value = True
    subscriptions = 0

    class Outages(SignalAdapter):
        """Signal queues one command per outage, delivers it on subscribing, then fails."""

        async def events(self) -> AsyncGenerator[tuple[Stream, dict[str, Any]], None]:
            nonlocal subscriptions
            subscriptions += 1
            if subscriptions > outages:
                await asyncio.Event().wait()
            yield "self", frame("done 12", NOW_MS + subscriptions)

    gateway = create_gateway(Outages(Path("unused"), OWNER), tokens)
    server = uvicorn.Server(uvicorn.Config(gateway, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run)
    thread.start()
    executed: list[Command] = []

    async def dispatch(command: Command, refs: tuple[Ref, ...]) -> None:
        executed.append(command)
        if len(executed) == outages:
            finished.set()

    async def run() -> None:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        origin = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        async with httpx2.AsyncClient(base_url=origin, trust_env=False) as client:
            relay = Relay(store, client, tokens.send, OWNER, dispatch=dispatch, clock=lambda: NOW)
            # Ingest attaches first, every time.
            first = asyncio.create_task(pull.follow(ingest, origin, tokens.ingest))
            await asyncio.sleep(0.1)
            second = asyncio.create_task(follow(relay, store, client, tokens.self_stream))
            try:
                await asyncio.wait_for(finished.wait(), 5)
            finally:
                for task in (first, second):
                    task.cancel()
                await asyncio.gather(first, second, return_exceptions=True)

    try:
        asyncio.run(run())
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert [call.args[0] for call in store.claim.call_args_list] == [
        NOW_MS + number for number in range(1, outages + 1)
    ]


@pytest.fixture
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Set what the deployed relay reads, and return its store."""
    for name in ("SELF", "SEND"):
        path = tmp_path / name
        path.write_text(f"{name}\n")
        monkeypatch.setenv(f"RELANCE_GATEWAY_{name}_TOKEN_FILE", str(path))
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("RELANCE_GATEWAY_ORIGIN", "http://gateway")
    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", str(OWNER))
    monkeypatch.setenv("RELANCE_WEB_ORIGIN", "https://relance.example")
    store = make_store()
    monkeypatch.setattr(relay_app, "RelayStore", lambda url: store)
    return store


def test_the_deployed_relay_runs_commands_and_answers(
    environment: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[tuple[str, str, object, object]] = []

    async def post(self: httpx2.AsyncClient, url: str, **options: Any) -> httpx2.Response:
        posted.append((str(self.base_url), url, options["json"], options["headers"]))
        request = httpx2.Request("POST", "http://gateway")
        return httpx2.Response(200, json={"timestamp": NOW_MS}, request=request)

    async def one_frame(relay: Relay, *_: object) -> None:
        await relay.handle(frame("draft 12", int(datetime.now(UTC).timestamp() * 1000)))
        handled.set()
        await asyncio.Event().wait()

    handled = threading.Event()
    monkeypatch.setattr(httpx2.AsyncClient, "post", post)
    monkeypatch.setattr(relay_app, "follow", one_frame)
    with TestClient(relay_app.from_env()):
        assert handled.wait(5)
    [(origin, url, body, headers)] = posted
    assert origin.rstrip("/") == "http://gateway" and url == "/self-message"
    assert body == {"text": f"{TAG}Drafts are unavailable."}
    assert headers == {"Authorization": "Bearer SEND"}
    assert environment.claim.call_args.args[1:] == ("draft", "received")
    assert environment.finish.call_args.args[1] == "done"


def test_the_simulator_turns_drafts_on_in_the_deployed_relay(
    environment: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "simulator")
    monkeypatch.setenv("RELANCE_EXTRACTION", "simulator")
    delivering, answered = threading.Event(), threading.Event()
    posted: list[object] = []

    async def post(self: httpx2.AsyncClient, url: str, **options: Any) -> httpx2.Response:
        posted.append(options["json"])
        request = httpx2.Request("POST", "http://gateway")
        return httpx2.Response(200, json={"timestamp": NOW_MS}, request=request)

    async def one_frame(relay: Relay, *_: object) -> None:
        await relay.handle(frame("draft 12", int(datetime.now(UTC).timestamp() * 1000)))
        answered.set()
        await asyncio.Event().wait()

    async def deliver(*_: object) -> None:
        delivering.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(httpx2.AsyncClient, "post", post)
    monkeypatch.setattr(relay_app, "follow", one_frame)
    monkeypatch.setattr(relay_app, "deliver_drafts", deliver)
    monkeypatch.setattr("relance.relay.actions.connect", MagicMock())
    monkeypatch.setattr(CommandRunner, "_draft", lambda *_: Message("ack", "Drafting."))
    with TestClient(relay_app.from_env()) as client:
        assert answered.wait(5) and delivering.wait(5)
        assert 'task="drafts"' in client.get("/metrics").text
    assert posted == [{"text": f"{TAG}Drafting."}]


def test_health_follows_the_database_and_the_follower(
    environment: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = environment
    stopped = asyncio.Event()

    async def idle(*args: object) -> None:
        assert args[-1] == "SELF"
        await stopped.wait()

    monkeypatch.setattr(relay_app, "follow", idle)
    with TestClient(relay_app.from_env()) as client:
        store.ready.return_value = True
        assert client.get("/healthz").json() == {"status": "ok"}
        store.ready.return_value = False
        assert client.get("/healthz").status_code == 503
        store.ready.return_value = True
        assert client.portal is not None
        client.portal.call(stopped.set)
        assert client.get("/healthz").status_code == 503


def test_health_follows_the_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    store, forever = make_store(), asyncio.Event()

    async def idle(*_: object) -> None:
        await forever.wait()

    async def ended(_: object) -> None:
        return None

    monkeypatch.setattr(relay_app, "follow", idle)
    monkeypatch.setattr(Scheduler, "run", ended)
    app = relay_app.create_app(
        store,
        AsyncMock(),
        gateway_origin="http://gateway",
        self_token="example",  # noqa: S106 - synthetic
        send_token="example",  # noqa: S106 - synthetic
        owner=OWNER,
        origin="https://relance.example",
    )
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 503


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    connect = MagicMock()
    monkeypatch.setattr("relance.relay.store.psycopg.connect", connect)
    found: MagicMock = connect.return_value.__enter__.return_value
    return found


def test_store_reads(connection: MagicMock) -> None:
    store = RelayStore("postgresql://unused")
    rows = connection.execute.return_value
    rows.fetchall.return_value = []
    assert store.sent_refs(1) is None
    rows.fetchall.return_value = [(None, None, None)]
    assert store.sent_refs(1) == ()
    rows.fetchall.return_value = [("candidate", 5, "2"), ("item", 12, None)]
    refs = store.sent_refs(1)
    assert refs == (Ref("candidate", 5), Ref("item", 12))
    assert [ref.version for ref in refs] == ["2", None]
    rows.fetchone.return_value = (True,)
    assert store.ready()
    rows.fetchone.return_value = (False,)
    assert not store.ready()
    connection.execute.side_effect = psycopg.OperationalError
    assert not store.ready()


def test_store_writes(connection: MagicMock) -> None:
    store = RelayStore("postgresql://unused")
    rows = connection.execute.return_value
    rows.fetchone.return_value = (7,)
    assert store.begin("digest", [Ref("item", 12, "v")]) == 7
    assert connection.execute.call_args.args[1] == (7, "item", 12, "v")
    store.confirm(7, 100)
    assert connection.execute.call_args.args[1] == (100, 7)
    rows.fetchone.side_effect = [(100,), ([], None)]
    assert store.claim(100, "done", "received")
    rows.fetchone.side_effect = None
    store.finish(100, "done")
    assert connection.execute.call_args.args[1] == ("done", 100)
    rows.fetchone.return_value = None
    assert not store.claim(100, "done", "received")
    with pytest.raises(RuntimeError):
        store.begin("digest", [])


def test_a_day_is_measured_in_milliseconds() -> None:
    assert timedelta(milliseconds=service.MAX_AGE_MS) == timedelta(days=1)
