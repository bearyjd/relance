"""The daily limit on model calls holds across workers, retries and crashes, and loses no work."""

import secrets
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy.engine import make_url
from test_extraction_dispatch_db import Model, role, second, step
from test_proposal_writes_db import Chat, database_url, migrated

from relance.deploy import GRANTS
from relance.extraction.budget import BudgetSpent, CallBudget
from relance.extraction.provider import ExtractionInput
from relance.extraction.queue import ExtractionQueue
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app

__all__ = ["database_url", "migrated", "role"]
WORK = "SELECT message_id, attempts, lease_id FROM core.extraction_pending ORDER BY event_seq"


def counted(chat: Chat) -> int:
    [row] = chat.rows("SELECT calls FROM core.model_calls")
    return int(row["calls"])


def next_day(chat: Chat) -> None:
    chat.run("UPDATE core.model_calls SET day = day - 1")


def test_concurrent_calls_never_pass_the_limit(database_url: str, role: str) -> None:
    chat = Chat(database_url)
    chat.run("UPDATE core.model_calls SET day = current_date - 1, calls = 12")

    def worker(_: int) -> int:
        calls, made = CallBudget(role, 12), 0  # Each has its own connection, like a process.
        for _attempt in range(5):
            try:
                calls.take()
            except BudgetSpent:
                continue
            made += 1
        return made

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(worker, range(8))) == 12
    assert counted(chat) == 12


def test_a_second_call_waits_for_the_first_to_be_counted(database_url: str, role: str) -> None:
    chat = Chat(database_url)
    today = datetime.now(UTC).date()
    with ThreadPoolExecutor(1) as pool:
        with psycopg.connect(role) as first:
            first.execute("SELECT 1 FROM core.model_calls FOR UPDATE")
            first.execute("UPDATE core.model_calls SET day = %s, calls = 1", (today,))
            waiting = pool.submit(CallBudget(role, 1).take)
            for _ in range(200):
                if chat.rows("SELECT 1 FROM pg_stat_activity WHERE wait_event = 'transactionid'"):
                    break
                chat.run("SELECT pg_sleep(0.02)")
            else:
                raise AssertionError("The second call did not wait")
        with pytest.raises(BudgetSpent):
            waiting.result(timeout=5)
    assert counted(chat) == 1


def test_concurrent_workers_make_only_the_calls_that_are_left(database_url: str, role: str) -> None:
    chat, models = Chat(database_url), [Model() for _ in range(3)]
    for scope in (chat, *(second(chat) for _ in range(5))):
        scope.them("Could you send the pretend survey")
    with ThreadPoolExecutor(3) as pool:
        stored = list(pool.map(lambda model: step(chat, role, model, calls=4), models))
    assert sum(stored) == sum(len(model.prompts) for model in models) == counted(chat) == 4
    assert [(row["attempts"], row["lease_id"]) for row in chat.rows(WORK)] == [(0, None)] * 2


class Unusable(Model):
    async def extract(self, request: ExtractionInput) -> object:
        await super().extract(request)
        return {"unexpected": True}


def test_every_retry_is_counted(database_url: str, role: str) -> None:
    chat, model = Chat(database_url), Unusable()
    chat.them("Could you send the pretend survey")
    # An unusable answer is asked for twice, which is one failed attempt.
    assert step(chat, role, model, calls=3) == 0
    assert (len(model.prompts), counted(chat), chat.rows(WORK)[0]["attempts"]) == (2, 2, 1)
    chat.retry()
    # The limit ends the second attempt halfway. That is not another failure.
    assert step(chat, role, model, calls=3) == 0
    assert step(chat, role, model, calls=3) == 0
    [row] = chat.rows(WORK)
    assert (len(model.prompts), counted(chat)) == (3, 3)
    assert (row["attempts"], row["lease_id"]) == (1, None)


class Stopped(BaseException):
    """The process ends here."""


def test_a_crash_after_counting_uses_up_the_call(database_url: str, role: str) -> None:
    chat, model = Chat(database_url), Model()
    source = chat.message(chat.them("Could you send the pretend survey"))

    def crash() -> None:
        raise Stopped

    model.before = crash
    for calls in (1, 2):
        with pytest.raises(Stopped):
            step(chat, role, model, calls=2)
        assert counted(chat) == calls
        chat.run("UPDATE core.extraction_pending SET lease_until = now()")
    # A worker started again finds no call left, and the work is still there.
    model.before = lambda: None
    assert step(chat, role, model, calls=2) == 0
    assert (len(model.prompts), counted(chat)) == (2, 2)
    assert [(row["message_id"], row["attempts"]) for row in chat.rows(WORK)] == [(source, 0)]
    next_day(chat)
    assert step(chat, role, model, calls=2) == 1 and chat.pending() == set()


@pytest.fixture
def web(database_url: str) -> Iterator[str]:
    """The URL of a role with only the web service's rights on what Settings counts."""
    name, password = f"web_{uuid4().hex}", secrets.token_hex(16)
    tables = ("core.model_calls", "core.extraction_pending")
    grants = [row for row in GRANTS if any(name in row for name in tables) and "_web" in row]
    assert len(grants) == 2
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {name} LOGIN PASSWORD '{password}'".encode())
        try:
            for grant in ("GRANT USAGE ON SCHEMA core TO relance_web", *grants):
                admin.execute(grant.replace("relance_web", name).encode())
            url = make_url(database_url).set(username=name, password=password)
            yield url.render_as_string(hide_password=False)
        finally:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


def test_queued_work_waits_visibly_and_resumes_the_next_day(
    database_url: str, role: str, web: str
) -> None:
    chat, model = Chat(database_url), Model()
    other = second(chat)
    chat.them("Could you send the pretend survey")
    other.them("Could you book the pretend room")
    sessions = MagicMock(spec=Sessions)
    sessions.active.return_value, sessions.csrf.return_value = True, "fixture"
    app = create_app(
        chat.ingest,
        sessions,
        MagicMock(list_conversations=AsyncMock(return_value=[])),
        ["relance.example.test"],
        queue=ExtractionQueue(web),
        budget=CallBudget(web, 1),
    )

    def settings() -> str:
        with TestClient(app, base_url="https://relance.example.test") as client:
            client.cookies.set(SESSION, "fixture")
            return str(client.get("/settings").text)

    assert step(chat, role, model, calls=1) == 1
    before = chat.rows("SELECT * FROM core.extraction_pending")
    assert [row["conversation_id"] for row in before] == [other.scope]
    # Later passes, and later messages, change nothing about the work that waits.
    assert step(chat, role, model, calls=1) == 0 and len(model.prompts) == 1
    [row] = chat.rows("SELECT * FROM core.extraction_pending")
    assert (row["attempts"], row["lease_id"]) == (0, None)
    assert row["ready_at"] == before[0]["ready_at"]
    tomorrow = datetime.now(UTC).date() + timedelta(days=1)
    text = settings()
    assert "Today's limit of 1 model calls is reached" in text
    assert f"until {tomorrow} 00:00 UTC." in text
    assert "Queued · 1 message<" in text

    next_day(chat)
    assert "model calls" not in settings()
    assert step(chat, role, model, calls=1) == 1
    assert chat.pending() == set() and counted(chat) == 1
    assert len(chat.items()) == 2


@pytest.mark.parametrize("back", [1, 2, 3, 20_000])
def test_a_clock_that_goes_back_and_returns_does_not_reset_the_count(
    database_url: str, role: str, web: str, back: int
) -> None:
    chat, today = Chat(database_url), datetime.now(UTC)
    now = today
    calls = CallBudget(role, 3, clock=lambda: now)
    settings = CallBudget(web, 3, clock=lambda: now)
    calls.take()
    now = today - timedelta(days=back)
    assert calls.available()
    calls.take()  # A call made while the clock is wrong counts for the same real day.
    now = today
    calls.take()
    for _ in range(2):  # The clock can do so more than once.
        for days in (back, back + 5, 0):
            now = today - timedelta(days=days)
            assert not calls.available()
            with pytest.raises(BudgetSpent):
                calls.take()
    end = datetime.combine(today.date() + timedelta(days=1), datetime.min.time(), UTC)
    assert settings.spent_until() == end and counted(chat) == 3
    now = today + timedelta(days=1)
    calls.take()
    assert counted(chat) == 1


def test_a_corrected_clock_blocks_extraction_until_the_end_of_tomorrow_at_most(
    database_url: str, role: str, web: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat, model, today = Chat(database_url), Model(), datetime.now(UTC)
    now = today + timedelta(days=400)
    # CallBudget keeps its clock as a default argument, so it is replaced where it is built.
    monkeypatch.setattr(
        "relance.extraction.dispatch.CallBudget",
        lambda url, calls: CallBudget(url, calls, clock=lambda: now),
    )
    settings = CallBudget(web, 1, clock=lambda: now)
    chat.them("Could you send the pretend survey")
    second(chat).them("Could you book the pretend room")
    assert step(chat, role, model, calls=1) == 1  # The limit is used up on the wrong day.

    end = datetime.combine(today.date() + timedelta(days=2), datetime.min.time(), UTC)
    for days in (0, 1):
        now = today + timedelta(days=days)
        assert step(chat, role, model, calls=1) == 0
        assert settings.spent_until() == end  # Settings does not move the promised time.
    now = today + timedelta(days=2)
    assert step(chat, role, model, calls=1) == 1
    assert chat.pending() == set() and len(model.prompts) == 2
