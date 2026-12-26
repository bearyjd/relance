"""The short wait for a VIP or urgent text, as the worker's restricted role on a simulated clock."""

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx2
import psycopg
import pytest
from test_extraction_dispatch_db import Model, role, second
from test_proposal_writes_db import Chat, database_url, migrated

from relance.extraction.dispatch import Extractor
from relance.extraction.leases import Connection, Leases
from relance.extraction.queue import collect_events
from relance.extraction.reader import IngestReader
from relance.ingest.app import create_app

__all__ = ["database_url", "migrated", "role"]


class World:
    """Conversations and one long-lived extractor. Only `now` moves the queue's clock."""

    def __init__(self, url: str, role: str, monkeypatch: pytest.MonkeyPatch) -> None:
        # Later than the database's own clock, which still stamps retries and lease ends.
        self.start = self.now = datetime.now(UTC) + timedelta(minutes=1)
        self.chat, self.role, self.model = Chat(url), role, Model()
        locked = Leases._locked_time

        def simulated(connection: Connection) -> datetime:
            locked(connection)
            return self.now

        monkeypatch.setattr(Leases, "_locked_time", staticmethod(simulated))

    def play(self, scene: Callable[[], Awaitable[None]]) -> None:
        async def run() -> None:
            token = secrets.token_hex(24)
            transport = httpx2.ASGITransport(app=create_app(self.chat.ingest, token))
            self.reader = IngestReader("http://ingest", token, transport=transport)
            self.extractor = Extractor(
                self.role, self.reader, self.chat.protector, self.model, crm=True, knowledge=True
            )
            try:
                await scene()
            finally:
                await self.reader.aclose()

        asyncio.run(run())

    async def say(self, chat: Chat, text: str, *, author: str | None = None) -> None:
        chat.say(author or chat.contact, text)
        await collect_events(chat.queue, self.reader)
        chat.run(
            "UPDATE core.extraction_pending SET last_activity_at = %s "
            "WHERE event_seq = (SELECT max(event_seq) FROM core.extraction_pending)",
            self.now,
        )

    async def at(self, minutes: float) -> list[str]:
        """Move the clock, run the job once and return the texts that the model was given."""
        self.now = self.start + timedelta(minutes=minutes)
        self.model.prompts.clear()
        await self.extractor.run(self.now)
        return sorted(row["text"] for prompt in self.model.prompts for row in prompt["new"])

    def mark(self, person: str, vip: bool) -> None:
        [updated] = self.chat.rows(
            "SELECT crm.web_set_vip(contact_id, %s) AS updated FROM ingest.identities "
            "WHERE value = %s",
            vip,
            person,
        )
        assert updated["updated"]


@pytest.fixture
def world(database_url: str, role: str, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(database_url, role, monkeypatch)


def test_a_vip_and_urgent_text_wait_two_minutes_and_others_ten(world: World) -> None:
    ordinary, urgent = world.chat, second(world.chat)
    vip, group = second(world.chat), second(world.chat, group=True)

    async def scene() -> None:
        await world.say(ordinary, "Good morning")
        await world.say(urgent, "Could you send the map by tomorrow?")
        await world.say(vip, "Nice weather")
        await world.say(group, "Hello everyone", author=vip.contact)
        world.mark(vip.contact, True)
        assert await world.at(1.99) == []
        assert await world.at(2) == [
            "Could you send the map by tomorrow?",
            "Hello everyone",
            "Nice weather",
        ]
        assert await world.at(9.99) == []
        assert await world.at(10) == ["Good morning"]

    world.play(scene)
    assert world.chat.pending() == set()


def test_a_changed_vip_mark_applies_to_work_that_is_already_waiting(world: World) -> None:
    added, removed = world.chat, second(world.chat)

    async def scene() -> None:
        await world.say(added, "Good morning")
        await world.say(removed, "Good evening")
        world.mark(removed.contact, True)
        assert await world.at(1) == []
        world.mark(removed.contact, False)
        assert await world.at(5) == []
        world.mark(added.contact, True)
        assert await world.at(5.5) == ["Good morning"]
        assert await world.at(9.99) == []
        assert await world.at(10) == ["Good evening"]

    world.play(scene)


def test_a_stream_of_urgent_messages_is_still_batched(world: World) -> None:
    passes: dict[int, int] = {}

    async def scene() -> None:
        for minute in range(61):
            if texts := await world.at(minute):
                passes[minute] = len(texts)
            if minute % 3 == 0 and minute < 60:
                await world.say(world.chat, f"Urgent: synthetic note {minute}")

    world.play(scene)
    # Twenty messages, each followed by a two minute gap, would be twenty passes without the limit.
    assert passes == {2: 1, 12: 3, 23: 4, 33: 3, 44: 4, 54: 3}
    assert len(world.chat.pending()) == 2


def test_the_vip_check_answers_only_for_waiting_work_that_consent_covers(world: World) -> None:
    async def scene() -> None:
        await world.say(world.chat, "Good morning")

    world.play(scene)
    [message] = world.chat.pending()
    other = second(world.chat)

    def vip(scope: UUID) -> bool:
        with psycopg.connect(world.role) as connection:
            row = connection.execute("SELECT crm.vip_waiting(%s, %s)", (scope, [message]))
            return row.fetchone() == (True,)

    assert not vip(world.chat.scope)
    world.mark(world.chat.contact, True)
    assert vip(world.chat.scope)
    assert not vip(other.scope)
    world.chat.run(
        "UPDATE ingest.conversations SET enabled = false WHERE id = %s", world.chat.scope
    )
    assert not vip(world.chat.scope)
    world.chat.run("UPDATE ingest.conversations SET enabled = true WHERE id = %s", world.chat.scope)
    world.chat.run("DELETE FROM core.extraction_pending")
    assert not vip(world.chat.scope)
