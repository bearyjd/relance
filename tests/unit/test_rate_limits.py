"""Login and command limits under a simulated clock, against a stand-in database."""

import asyncio
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import httpx2
import psycopg
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from relance.db.rate import admit
from relance.ingest.store import IngestStore
from relance.relay.service import TOO_MANY, Relay
from relance.relay.store import COMMAND_LIMIT, LIMITED, RelayStore
from relance.web.auth import LOGIN_FAILURES, Sessions
from relance.web.browser import DEVICE, create_app

NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
MINUTE = timedelta(seconds=60)
SECOND = timedelta(seconds=1)
PASSWORD = "example fixture"  # noqa: S105
VERIFIER = PasswordHasher().hash(PASSWORD)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def test_the_window_admits_the_limit_and_drains_while_refusing() -> None:
    times: list[datetime] = []
    for second in range(3):
        times, allowed = admit(times, NOW + second * SECOND, limit=3, window=MINUTE)
        assert allowed
    # Refusals add nothing, however many there are.
    for second in range(3, 60):
        times, allowed = admit(times, NOW + second * SECOND, limit=3, window=MINUTE)
        assert not allowed and len(times) == 3
    times, allowed = admit(times, NOW + MINUTE, limit=3, window=MINUTE)
    assert allowed and len(times) == 3


def test_a_clock_that_goes_back_cannot_extend_a_refusal_past_one_window() -> None:
    earlier = NOW - timedelta(days=30)
    times, allowed = admit([NOW] * 3, earlier, limit=3, window=MINUTE)
    assert not allowed and times == [earlier] * 3
    times, allowed = admit(times, earlier + MINUTE, limit=3, window=MINUTE)
    assert allowed and times == [earlier + MINUTE]


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[datetime]]:
    """Stand in for core.login_attempts. It outlives every Sessions object, as the table does."""
    table: dict[str, list[datetime]] = {"known": [], "unknown": []}

    def execute(query: str, values: tuple[Any, ...] = ()) -> MagicMock:
        result = MagicMock()
        result.fetchone.return_value = None
        if query.startswith("SELECT attempts"):
            found = table.get(values[0])
            result.fetchone.return_value = None if found is None else (list(found),)
        elif query.startswith("UPDATE core.login_attempts SET attempts = %s"):
            table[values[1]] = values[0]
        elif query.startswith("UPDATE core.login_attempts SET attempts = '{}'"):
            table[values[0]] = []
        return result

    connect = MagicMock()
    connect.return_value.__enter__.return_value.execute.side_effect = execute
    monkeypatch.setattr("relance.web.auth.psycopg.connect", connect)
    return table


def browser(clock: Clock) -> TestClient:
    """A freshly started web process."""
    sessions = Sessions("postgresql:///synthetic_test", VERIFIER, clock=clock)
    app = create_app(MagicMock(spec=IngestStore), sessions, MagicMock(), ["relance.example.test"])
    return TestClient(app, base_url="https://relance.example.test", follow_redirects=False)


def sign_in(client: TestClient, password: str) -> int:
    client.cookies.delete("__Host-relance-session")
    page = client.get("/login")
    token = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert token is not None
    return client.post("/login", data={"csrf": token[1], "password": password}).status_code


def test_failures_survive_a_restart_and_expire(rows: dict[str, list[datetime]]) -> None:
    clock = Clock()
    with browser(clock) as client:
        assert [sign_in(client, "wrong") for _ in range(3)] == [401] * 3
    with browser(clock) as client:
        assert [sign_in(client, "wrong") for _ in range(2)] == [401] * 2
        assert sign_in(client, PASSWORD) == 429
    with browser(clock) as client:
        clock.now = NOW + MINUTE - SECOND
        assert sign_in(client, PASSWORD) == 429
        clock.now = NOW + MINUTE
        assert sign_in(client, PASSWORD) == 303
    assert rows == {"known": [], "unknown": []}


def test_strangers_cannot_fill_the_limit_of_a_browser_that_signed_in(
    rows: dict[str, list[datetime]],
) -> None:
    clock = Clock()
    with browser(clock) as owner, browser(clock) as stranger:
        assert sign_in(owner, PASSWORD) == 303
        device = owner.cookies[DEVICE]
        assert [sign_in(stranger, "wrong") for _ in range(LOGIN_FAILURES)] == [401] * 5
        assert sign_in(stranger, PASSWORD) == 429
        stranger.cookies.set(DEVICE, "forged", domain="relance.example.test")
        assert sign_in(stranger, PASSWORD) == 429
        assert sign_in(owner, PASSWORD) == 303
        # The owner's browser is limited too, and its success does not reopen the strangers'.
        assert [sign_in(owner, "wrong") for _ in range(LOGIN_FAILURES)] == [401] * 5
        assert sign_in(owner, PASSWORD) == 429
        assert len(rows["unknown"]) == LOGIN_FAILURES
    # A new password forgets every browser.
    rotated = Sessions("postgresql:///synthetic_test", PasswordHasher().hash("rotated fixture"))
    assert rotated.device_token() != device


def test_a_missing_row_or_database_refuses_without_checking_the_password(
    rows: dict[str, list[datetime]], monkeypatch: pytest.MonkeyPatch
) -> None:
    checked = MagicMock()
    monkeypatch.setattr(Sessions, "password_matches", checked)
    del rows["unknown"]
    with browser(Clock()) as client:
        assert sign_in(client, PASSWORD) == 429
        broken = MagicMock(side_effect=psycopg.OperationalError)
        monkeypatch.setattr("relance.web.auth.psycopg.connect", broken)
        client.cookies.clear()
        page = client.get("/login")
        token = re.search(r'name="csrf" value="([^"]+)"', page.text)
        assert token is not None
        result = client.post("/login", data={"csrf": token[1], "password": PASSWORD})
        assert result.status_code == 503
    checked.assert_not_called()


def command_database(
    monkeypatch: pytest.MonkeyPatch, rate: tuple[list[datetime], datetime | None] | None
) -> tuple[RelayStore, MagicMock]:
    connect = MagicMock()
    monkeypatch.setattr("relance.relay.store.psycopg.connect", connect)
    execute: MagicMock = connect.return_value.__enter__.return_value.execute
    execute.return_value.fetchone.side_effect = [(1,), rate]
    return RelayStore("postgresql://unused", clock=Clock()), execute


@pytest.mark.parametrize(
    "rate,answer",
    [
        (([], None), True),
        (([NOW] * COMMAND_LIMIT, None), LIMITED),
        (([NOW] * COMMAND_LIMIT, NOW - MINUTE), LIMITED),
        (([NOW] * COMMAND_LIMIT, NOW - SECOND), False),
        (([NOW] * COMMAND_LIMIT, NOW + MINUTE), LIMITED),
        (None, False),
    ],
)
def test_a_claim_takes_a_place_or_records_the_command_as_limited(
    monkeypatch: pytest.MonkeyPatch,
    rate: tuple[list[datetime], datetime | None] | None,
    answer: object,
) -> None:
    store, execute = command_database(monkeypatch, rate)
    assert store.claim(100, "open", "received") == answer
    marked = "outcome = 'limited'" in execute.call_args.args[0]
    assert marked is (answer is not True)


def test_a_command_that_will_not_run_takes_no_place(monkeypatch: pytest.MonkeyPatch) -> None:
    store, execute = command_database(monkeypatch, None)
    assert store.claim(100, "open", "expired") is True
    execute.assert_called_once()


@pytest.mark.parametrize("claimed,replies", [(LIMITED, 1), (False, 0)])
def test_a_limited_command_never_runs_and_is_answered_at_most_once(
    claimed: object, replies: int
) -> None:
    owner = UUID("00000000-0000-4000-8000-000000000001")
    store = MagicMock(spec=RelayStore)
    store.sent_refs.return_value = None
    store.claim.return_value = claimed
    dispatch = MagicMock()
    posted: list[bytes] = []

    def gateway(request: httpx2.Request) -> httpx2.Response:
        posted.append(request.content)
        return httpx2.Response(200, json={"timestamp": 1})

    async def work() -> None:
        transport = httpx2.MockTransport(gateway)
        async with httpx2.AsyncClient(transport=transport, base_url="http://gateway") as client:
            relay = Relay(
                store, client, secrets.token_hex(8), owner, dispatch=dispatch, clock=Clock()
            )
            sent = int(NOW.timestamp() * 1000)
            data = {"timestamp": sent, "message": "open"}
            await relay.handle({"sourceUuid": str(owner), "dataMessage": data})

    asyncio.run(work())
    dispatch.assert_not_called()
    store.finish.assert_not_called()
    assert len(posted) == replies
    assert all(TOO_MANY.encode() in body for body in posted)
