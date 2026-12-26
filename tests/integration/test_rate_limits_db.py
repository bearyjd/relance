"""P5-07: login and command limits held by PostgreSQL, under each service's own grants."""

import os
import secrets
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import psycopg
import pytest
from argon2 import PasswordHasher
from psycopg.conninfo import make_conninfo

from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.relay.store import COMMAND_LIMIT, LIMITED, RelayStore
from relance.web.auth import LOGIN_FAILURES, Sessions

NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
MINUTE = timedelta(seconds=60)
SECOND = timedelta(seconds=1)
VERIFIER = PasswordHasher().hash(secrets.token_urlsafe(32))
ROLES = {"relance_web": "rate_web_fixture", "relance_relay": "rate_relay_fixture"}
RESET = (
    "UPDATE core.login_attempts SET attempts = '{}'",
    "UPDATE relay.command_rate SET attempts = '{}', told_at = NULL",
    "TRUNCATE relay.commands",
)


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def urls() -> Iterator[dict[str, str]]:
    """Logins that hold exactly the deployed web and relay grants."""
    url = os.environ["DATABASE_URL"]
    migrate(url)
    password = secrets.token_hex(24)
    with psycopg.connect(url) as connection:
        for statement in RESET:
            connection.execute(statement)
        connection.execute(
            "CREATE OR REPLACE VIEW core.compose_deployment AS "
            "SELECT value FROM core.settings WHERE key = 'compose_deployment'"
        )
        for service, role in ROLES.items():
            connection.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
            for grant in GRANTS:
                if service in grant:
                    # Only this role: some grants name two services at once.
                    changed = grant.replace("relance_ingest, ", "").replace(service, role)
                    connection.execute(changed)
    try:
        yield {
            name: make_conninfo(url, user=role, password=password) for name, role in ROLES.items()
        }
    finally:
        with psycopg.connect(url) as connection:
            for statement in RESET:
                connection.execute(statement)
            for role in ROLES.values():
                connection.execute(f"DROP OWNED BY {role}")
                connection.execute(f"DROP ROLE {role}")


def sessions(urls: dict[str, str], clock: Clock) -> Sessions:
    return Sessions(urls["relance_web"], VERIFIER, clock=clock)


def relay(urls: dict[str, str], clock: Clock) -> RelayStore:
    return RelayStore(urls["relance_relay"], clock=clock)


def together[T](count: int, call: Callable[[int], T]) -> list[T]:
    barrier = Barrier(count)

    def one(number: int) -> T:
        barrier.wait(10)
        return call(number)

    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(one, range(count)))


def test_login_attempts_survive_a_restart(urls: dict[str, str]) -> None:
    clock = Clock()
    for _ in range(LOGIN_FAILURES):
        assert sessions(urls, clock).take_attempt(known_device=False)
    clock.now = NOW + MINUTE - SECOND
    assert not sessions(urls, clock).take_attempt(known_device=False)
    assert sessions(urls, clock).take_attempt(known_device=True)
    clock.now = NOW + MINUTE
    assert sessions(urls, clock).take_attempt(known_device=False)


def test_concurrent_login_attempts_cannot_pass_the_limit(urls: dict[str, str]) -> None:
    clock = Clock()
    taken: list[bool] = together(
        24, lambda _: sessions(urls, clock).take_attempt(known_device=False)
    )
    assert taken.count(True) == LOGIN_FAILURES
    sessions(urls, clock).clear_attempts(known_device=False)
    assert sessions(urls, clock).take_attempt(known_device=False)


def test_commands_are_limited_across_a_restart(urls: dict[str, str]) -> None:
    clock = Clock()
    for stamp in range(COMMAND_LIMIT):
        assert relay(urls, clock).claim(stamp, "open", "received") is True
    clock.now = NOW + MINUTE - SECOND
    assert relay(urls, clock).claim(100, "open", "received") == LIMITED
    assert relay(urls, clock).claim(101, "open", "received") is False
    # Neither a stale command nor a repeat takes a place.
    assert relay(urls, clock).claim(102, "open", "expired") is True
    assert relay(urls, clock).claim(0, "open", "received") is False
    clock.now = NOW + MINUTE
    # A limited command stays claimed; the owner's new one runs.
    assert relay(urls, clock).claim(100, "open", "received") is False
    assert relay(urls, clock).claim(103, "open", "received") is True
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        assert connection.execute(
            "SELECT received_ts_ms, outcome FROM relay.commands "
            "WHERE received_ts_ms >= 100 ORDER BY 1"
        ).fetchall() == [(100, "limited"), (101, "limited"), (102, "expired"), (103, "received")]


def test_concurrent_commands_cannot_pass_the_limit(urls: dict[str, str]) -> None:
    clock = Clock()
    claimed: list[object] = together(
        COMMAND_LIMIT + 10, lambda number: relay(urls, clock).claim(number, "open", "received")
    )
    assert claimed.count(True) == COMMAND_LIMIT
    assert claimed.count(LIMITED) == 1 and claimed.count(False) == 9


@pytest.mark.parametrize(
    "service,statement",
    [
        ("relance_web", "INSERT INTO core.login_attempts (bucket) VALUES ('known')"),
        ("relance_web", "DELETE FROM core.login_attempts"),
        ("relance_web", "UPDATE core.login_attempts SET bucket = 'known'"),
        ("relance_web", "SELECT attempts FROM relay.command_rate"),
        ("relance_relay", "INSERT INTO relay.command_rate DEFAULT VALUES"),
        ("relance_relay", "DELETE FROM relay.command_rate"),
        ("relance_relay", "SELECT attempts FROM core.login_attempts"),
    ],
)
def test_neither_service_can_add_remove_or_reach_the_other_limit(
    urls: dict[str, str], service: str, statement: str
) -> None:
    with (
        psycopg.connect(urls[service]) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        connection.execute(statement.encode())
