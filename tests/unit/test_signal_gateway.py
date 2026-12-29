"""Exercise gateway HTTP authorization and the actual shaped Unix-socket traffic."""

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from unittest.mock import MagicMock
from uuid import UUID

import httpx2
import pytest
from starlette.requests import ClientDisconnect
from starlette.types import Message, Scope

from relance.relay.gateway.app import MAX_BODY, MAX_HELD, GatewayTokens, create_app, from_env
from relance.relay.gateway.signal import (
    Json,
    SignalAdapter,
    SignalConnection,
    SignalUnavailable,
    Stream,
    classify,
    display_name,
    one_message_failed,
)

OWNER = UUID("00000000-0000-4000-8000-000000000001")
OTHER = "00000000-0000-4000-8000-000000000002"
TOKENS = GatewayTokens("example-ingest-" * 3, "example-self-" * 3, "example-send-" * 3)


def authorization(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def daemon(
    path: Path, *, mode: str = "normal", closed: asyncio.Event | None = None
) -> AsyncIterator[list[Json]]:
    calls: list[Json] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async def write(**fields: object) -> None:
            writer.write(json.dumps({"jsonrpc": "2.0", **fields}).encode() + b"\n")
            await writer.drain()

        try:
            while line := await reader.readline():
                frame = json.loads(line)
                calls.append(frame)
                request_id = frame["id"]
                method = frame["method"]
                if method == "listAccounts" and mode == "bad-frame":
                    writer.write(b"wrong frame with private fixture label\n")
                    await writer.drain()
                    return
                result: object = None
                if method == "listAccounts":
                    result = [{"aci": str(OWNER), "number": None}]
                    if mode == "second-account":
                        result.append({"aci": OTHER, "number": None})
                    if mode == "unlinked" and len(calls) > 2:
                        result = []
                elif method == "listContacts":
                    result = [{"uuid": OTHER, "name": "Synthetic contact", "privateNote": "omit"}]
                elif method == "listGroups":
                    result = [{"id": "synthetic-group", "name": "Synthetic group"}]
                elif method == "send":
                    if mode == "send-error":
                        await write(id=request_id, error={"code": -1, "message": "private fixture"})
                        continue
                    result = {
                        "timestamp": 123,
                        "results": [
                            {
                                "type": "SUCCESS",
                                "recipientAddress": {"uuid": str(OWNER)},
                            }
                        ],
                    }
                elif method == "subscribeReceive":
                    result = 0
                    if mode in ("silent", "unlinked"):
                        await write(id=request_id, result=result)
                        continue
                    if mode == "unreadable":
                        await write(id=request_id, result=result)
                        good = {"sourceUuid": OTHER, "dataMessage": {"timestamp": 125}}
                        extras: tuple[Json, ...] = (
                            {"exception": {"type": "ProtocolNoSessionException"}},
                            {"envelope": good},
                        )
                        for extra in extras:
                            params = {"subscription": 0, "result": {"account": str(OWNER), **extra}}
                            await write(method="receive", params=params)
                        continue
                    # The self envelope may arrive before the subscription response.
                    await write(
                        method="receive",
                        params={
                            "subscription": 0,
                            "result": {
                                "account": str(OWNER),
                                "envelope": {
                                    "sourceUuid": str(OWNER),
                                    "dataMessage": {"message": "Example self", "timestamp": 123},
                                },
                            },
                        },
                    )
                elif method == "unsubscribeReceive":
                    result = {}
                await write(id=request_id, result=result)
                if method == "subscribeReceive":
                    await write(
                        method="receive",
                        params={
                            "subscription": 0,
                            "result": {
                                "account": str(OWNER),
                                "envelope": {
                                    "sourceUuid": OTHER,
                                    "dataMessage": {"message": "Example direct", "timestamp": 124},
                                },
                            },
                        },
                    )
                    await write(
                        method="receive",
                        params={
                            "subscription": 0,
                            "result": {
                                "account": str(OWNER),
                                "exception": {"message": "private fixture"},
                            },
                        },
                    )
                    # An unreadable message is passed over; another account's ends the stream.
                    await write(
                        method="receive",
                        params={"subscription": 0, "result": {"account": OTHER}},
                    )
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            if closed is not None:
                closed.set()

    server = await asyncio.start_unix_server(handle, path=path)
    async with server:
        yield calls


def test_http_gateway(tmp_path: Path) -> None:
    async def run() -> None:
        path = tmp_path / "signal.sock"
        async with daemon(path) as calls:
            app = create_app(SignalAdapter(path, OWNER, notify_self=True), TOKENS)
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://gateway",
            ) as client:
                ingest = authorization(TOKENS.ingest)
                send = authorization(TOKENS.send)
                own = authorization(TOKENS.self_stream)
                assert (
                    await client.post("/self-message", json={"text": "Example"})
                ).status_code == 401
                messages = [{"text": "Example", "recipient": OTHER}, {"text": 1}, {"text": ""}]
                for payload in messages:
                    response = await client.post("/self-message", json=payload, headers=send)
                    assert response.status_code == 422
                    assert "Example" not in response.text
                response = await client.post(
                    "/self-message", content=b"a" * (MAX_BODY + 1), headers=send
                )
                assert response.status_code == 413
                for route, right_token in (
                    ("/events/self", TOKENS.self_stream),
                    ("/events/ingest", TOKENS.ingest),
                    ("/conversations", TOKENS.ingest),
                ):
                    for token in {TOKENS.ingest, TOKENS.self_stream, TOKENS.send} - {right_token}:
                        assert (
                            await client.get(route, headers=authorization(token))
                        ).status_code == 401
                for token in (TOKENS.ingest, TOKENS.self_stream):
                    denied = await client.post(
                        "/self-message", headers=authorization(token), json={"text": "Example"}
                    )
                    assert denied.status_code == 401
                duplicate = await client.post(
                    "/self-message",
                    content=b'{"text":"A","text":"B"}',
                    headers=send,
                )
                assert duplicate.status_code == 422
                assert not calls
                text = '{"groupId":"example","recipient":["example"]}'
                valid = await client.post("/self-message", json={"text": text}, headers=send)
                assert valid.json() == {"timestamp": 123}
                assert calls[-1]["params"] == {
                    "noteToSelf": True,
                    "notifySelf": True,
                    "message": text,
                }
                response = await client.get("/conversations", headers=ingest)
                assert response.json() == [
                    {"id": OTHER, "type": "direct", "name": "Synthetic contact"},
                    {"id": "synthetic-group", "type": "group", "name": "Synthetic group"},
                ]
                daemon_calls = len(calls)
                self_task = asyncio.create_task(client.get("/events/self", headers=own))
                await asyncio.sleep(0)
                try:
                    # A second request sees the registered stream without opening Signal.
                    for _ in range(20):
                        with suppress(TimeoutError):
                            async with asyncio.timeout(0.02):
                                duplicate = await client.get("/events/self", headers=own)
                                if duplicate.status_code == 409:
                                    break
                    else:
                        pytest.fail("Self stream never registered")
                    assert len(calls) == daemon_calls
                    ingest_result = await client.get("/events/ingest", headers=ingest)
                    self_result = await asyncio.wait_for(self_task, 1)
                    for response, source in ((self_result, str(OWNER)), (ingest_result, OTHER)):
                        assert response.headers["cache-control"] == "no-store"
                        rows = response.text.splitlines()
                        assert len(rows) == 1 and json.loads(rows[0])["sourceUuid"] == source
                    assert [call["method"] for call in calls[daemon_calls:]] == [
                        "listAccounts",
                        "subscribeReceive",
                        "unsubscribeReceive",
                    ]
                finally:
                    self_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await self_task

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["second-account", "bad-frame", "send-error"])
def test_gateway_does_not_disclose_rpc_errors(tmp_path: Path, mode: str) -> None:
    async def run() -> None:
        path = tmp_path / "signal.sock"
        async with daemon(path, mode=mode) as calls:
            client = SignalAdapter(path, OWNER)
            with pytest.raises(SignalUnavailable) as error:
                await client.send_self("Synthetic private body")
            assert "private" not in str(error.value).lower()
            if mode != "send-error":
                assert [call["method"] for call in calls] == ["listAccounts"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "mode,never_sent", [("second-account", True), ("bad-frame", True), ("send-error", False)]
)
def test_the_gateway_says_when_signal_was_never_asked_to_send(
    tmp_path: Path, mode: str, never_sent: bool
) -> None:
    async def run() -> None:
        path = tmp_path / "signal.sock"
        async with daemon(path, mode=mode) as calls:
            app = create_app(SignalAdapter(path, OWNER), TOKENS)
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://gateway"
            ) as client:
                response = await client.post(
                    "/self-message", json={"text": "Synthetic"}, headers=authorization(TOKENS.send)
                )
            assert response.status_code == 503
            assert (response.headers.get("relance-not-sent") == "true") is never_sent
            assert ("send" not in [call["method"] for call in calls]) is never_sent

    asyncio.run(run())


def test_unavailable_gateway_returns_fixed_response(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(SignalAdapter(tmp_path / "absent", OWNER), TOKENS)
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://gateway",
        ) as client:
            response = await client.post(
                "/self-message",
                json={"text": "Private synthetic"},
                headers=authorization(TOKENS.send),
            )
            assert response.status_code == 503
            assert response.json() == {"detail": "Signal unavailable"}
            result = await client.get("/conversations", headers=authorization(TOKENS.ingest))
            assert result.status_code == 503

    asyncio.run(run())


def test_http_disconnect_closes_real_unix_connection(tmp_path: Path) -> None:
    async def run() -> None:
        path = tmp_path / "signal.sock"
        closed = asyncio.Event()
        async with daemon(path, closed=closed) as calls:
            app = create_app(SignalAdapter(path, OWNER), TOKENS)
            scope: Scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.4"},
                "method": "GET",
                "path": "/events/ingest",
                "headers": [
                    (b"authorization", f"Bearer {TOKENS.ingest}".encode()),
                ],
                "query_string": b"",
                "scheme": "http",
                "root_path": "",
            }

            async def receive() -> Message:
                await asyncio.Event().wait()
                raise AssertionError("Unexpected wakeup")

            async def send(message: Message) -> None:
                if message["type"] == "http.response.body" and message.get("body"):
                    raise OSError("Synthetic disconnect")

            with pytest.raises(ClientDisconnect):
                await app(scope, receive, send)
            await asyncio.wait_for(closed.wait(), 1)
            assert [call["method"] for call in calls] == [
                "listAccounts",
                "subscribeReceive",
                "unsubscribeReceive",
            ]

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["ingest", "self"])
def test_idle_disconnect_releases_stream(tmp_path: Path, kind: str) -> None:
    async def run() -> None:
        path = tmp_path / "signal.sock"
        closed = asyncio.Event()
        disconnect = asyncio.Event()
        started = asyncio.Event()
        async with daemon(path, mode="silent", closed=closed) as calls:
            app = create_app(SignalAdapter(path, OWNER), TOKENS)
            token = TOKENS.ingest if kind == "ingest" else TOKENS.self_stream
            scope: Scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.4"},
                "method": "GET",
                "path": f"/events/{kind}",
                "headers": [(b"authorization", f"Bearer {token}".encode())],
                "query_string": b"",
                "scheme": "http",
                "root_path": "",
            }

            async def receive() -> Message:
                await disconnect.wait()
                return {"type": "http.disconnect"}

            async def send(message: Message) -> None:
                if message["type"] == "http.response.start":
                    assert message["status"] == 200
                    started.set()

            first = asyncio.create_task(app(scope, receive, send))
            await asyncio.wait_for(started.wait(), 1)
            if kind == "ingest":
                async with asyncio.timeout(1):
                    while not any(call["method"] == "subscribeReceive" for call in calls):
                        await asyncio.sleep(0.001)
            else:
                assert not calls
            disconnect.set()
            await asyncio.wait_for(first, 1)
            if kind == "ingest":
                await asyncio.wait_for(closed.wait(), 1)
            # Even an immediate disconnect must leave the slot available to a new request.
            started.clear()
            await asyncio.wait_for(app(scope, receive, send), 1)
            assert started.is_set()

    asyncio.run(run())


def test_self_messages_wait_for_the_relay(caplog: pytest.LogCaptureFixture) -> None:
    backlog = [f"Private synthetic {number}" for number in range(MAX_HELD + 2)]
    batches = iter([backlog, ["Example last"], []])

    class Backlog(SignalAdapter):
        async def events(self) -> AsyncGenerator[tuple[Stream, Json], None]:
            for text in next(batches):
                yield "self", {"text": text}

    async def run() -> None:
        app = create_app(Backlog(Path("unused"), OWNER), TOKENS)
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://gateway"
        ) as client:

            async def read_self() -> list[str]:
                stream = asyncio.create_task(
                    client.get("/events/self", headers=authorization(TOKENS.self_stream))
                )
                await asyncio.sleep(0.05)
                assert not stream.done()  # It stays open until an ingest stream ends.
                await client.get("/events/ingest", headers=authorization(TOKENS.ingest))
                response = await asyncio.wait_for(stream, 1)
                return [json.loads(row)["text"] for row in response.text.splitlines()]

            # Signal hands over its backlog while no relay is attached.
            await client.get("/events/ingest", headers=authorization(TOKENS.ingest))
            assert await read_self() == [*backlog[2:], "Example last"]
            assert await read_self() == []

    asyncio.run(run())
    assert [record.name for record in caplog.records if record.levelname == "WARNING"] == [
        "relance.relay.gateway.app"
    ] * 2
    assert "Private synthetic" not in caplog.text


def test_classifier_uses_protocol_identity() -> None:
    owner = str(OWNER)
    assert (
        classify(
            {
                "sourceUuid": owner,
                "syncMessage": {
                    "sentMessage": {"destinationUuid": owner, "timestamp": 1, "message": "Example"},
                },
            },
            owner,
            {owner},
        )
        or (None, {})
    )[0] == "self"
    assert (
        classify(
            {
                "sourceUuid": owner,
                "syncMessage": {
                    "sentMessage": {"destinationUuid": OTHER, "timestamp": 1},
                },
            },
            owner,
            {owner},
        )
        or (None, {})
    )[0] == "ingest"
    assert (
        classify(
            {
                "sourceUuid": owner,
                "dataMessage": {
                    "timestamp": 1,
                    "groupInfo": {"groupId": "example"},
                },
            },
            owner,
            {owner},
        )
        or (None, {})
    )[0] == "ingest"
    for invalid in (
        {"sourceUuid": owner, "dataMessage": {"timestamp": 1}, "editMessage": {}},
        {"sourceUuid": owner, "dataMessage": {"timestamp": 1, "destinationUuid": OTHER}},
        {"sourceUuid": OTHER, "dataMessage": {"timestamp": 1, "destinationUuid": owner}},
        {"sourceUuid": owner, "syncMessage": {"sentMessage": {"timestamp": 1}}},
        {
            "sourceUuid": owner,
            "syncMessage": {
                "sentMessage": {
                    "timestamp": 1,
                    "destinationUuid": OTHER,
                    "destination": owner,
                }
            },
        },
        {
            "sourceUuid": OTHER,
            "syncMessage": {
                "sentMessage": {
                    "timestamp": 1,
                    "destinationUuid": owner,
                }
            },
        },
    ):
        assert classify(invalid, owner, {owner}) is None


@pytest.fixture
def gateway_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "owner.sock"
    monkeypatch.setenv("RELANCE_SIGNAL_SOCKET", str(path))
    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", str(OWNER))
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "simulator")
    monkeypatch.delenv("RELANCE_NTFY_TOPIC_URL", raising=False)
    for name, token in (
        ("INGEST", TOKENS.ingest),
        ("SELF", TOKENS.self_stream),
        ("SEND", TOKENS.send),
    ):
        file = tmp_path / name
        file.write_text(token + "\n")
        monkeypatch.setenv(f"RELANCE_GATEWAY_{name}_TOKEN_FILE", str(file))
    return path


def test_gateway_factory_loads_separate_tokens(
    gateway_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert from_env().openapi_url is None
    monkeypatch.setenv("RELANCE_SIGNAL_NOTIFY_SELF", "perhaps")
    with pytest.raises(ValueError, match="must be true or false"):
        from_env()
    with pytest.raises(ValueError, match="distinct"):
        GatewayTokens(TOKENS.ingest, TOKENS.ingest, TOKENS.send)


def test_live_gateway_verifies_owner_at_each_startup(
    gateway_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "live")

    async def run() -> None:
        async with daemon(gateway_env) as calls:
            for _ in range(2):
                app = from_env()
                async with app.router.lifespan_context(app):
                    assert calls[-1]["method"] == "listAccounts"
            assert [call["method"] for call in calls] == ["listAccounts", "listAccounts"]

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["missing", "wrong-account", "second-account", "bad-frame"])
def test_live_gateway_refuses_unverified_startup(
    gateway_env: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "live")
    if mode == "wrong-account":
        monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", OTHER)

    async def start() -> None:
        app = from_env()
        with pytest.raises(SignalUnavailable):
            async with app.router.lifespan_context(app):
                pytest.fail("Unverified gateway completed startup")

    async def run() -> None:
        if mode == "missing":
            await start()
        else:
            async with daemon(gateway_env, mode=mode) as calls:
                await start()
                assert [call["method"] for call in calls] == ["listAccounts"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "value", [b'{"name":"A","name":"B"}', b'{"number":NaN}', b'{"number":1e999}']
)
def test_socket_reader_rejects_invalid_json_values(value: bytes) -> None:
    async def run() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(b'{"jsonrpc":"2.0","result":' + value + b"}\n")
        reader.feed_eof()
        connection = SignalConnection(reader, MagicMock())
        with pytest.raises(SignalUnavailable, match="invalid frame"):
            await connection._read()

    asyncio.run(run())


def test_routing_aliases_and_self_metadata_are_validated() -> None:
    owner = str(OWNER)
    for addresses in (
        {"destinationUuid": OTHER, "destination": "unrelated"},
        {"destinationUuid": OTHER, "destinationNumber": {}},
        {
            "destinationUuid": OTHER,
            "destinationNumber": "+12025550101",
            "destination": "+12025550102",
        },
        {"destinationUuid": False, "groupInfo": {"groupId": "fixture"}},
    ):
        envelope = {
            "sourceUuid": owner,
            "syncMessage": {"sentMessage": {"timestamp": 1, "message": "Fixture", **addresses}},
        }
        assert classify(envelope, owner, {owner}) is None

    envelope = {
        "sourceUuid": owner,
        "sourceDevice": {},
        "dataMessage": {
            "timestamp": 1,
            "message": "Fixture",
            "quote": {"id": True, "authorUuid": {}},
        },
    }
    assert classify({**envelope, "sourceNumber": 1}, owner, {owner}) is None
    assert classify(envelope, owner, {owner}) == (
        "self",
        {
            "sourceUuid": owner,
            "sourceDevice": None,
            "timestamp": 1,
            "dataMessage": {"timestamp": 1, "message": "Fixture"},
        },
    )


@pytest.mark.parametrize(
    "topic,enabled,expected",
    [
        ("", None, []),
        ("https://ntfy.example/topic", None, []),  # The topic alone only enables link alerts.
        ("https://ntfy.example/topic", "false", []),
        ("https://ntfy.example/topic", "true", [b"Relance: new highlight"]),
    ],
)
def test_the_highlight_ping_is_off_until_enabled(
    gateway_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    topic: str,
    enabled: str | None,
    expected: list[bytes],
) -> None:
    published: list[bytes] = []

    def ntfy(request: httpx2.Request) -> httpx2.Response:
        published.append(request.content)
        return httpx2.Response(200)

    monkeypatch.setenv("RELANCE_NTFY_TOPIC_URL", topic)
    monkeypatch.delenv("RELANCE_NTFY_HIGHLIGHTS", raising=False)
    if enabled is not None:
        monkeypatch.setenv("RELANCE_NTFY_HIGHLIGHTS", enabled)
    app = from_env()
    client_type = httpx2.AsyncClient

    async def run() -> None:
        async with client_type(
            transport=httpx2.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            monkeypatch.setattr(
                httpx2,
                "AsyncClient",
                lambda **kwargs: client_type(transport=httpx2.MockTransport(ntfy), **kwargs),
            )
            for token in (TOKENS.ingest, TOKENS.self_stream):
                denied = await client.post("/ping", headers=authorization(token))
                assert denied.status_code == 401
            assert (await client.post("/ping")).status_code == 401
            assert not published
            sent = await client.post("/ping", headers=authorization(TOKENS.send))
            assert sent.status_code == 204

    asyncio.run(run())
    assert published == expected


@pytest.mark.parametrize(
    "topic,enabled,error",
    [
        ("", "true", "needs RELANCE_NTFY_TOPIC_URL"),
        ("https://ntfy.example/topic", "yes", "must be true or false"),
        ("http://ntfy.example/topic", "true", "HTTPS"),
    ],
)
def test_an_unusable_ping_setting_is_refused(
    gateway_env: Path, monkeypatch: pytest.MonkeyPatch, topic: str, enabled: str, error: str
) -> None:
    monkeypatch.setenv("RELANCE_NTFY_TOPIC_URL", topic)
    monkeypatch.setenv("RELANCE_NTFY_HIGHLIGHTS", enabled)
    with pytest.raises(ValueError, match=error):
        from_env()


@pytest.mark.parametrize("setting,notify", [(None, False), ("false", False), ("true", True)])
def test_notify_self_reaches_signal_only_when_set(
    gateway_env: Path, monkeypatch: pytest.MonkeyPatch, setting: str | None, notify: bool
) -> None:
    monkeypatch.delenv("RELANCE_SIGNAL_NOTIFY_SELF", raising=False)
    if setting is not None:
        monkeypatch.setenv("RELANCE_SIGNAL_NOTIFY_SELF", setting)

    async def run() -> None:
        async with daemon(gateway_env) as calls:
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=from_env()), base_url="http://gateway"
            ) as client:
                sent = await client.post(
                    "/self-message", json={"text": "Example"}, headers=authorization(TOKENS.send)
                )
                assert sent.status_code == 200
            assert calls[-1]["params"]["notifySelf"] is notify

    asyncio.run(run())


def test_an_unreadable_message_does_not_end_the_stream(tmp_path: Path) -> None:
    async def run() -> None:
        path = tmp_path / "signal.sock"
        async with daemon(path, mode="unreadable"):
            events = SignalAdapter(path, OWNER).events()
            async with asyncio.timeout(2):
                stream, envelope = await anext(events)
            assert (stream, envelope["sourceUuid"]) == ("ingest", OTHER)
            await events.aclose()

    asyncio.run(run())


def test_an_account_unlinked_in_silence_ends_the_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("relance.relay.gateway.signal.ACCOUNT_CHECK_SECONDS", 0.05)

    async def run() -> None:
        path = tmp_path / "signal.sock"
        async with daemon(path, mode="unlinked") as calls:
            adapter = SignalAdapter(path, OWNER)
            with pytest.raises(SignalUnavailable) as error:
                async with asyncio.timeout(2):
                    await anext(adapter.events())
            assert type(error.value) is SignalUnavailable and adapter.link == "down"
            assert [call["method"] for call in calls].count("listAccounts") == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    ("row", "name"),
    [
        ({"name": "Ana B", "givenName": "Ana"}, "Ana B"),
        ({"name": "", "nickName": "Nan"}, "Nan"),
        ({"name": "", "givenName": "Ana", "familyName": "Berg"}, "Ana Berg"),
        ({"name": "", "profile": {"givenName": "Ana", "familyName": None}}, "Ana"),
        ({"profile": None}, ""),
    ],
)
def test_a_contact_is_named_as_well_as_signal_knows_them(row: Json, name: str) -> None:
    assert display_name(row) == name


@pytest.mark.parametrize(
    ("exception", "passed_over"),
    [
        ({"type": "ProtocolInvalidMessageException"}, True),
        ({"type": "UntrustedIdentityException"}, True),
        ({"type": "AuthorizationFailedException"}, False),
        ({"message": "no type"}, False),
        (None, False),
    ],
)
def test_only_a_failure_of_one_message_is_passed_over(exception: object, passed_over: bool) -> None:
    assert one_message_failed(exception) is passed_over
