"""P4-05 and invariants 1 and 2: the Matrix adapter only reads, and keeps to enabled rooms."""

import asyncio
import logging
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from uuid import uuid4

import httpx2
import pytest

from relance.ingest import matrix
from relance.ingest.app import bridge_from_env
from relance.ingest.matrix_events import Event
from relance.ingest.matrix_store import MatrixStore, Room
from scripts.matrix_simulator import DANA, ORIGIN, OWNER_USER, Homeserver

ENABLED = "!enabled:example.test"
OTHER = "!private:example.test"
# Written out here, so that widening the adapter's own list does not widen this test.
ALLOWED = (
    r"/_matrix/client/v3/sync",
    r"/_matrix/client/v3/rooms/%21enabled%3Aexample\.test/messages",
    r"/_matrix/client/v3/rooms/%21enabled%3Aexample\.test/state/m\.room\.member/%40[^/]+",
)


class Recorder(MatrixStore):
    """Stands in for the database and keeps what would have been written."""

    def __init__(self) -> None:
        self.own = frozenset({OWNER_USER})
        self.bots: frozenset[str] = frozenset()
        self.since: str | None = None
        self.applied: list[tuple[str, list[Event]]] = []

    def cursor(self) -> str | None:
        return self.since

    def save_cursor(self, since: str) -> None:
        self.since = since

    def rooms(self) -> dict[str, Room]:
        return {ENABLED: Room(uuid4(), True, 0)}

    def new_senders(self, room_id: str, events: Sequence[Event]) -> list[str]:
        return [DANA]

    def apply(self, room_id: str, events: Sequence[Event], names: Mapping[str, str]) -> None:
        self.applied.append((room_id, list(events)))


def busy_server() -> Homeserver:
    server = Homeserver()
    server.timeline_limit = server.page_size = 2
    for index in range(7):
        server.message(ENABLED, DANA, f"enabled line {index}", 1000 + index)
        server.message(OTHER, DANA, f"private canary {index}", 1000 + index)
    return server


def test_the_adapter_only_reads(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    server, store = busy_server(), Recorder()

    async def run() -> None:
        reader = matrix.MatrixReader(ORIGIN, "fixture-token", transport=server.transport)
        await matrix.sync_once(reader, store)
        server.message(ENABLED, DANA, "a later line", 2000)
        server.redact(ENABLED, "$event1", 2001)
        await matrix.sync_once(reader, store)
        await reader.close()

    asyncio.run(run())
    assert server.requests and {method for method, _, _ in server.requests} == {"GET"}
    for _, path, _ in server.requests:
        assert any(re.fullmatch(allowed, path) for allowed in ALLOWED), path
    assert {
        params.get("set_presence") for _, path, params in server.requests if path.endswith("/sync")
    } == {"offline"}
    # Only the enabled room was asked about, stored or logged.
    assert store.applied and {room for room, _ in store.applied} == {ENABLED}
    assert "private" not in str(store.applied)
    for secret in ("canary", OTHER, "private%3A", "enabled line", "fixture-token"):
        assert secret not in caplog.text


@pytest.mark.parametrize(
    "method,path",
    [
        ("PUT", "/_matrix/client/v3/rooms/x/send/m.room.message/1"),
        ("POST", "/_matrix/client/v3/rooms/x/receipt/m.read/$event"),
        ("POST", "/_matrix/client/v3/rooms/x/read_markers"),
        ("PUT", "/_matrix/client/v3/rooms/x/typing/@owner:example.test"),
        ("PUT", "/_matrix/client/v3/presence/@owner:example.test/status"),
        ("POST", "/_matrix/client/v3/rooms/x/join"),
        ("PUT", "/_matrix/client/v3/rooms/x/redact/$event/1"),
        ("POST", "/_matrix/client/v3/sync"),
        ("DELETE", "/_matrix/client/v3/sync"),
        ("GET", "/_matrix/client/v3/rooms/x/join"),
        ("GET", "/_matrix/client/v3/sync/../rooms/x/send"),
    ],
)
def test_anything_but_a_listed_read_is_refused_before_it_leaves(method: str, path: str) -> None:
    server = Homeserver()

    async def run() -> None:
        reader = matrix.MatrixReader(ORIGIN, "fixture-token", transport=server.transport)
        # The reader's own client, so that this covers the hook it is really built with.
        request = reader._client.build_request(method, path)
        try:
            await reader._client.send(request)
        finally:
            await reader.close()

    with pytest.raises(matrix.ForbiddenRequest):
        asyncio.run(run())
    assert server.requests == []


def test_redirects_are_not_followed() -> None:
    seen: list[str] = []

    def redirect(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.host)
        return httpx2.Response(307, headers={"Location": "https://elsewhere.example.test/x"})

    async def run() -> None:
        reader = matrix.MatrixReader(
            ORIGIN, "fixture-token", transport=httpx2.MockTransport(redirect)
        )
        try:
            await reader.sync(None)
        finally:
            await reader.close()

    with pytest.raises(matrix.BridgeUnavailable):
        asyncio.run(run())
    assert seen == ["simulator"]


@pytest.mark.parametrize("flag", [None, "", "false"])
def test_the_adapter_is_off_by_default(flag: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("RELANCE_MATRIX_BRIDGE", "RELANCE_MATRIX_ORIGIN", "RELANCE_MATRIX_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    if flag is not None:
        monkeypatch.setenv("RELANCE_MATRIX_BRIDGE", flag)
    assert bridge_from_env("unused", None, uuid4()) is None  # type: ignore[arg-type]


def test_the_default_deployment_does_not_turn_it_on() -> None:
    root = Path(__file__).resolve().parents[2]
    assert "MATRIX" not in (root / "compose.yaml").read_text()
