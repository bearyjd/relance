"""Socket contract for the fake, with an opt-in read-only check of a real daemon."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import aclosing, contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from relance.relay.gateway.signal import SignalAdapter

Json = dict[str, Any]
SERVER = Path(__file__).resolve().parents[2] / "tools" / "fake-signal" / "server.py"


class Rpc:
    def __init__(self, client: socket.socket, *, allow_events: bool) -> None:
        self.client = client
        self.allow_events = allow_events
        self.buffer = bytearray()
        self.request_id = 0
        self.events: list[Json] = []

    def read(self, deadline: float) -> Json:
        while (newline := self.buffer.find(b"\n")) < 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            self.client.settimeout(remaining)
            remaining_bytes = 8 * 1024 * 1024 - len(self.buffer)
            if remaining_bytes == 0:
                raise ValueError("Frame exceeds size limit")
            chunk = self.client.recv(min(65536, remaining_bytes))
            if not chunk:
                raise EOFError
            self.buffer.extend(chunk)
        frame = json.loads(self.buffer[:newline].decode("utf-8"))
        del self.buffer[: newline + 1]
        if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
            raise ValueError("Invalid JSON-RPC frame")
        return frame

    def request(self, method: str, **params: Any) -> Json:
        self.request_id += 1
        request = {"jsonrpc": "2.0", "id": self.request_id, "method": method, "params": params}
        self.client.settimeout(2)
        self.client.sendall(json.dumps(request).encode() + b"\n")
        deadline = time.monotonic() + 2
        while True:
            frame = self.read(deadline)
            if self.allow_events and frame.get("method") == "receive" and "id" not in frame:
                self.events.append(frame)
                continue
            if (
                type(frame.get("id")) is not int
                or frame["id"] != self.request_id
                or ("result" in frame) == ("error" in frame)
                or "method" in frame
            ):
                raise ValueError("Invalid JSON-RPC response")
            return frame

    def event(self, *, timeout: float = 2) -> Json:
        return self.events.pop(0) if self.events else self.read(time.monotonic() + timeout)


@contextmanager
def connect(path: str | Path, *, allow_events: bool = True) -> Iterator[Rpc]:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(2)
        client.connect(str(path))
        yield Rpc(client, allow_events=allow_events)


@pytest.fixture
def launch_fake(
    tmp_path: Path, request: pytest.FixtureRequest
) -> Callable[[str], tuple[Path, subprocess.Popen[bytes]]]:
    def start(mode: str) -> tuple[Path, subprocess.Popen[bytes]]:
        path = tmp_path / "signal.sock"
        process = subprocess.Popen(
            [sys.executable, str(SERVER), "--socket", str(path), "--mode", mode],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        request.addfinalizer(lambda: stop(process))
        for _ in range(100):
            if process.poll() is not None:
                pytest.fail("fake-signal exited before listening")
            try:
                with connect(path):
                    return path, process
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(0.02)
        pytest.fail("fake-signal socket did not become ready")

    return start


@pytest.fixture
def start_fake(
    launch_fake: Callable[[str], tuple[Path, subprocess.Popen[bytes]]],
) -> Callable[[str], Path]:
    return lambda mode: launch_fake(mode)[0]


def stop(process: subprocess.Popen[bytes]) -> None:
    process.send_signal(signal.SIGINT)
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)


def test_simulator_stops_with_an_active_receive_client(
    launch_fake: Callable[[str], tuple[Path, subprocess.Popen[bytes]]],
) -> None:
    path, process = launch_fake("silent")
    with connect(path) as rpc:
        assert type(rpc.request("subscribeReceive")["result"]) is int
        process.send_signal(signal.SIGINT)
        assert process.wait(timeout=3) == 0
        assert not path.exists()


def test_replay(start_fake: Callable[[str], Path]) -> None:
    with connect(start_fake("replay")) as rpc:
        assert rpc.request("version")["result"] == {"version": "0.14.11"}
        account = rpc.request("listAccounts")["result"][0]
        assert account["number"] is None
        contact = rpc.request("listContacts")["result"][0]
        group = rpc.request("listGroups")["result"][0]
        assert group["members"][1]["uuid"] == contact["uuid"]
        subscription = rpc.request("subscribeReceive")["result"]
        assert type(subscription) is int
        events = []
        for _ in range(25):
            frame = rpc.event()
            assert frame["method"] == "receive" and "id" not in frame
            assert frame["params"]["subscription"] == subscription
            result = frame["params"]["result"]
            assert result["account"] == account["aci"]
            events.append(result["envelope"])
        assert [event["timestamp"] for event in events] == sorted(
            {event["timestamp"] for event in events}
        )
        assert {k for event in events for k in event} >= {
            "dataMessage",
            "syncMessage",
            "editMessage",
            "callMessage",
            "typingMessage",
            "storyMessage",
            "receiptMessage",
        }
        assert {k for event in events for k in event.get("dataMessage", {})} >= {
            "quote",
            "contacts",
            "previews",
            "attachments",
            "reaction",
            "remoteDelete",
            "adminDelete",
            "viewOnce",
            "groupInfo",
            "mentions",
            "sticker",
            "pollCreate",
            "payment",
            "isExpirationUpdate",
        }
        assert events[3]["dataMessage"]["quote"]["id"] == events[0]["timestamp"]
        assert events[6]["dataMessage"]["attachments"][0]["isVoiceNote"] is True
        assert events[11]["dataMessage"]["expiresInSeconds"] == 60
        original = events[10]
        deletion = events[13]["dataMessage"]
        assert deletion["groupInfo"] == original["dataMessage"]["groupInfo"]
        assert deletion["adminDelete"] == {
            "targetAuthorUuid": original["sourceUuid"],
            "targetTimestamp": original["timestamp"],
        }
        assert rpc.request("unsubscribeReceive", subscription=subscription)["result"] == {}
        assert rpc.request("unsubscribeReceive", subscription=subscription)["error"]["code"] == -1
        replay_id = rpc.request("subscribeReceive")["result"]
        assert replay_id != subscription
        replayed = rpc.event()["params"]
        assert replayed["subscription"] == replay_id
        assert replayed["result"]["envelope"] == events[0]
        assert rpc.request("unsubscribeReceive", subscription=replay_id)["result"] == {}
        # Notifications already buffered before the reply are allowed.
        assert all(event["params"]["subscription"] == replay_id for event in rpc.events)
        rpc.events.clear()
        with pytest.raises(TimeoutError):
            rpc.event(timeout=0.15)


@pytest.mark.parametrize("notify", [False, True])
def test_self_send(start_fake: Callable[[str], Path], notify: bool) -> None:
    with connect(start_fake("silent")) as rpc:
        account = rpc.request("listAccounts")["result"][0]["aci"]
        subscription = rpc.request("subscribeReceive")["result"]
        for selector, value in (
            ("recipient", [account]),
            ("groupId", "synthetic"),
            ("username", "example"),
        ):
            assert (
                rpc.request("send", noteToSelf=True, message="Example", **{selector: value})[
                    "error"
                ]["code"]
                == -32602
            )
            with pytest.raises(TimeoutError):
                rpc.event(timeout=0.05)
        result = rpc.request("send", noteToSelf=True, notifySelf=notify, message="Example")[
            "result"
        ]
        assert result["results"] == [
            {
                "type": "SUCCESS",
                "recipientAddress": {"uuid": account, "number": None, "username": None},
            }
        ]
        params = rpc.event()["params"]
        assert params["subscription"] == subscription
        envelope = params["result"]["envelope"]
        assert envelope["timestamp"] == result["timestamp"]
        assert envelope["sourceUuid"] == account
        if notify:
            assert envelope["dataMessage"]["message"] == "Example"
        else:
            sent = envelope["syncMessage"]["sentMessage"]
            assert sent["destinationUuid"] == account
            assert sent["message"] == "Example"
        with pytest.raises(TimeoutError):
            rpc.event(timeout=0.1)


@pytest.mark.parametrize("mode", ["silent", "unauthorized"])
def test_receive_health_scenarios(start_fake: Callable[[str], Path], mode: str) -> None:
    with connect(start_fake(mode)) as rpc:
        response = rpc.request("subscribeReceive")
        if mode == "unauthorized":
            assert response["error"]["code"] == -3
        else:
            assert type(response["result"]) is int
            with pytest.raises(TimeoutError):
                rpc.event(timeout=0.15)


def test_receive_link_loss(start_fake: Callable[[str], Path]) -> None:
    with connect(start_fake("link-loss")) as rpc:
        subscription = rpc.request("subscribeReceive")["result"]
        for _ in range(25):
            assert "envelope" in rpc.event()["params"]["result"]
        params = rpc.event()["params"]
        assert params["subscription"] == subscription
        assert params["result"]["exception"]["type"] == "AuthorizationFailedException"
        with pytest.raises(EOFError):
            rpc.event()


def optional_string(value: object) -> bool:
    return value is None or isinstance(value, str)


def contact_shape(row: Json) -> bool:
    return (
        {"uuid", "number"} <= row.keys()
        and all(optional_string(row[key]) for key in ("uuid", "number"))
        and bool(row["uuid"] or row["number"])
    )


def group_shape(row: Json) -> bool:
    return (
        isinstance(row.get("id"), str)
        and isinstance(row.get("name"), str)
        and isinstance(row.get("members"), list)
        and all(isinstance(member, dict) and contact_shape(member) for member in row["members"])
    )


def check_read_contract(path: str | Path) -> str | None:
    """Return a fixed diagnostic and never let response content escape."""
    try:
        with connect(path, allow_events=False) as rpc:
            version = rpc.request("version").get("result")
            if not isinstance(version, dict) or version.get("version") != "0.14.11":
                return "Pinned signal-cli version did not match"
            for method, check in (("listContacts", contact_shape), ("listGroups", group_shape)):
                rows = rpc.request(method).get("result")
                if not isinstance(rows, list) or any(
                    not isinstance(row, dict) or not check(row) for row in rows
                ):
                    return f"Unexpected {method} result shape"
    except (OSError, ValueError, EOFError, RecursionError):
        return "Signal socket or JSON-RPC protocol check failed"
    return None


def test_read_contract_with_fake(start_fake: Callable[[str], Path]) -> None:
    path = start_fake("silent")
    assert check_read_contract(path) is None
    with connect(path) as rpc:
        assert rpc.request("sendSyncRequest")["result"] == {}
        for method in (
            "version",
            "listAccounts",
            "listContacts",
            "listGroups",
            "sendSyncRequest",
            "subscribeReceive",
            "unsubscribeReceive",
            "send",
        ):
            assert rpc.request(method, unknown=True)["error"]["code"] == -32602
        assert rpc.request("unknown")["error"]["code"] == -32601
    assert not contact_shape({"uuid": None, "number": None})


def test_read_contract_redacts_malformed_response(tmp_path: Path) -> None:
    import threading

    path = tmp_path / "malformed.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()

        def send_malformed() -> None:
            connection, _ = listener.accept()
            with connection:
                connection.recv(4096)
                connection.sendall(b"invalid response: example-private-content\n")

        sender = threading.Thread(target=send_malformed, daemon=True)
        sender.start()
        assert check_read_contract(path) == "Signal socket or JSON-RPC protocol check failed"
        sender.join(timeout=2)


def test_adapter_uses_fake_socket(start_fake: Callable[[str], Path]) -> None:
    path = start_fake("replay")
    with connect(path) as rpc:
        account = UUID(rpc.request("listAccounts")["result"][0]["aci"])

    async def run() -> None:
        adapter = SignalAdapter(path, account)
        assert await adapter.send_self("Example from adapter") > 0
        assert {row["type"] for row in await adapter.list_conversations()} == {"direct", "group"}
        async with aclosing(adapter.events()) as stream:
            destination, envelope = await anext(stream)
            assert destination == "ingest" and envelope["sourceUuid"] != str(account)
            destination, _ = await anext(stream)
            assert destination == "ingest"
            destination, envelope = await anext(stream)
            assert destination == "self" and envelope["sourceUuid"] == str(account)

    asyncio.run(run())


if __name__ == "__main__":
    if sys.argv[1:] != ["--live"]:
        raise SystemExit("Use --live to check the socket set in SIGNAL_CLI_SOCKET")
    if not (path := os.environ.get("SIGNAL_CLI_SOCKET")):
        raise SystemExit("Set SIGNAL_CLI_SOCKET to the owner daemon socket")
    if diagnostic := check_read_contract(path):
        raise SystemExit(diagnostic)
    print("Signal CLI read contract passed")


@pytest.mark.parametrize("mode", ["silent", "unauthorized"])
def test_simulated_link_incident_sends_one_content_free_alert(
    start_fake: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from secrets import token_hex

    import httpx2

    from relance.relay.gateway.app import GatewayTokens, create_app
    from relance.relay.gateway.link_health import ALERT, LinkHealth

    path = start_fake(mode)
    owner = UUID("00000000-0000-4000-8000-000000000001")
    tokens = GatewayTokens(*(token_hex(24) for _ in range(3)))
    alerts = []
    endpoint = "https://example.test/private-fixture-topic"

    def publish(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == endpoint
        alerts.append(request.content)
        return httpx2.Response(200)

    client_type = httpx2.AsyncClient
    monkeypatch.setattr(
        "relance.relay.gateway.link_health.httpx2.AsyncClient",
        lambda **kwargs: client_type(transport=httpx2.MockTransport(publish), **kwargs),
    )
    app = create_app(SignalAdapter(path, owner), tokens, LinkHealth(0.1, endpoint))

    async def run() -> None:
        async with client_type(
            transport=httpx2.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            for _ in range(2):
                if mode == "silent":
                    with pytest.raises(TimeoutError):
                        async with asyncio.timeout(0.4):
                            await client.get(
                                "/events/ingest",
                                headers={
                                    "Authorization": f"Bearer {tokens.ingest}",
                                },
                            )
                else:
                    response = await client.get(
                        "/events/ingest",
                        headers={
                            "Authorization": f"Bearer {tokens.ingest}",
                        },
                    )
                    assert response.status_code == 200 and not response.content

    asyncio.run(run())
    assert alerts == [ALERT.encode()]
