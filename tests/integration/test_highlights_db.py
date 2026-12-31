"""Run the scheduler for simulated days against PostgreSQL, as the restricted relay role."""

import asyncio
import json
import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from itertools import count, pairwise
from secrets import token_hex
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx2
import psycopg
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.conninfo import make_conninfo

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.store import IngestStore
from relance.relay.actions import CommandRunner
from relance.relay.commands import Command, Quoted, Verb
from relance.relay.highlights import Rules
from relance.relay.scheduler import Scheduler
from relance.relay.service import MAX_MESSAGE, TAG, Relay
from relance.relay.store import Draft, Ref, RelayStore

OWNER = UUID("00000000-0000-4000-8000-000000000001")
ORIGIN = "https://relance.example"
ROLE = "relance_highlight_fixture"
NEW_YORK = ZoneInfo("America/New_York")
DAY = datetime(2026, 3, 4, tzinfo=UTC)  # A Wednesday, midnight in the owner's zone.
BODY = "canary body text"
MINUTE = timedelta(minutes=1)

Respond = Callable[[httpx2.Request], httpx2.Response]


stamps = count(1760000000000)


def accept(_: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json={"timestamp": next(stamps)})


class OneConnection(RelayStore):
    """The real store without a login per transaction, which would dominate these tests."""

    def __init__(self, connection: psycopg.Connection) -> None:
        super().__init__("")
        self._open = connection

    def _connect(self) -> Any:
        @contextmanager
        def transaction() -> Iterator[psycopg.Connection]:
            with self._open.transaction():
                yield self._open

        return transaction()


@dataclass
class World:
    """The owner's database, a simulated clock and a gateway that records what it is sent."""

    admin: str
    relay: str
    conversation: UUID
    identity: UUID
    contact: UUID
    ingest: IngestStore
    sender: str
    now: datetime = DAY
    rules: Rules = field(default_factory=lambda: Rules(ZoneInfo("UTC")))
    respond: Respond = accept
    sent: list[tuple[datetime, str]] = field(default_factory=list)
    messages: int = 0
    arrivals: list[tuple[datetime, Callable[[], object]]] = field(default_factory=list)

    def gateway(self, request: httpx2.Request) -> httpx2.Response:
        response = self.respond(request)
        self.sent.append((self.now, json.loads(request.content)["text"]))
        return response

    async def _walk(self, until: datetime, step: timedelta) -> None:
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(self.gateway), base_url="http://gateway"
        ) as client:
            with psycopg.connect(self.relay, autocommit=True) as connection:
                await self._ticks(until, step, client, OneConnection(connection))

    async def _ticks(
        self, until: datetime, step: timedelta, client: httpx2.AsyncClient, store: RelayStore
    ) -> None:
        while self.now < until:
            for arrival in [a for a in self.arrivals if a[0] <= self.now]:
                self.arrivals.remove(arrival)
                arrival[1]()
            # Rebuilt for every tick, as after a restart: only PostgreSQL remembers.
            relay = Relay(store, client, "example", OWNER)
            await Scheduler(relay, store, self.rules, ORIGIN, clock=lambda: self.now).tick()
            self.now += step

    def run(self, until: datetime, step: timedelta = 10 * MINUTE) -> None:
        asyncio.run(self._walk(until, step))

    def tick(self, at: datetime) -> None:
        self.now = at
        self.run(at + MINUTE, MINUTE)

    def later(self, at: datetime, summary: str, **changes: Any) -> None:
        """An item that extraction creates once the clock reaches this time."""
        self.arrivals.append((at, lambda: self.item(at, summary, **changes)))

    def named(self, title: str) -> list[datetime]:
        return [at for at, text in self.sent if text.startswith(TAG) and title in text]

    def batches(self) -> list[str]:
        """The candidate highlights. The weekly review only counts candidates."""
        return [text for _, text in self.sent if "to review: " in text]

    def message(self, at: datetime, text: str = BODY) -> tuple[UUID, int]:
        self.messages += 1
        stamp = int(at.timestamp() * 1000) + self.messages
        stored = self.ingest.ingest(
            {"sourceUuid": self.sender, "dataMessage": {"timestamp": stamp, "message": text}}
        )
        assert stored is not None
        return stored, stamp

    def item(self, at: datetime, summary: str = "Send the example", **changes: Any) -> int:
        source, _ = self.message(at)
        values = {"kind": "ask", "due_at": None, **changes}
        with psycopg.connect(self.admin) as connection:
            row = connection.execute(
                "INSERT INTO crm.items (kind, channel, conversation_id, identity_id, summary, "
                "confidence, due_at, created_at, updated_at) "
                "VALUES (%s, 'signal', %s, %s, %s, 0.9, %s, %s, %s) RETURNING ref, id",
                (values["kind"], self.conversation, self.identity, summary, values["due_at"])
                + (at, at),
            ).fetchone()
            assert row is not None
            connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (row[1], source))
        return int(row[0])

    def candidate(self, at: datetime, subject: str) -> int:
        source, _ = self.message(at)
        with psycopg.connect(self.admin) as connection:
            row = connection.execute(
                "INSERT INTO knowledge.candidates (kind, conversation_id, identity_id, subject, "
                "body, confidence, created_at, updated_at) "
                "VALUES ('person_fact', %s, %s, %s, 'canary note body', 0.9, %s, %s) "
                "RETURNING ref, id",
                (self.conversation, self.identity, subject, at, at),
            ).fetchone()
            assert row is not None
            for table in ("candidate_sources", "candidate_dependencies"):
                connection.execute(
                    f"INSERT INTO knowledge.{table} "  # noqa: S608
                    "(candidate_id, message_id, source_version_set) VALUES (%s, %s, true)",
                    (row[1], source),
                )
        return int(row[0])

    def notes(self, now: datetime) -> list[int]:
        """The candidates a highlight may show, read as the relay."""
        with psycopg.connect(self.relay) as connection:
            rows = connection.execute("SELECT ref FROM relay.pending_candidates(%s)", (now,))
            return [row[0] for row in rows]

    def execute(self, statement: str, *values: object) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.admin) as connection:
            cursor = connection.execute(statement.encode(), values)
            return cursor.fetchall() if cursor.description else []

    def no_reply_needed(self) -> None:
        """Leave everyone out of the lists, for tests about items alone.

        Other test files leave people behind in the shared database.
        """
        self.execute(
            "INSERT INTO crm.follow_ups (contact_id, later_on) "
            "SELECT id, '9999-01-01' FROM ingest.contacts"
        )
        self.execute(
            "INSERT INTO crm.answered (identity_id, upto) "
            "SELECT id, 'infinity' FROM ingest.identities"
        )

    def vip(self) -> None:
        self.execute(
            "INSERT INTO crm.contact_prefs (contact_id, vip) VALUES (%s, true)", self.contact
        )


CLEAR = (
    "TRUNCATE relay.outbound, relay.outbound_refs, relay.commands, relay.highlights, "
    "crm.follow_ups, crm.answered, crm.items, knowledge.candidates CASCADE"
)


@pytest.fixture
def world() -> Iterator[World]:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    password, sender = token_hex(24), str(uuid4())
    ingest = IngestStore(url, FieldProtector(AESGCM.generate_key(bit_length=256)), OWNER)
    conversation = ingest.enable(sender, "direct", "Synthetic contact", knowledge=True)
    with psycopg.connect(url) as connection:
        connection.execute(CLEAR)
        connection.execute(
            "CREATE OR REPLACE VIEW core.compose_deployment AS "
            "SELECT value FROM core.settings WHERE key = 'compose_deployment'"
        )
        connection.execute(f"CREATE ROLE {ROLE} LOGIN PASSWORD '{password}'")
        for grant in GRANTS:
            if "relance_relay" in grant:
                connection.execute(grant.replace("relance_relay", ROLE))
    try:
        found = ingest.ingest(
            {
                "sourceUuid": sender,
                "sourceName": "Dana Example",
                "dataMessage": {"timestamp": 1, "message": BODY},
            }
        )
        with psycopg.connect(url) as connection:
            row = connection.execute(
                "UPDATE ingest.contacts SET display_name = 'Dana Example' WHERE id = ("
                "SELECT i.contact_id FROM ingest.messages m "
                "JOIN ingest.identities i ON i.id = m.author_identity_id WHERE m.id = %s) "
                "RETURNING id, (SELECT id FROM ingest.identities WHERE contact_id = contacts.id)",
                (found,),
            ).fetchone()
        assert row is not None
        relay = make_conninfo(url, user=ROLE, password=password)
        yield World(url, relay, conversation, row[1], row[0], ingest, sender)
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(CLEAR)
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (conversation,))
            connection.execute(f"DROP OWNED BY {ROLE}")
            connection.execute(f"DROP ROLE {ROLE}")


def at(hour: int, minute: int = 0, day: int = 0) -> datetime:
    return DAY + timedelta(days=day, hours=hour, minutes=minute)


def test_a_week_sends_every_kind_once_per_occurrence_and_nothing_in_quiet_hours(
    world: World,
) -> None:
    world.vip()
    world.item(at(-24), "Send the first example")
    world.later(at(23, day=1), "Asked at night")
    world.arrivals.append((at(10, day=1), lambda: world.candidate(at(10, day=1), "Prefers tea")))
    world.run(at(0, day=9), 30 * MINUTE)
    assert world.named("Digest:") == [at(7, 30, day) for day in range(9)]
    assert world.named("new ask") == [at(7), at(7, day=2)]
    assert world.named("to review:") == [at(17, day=1)]
    assert world.named("Weekly review:") == [at(7), at(18, day=4)]
    assert world.named("Quiet for") == [at(12, day=6)]  # Seven days, then noon.
    assert all(7 <= moment.hour < 21 for moment, _ in world.sent)
    for _, text in world.sent:
        assert "canary" not in text and len(text) <= MAX_MESSAGE
    # What was sent is remembered by number, so that a quote-reply can find it.
    assert world.execute("SELECT count(*), count(sent_ts_ms) FROM relay.outbound") == [
        (len(world.sent), len(world.sent))
    ]


def test_a_quote_reply_to_a_highlight_acts_on_what_it_showed(world: World) -> None:
    ref = world.item(at(-24))
    # A decision checks the review window against PostgreSQL's clock, not the simulated one.
    note = world.candidate(datetime.now(UTC), "Prefers tea")
    world.run(at(18))
    store = RelayStore(world.relay)
    runner = CommandRunner(world.relay, ORIGIN, clock=lambda: at(18))
    refs = {
        found: store.sent_refs(stamp)
        for (stamp,) in world.execute("SELECT sent_ts_ms FROM relay.outbound ORDER BY id")
        for found in store.sent_refs(stamp) or ()
    }
    quoted = Command(Verb.DONE, written=at(18), quoted=Quoted.RELAY)
    assert runner.run(quoted, refs[Ref("item", ref)] or ()).text.startswith(f"Done: {ref} ")
    reject = Command(Verb.REJECT, written=at(18), quoted=Quoted.RELAY)
    reply = runner.run(reject, refs[Ref("candidate", note)] or ())
    assert reply.text == f"Rejected candidate {note}."


def test_quiet_hours_hold_an_alert_to_the_minute(world: World) -> None:
    world.now = at(20, 50)
    world.later(at(20, 57), "Asked late", due_at=at(9, day=2))
    world.run(at(7, 3, day=1), MINUTE)
    assert world.named("new ask") == [at(7, day=1)]


def test_an_item_with_links_and_a_long_body_yields_only_names_and_a_clean_summary(
    world: World,
) -> None:
    ref = world.item(
        at(-1), "Read https://leak.test/token and leak.test/b", due_at=at(9), kind="ask"
    )
    note = world.candidate(at(-1), "See www.leak.test")
    world.run(at(18))
    everything = "\n".join(text for _, text in world.sent)
    assert f"{ref}. Dana Example: Read [link] and [link] (due today)" in everything
    assert f"\n{ORIGIN}/i/{ref}" in everything
    assert f"\n{note}. Dana Example: See [link]" in everything
    assert "leak" not in everything and "canary" not in everything


def test_alerts_within_the_window_share_one_message(world: World) -> None:
    world.now = at(10)
    for minute in (0, 2, 4, 6):
        world.later(at(10, minute), f"Asked at {minute}", due_at=at(9, day=3))
    world.run(at(10, 20), MINUTE)
    alerts = [(moment, text) for moment, text in world.sent if "new ask" in text]
    assert [moment for moment, _ in alerts] == [at(10, 5), at(10, 11)]
    for (_, text), minutes in zip(alerts, [(0, 2, 4), (6,)], strict=True):
        assert [n for n in (0, 2, 4, 6) if f"Asked at {n} " in text] == list(minutes)


def test_the_daily_cap_holds_and_the_rest_waits_for_the_next_day(world: World) -> None:
    world.now = at(8)
    for number in range(28):
        world.later(at(8, 10 * number), f"Ask {number}", due_at=at(9, day=3))
    world.run(at(7, 20, day=1))
    today = [text for moment, text in world.sent if moment < at(0, day=1)]
    assert len(today) == 12
    [(moment, text)] = world.sent[12:]
    assert moment == at(7, day=1)
    # Everything the cap held back is in one message, and nothing is announced twice.
    alerts = [text for text in [*today, text] if "new ask" in text]
    assert [sum(f"Ask {n} " in text for text in alerts) for n in range(28)] == [1] * 28


def test_unsent_highlights_are_retried_and_unconfirmed_ones_are_not(world: World) -> None:
    world.item(at(-24))
    world.execute("INSERT INTO relay.highlights VALUES ('weekly', '2026-03-01', NULL, %s)", at(0))

    def down(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("synthetic")

    world.respond = down
    for minute in range(30, 50):
        world.tick(at(7, minute))
    assert not world.sent
    world.respond = lambda _: httpx2.Response(503, headers={"relance-not-sent": "true"})
    world.tick(at(7, 50))
    world.respond = accept
    world.sent.clear()
    world.run(at(9))
    # Twenty-one failures cost nothing from the cap, and the digest arrives once.
    assert world.named("Digest:") == [at(7, 51)]
    # The next day the gateway answers without confirming: the message may have been sent.
    world.respond = lambda _: httpx2.Response(503)
    world.now = at(7, day=1)
    world.run(at(11, day=1))
    assert world.named("Digest:") == [at(7, 51), at(7, 30, day=1)]


@pytest.mark.parametrize("moment", ["before the claim", "while sending", "before confirming"])
def test_a_crash_never_repeats_a_digest(
    world: World, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    world.item(at(-24))
    target, error = {
        "before the claim": ("claim_highlight", psycopg.OperationalError),
        "while sending": ("", asyncio.CancelledError),
        "before confirming": ("confirm", asyncio.CancelledError),
    }[moment]

    def fail(*_: object, **__: object) -> Any:
        raise error

    with monkeypatch.context() as patch:
        if target:
            patch.setattr(RelayStore, target, fail)
        else:
            world.respond = fail
        with suppress(psycopg.OperationalError, asyncio.CancelledError):
            world.tick(at(7, 30))
    world.respond = accept
    before = len(world.named("Digest:"))
    world.now = at(7, 31)
    world.run(at(11))
    # A crash before the claim loses nothing. After it, the design prefers silence to a repeat.
    assert (before, len(world.named("Digest:"))) == {
        "before the claim": (0, 1),
        "while sending": (0, 0),
        "before confirming": (1, 1),
    }[moment]


def test_a_relay_that_was_down_at_the_time_sends_the_digest_late(world: World) -> None:
    world.item(at(-24))
    world.now = at(15)
    world.run(at(23))
    assert world.named("Digest:") == [at(15)]


def test_an_empty_digest_is_settled_and_does_not_fire_later_that_day(world: World) -> None:
    world.no_reply_needed()
    world.now = at(7)
    world.run(at(9))
    assert not world.sent and world.execute("SELECT count(*) FROM relay.outbound") == [(0,)]
    world.item(at(9))
    world.run(at(20))
    assert not world.sent


def test_two_relays_cannot_send_the_same_highlight_or_pass_the_cap(world: World) -> None:
    store = RelayStore(world.relay)

    def claim(slot: int, cap: int) -> object:
        return store.claim_highlight(
            "digest",
            str(slot),
            now=at(8),
            since=at(0),
            day_start=at(0),
            cap=cap,
            compose=lambda _: Draft("Example"),
        )

    with ThreadPoolExecutor(8) as pool:
        same = list(pool.map(lambda _: claim(1, 12), range(8)))
        many = list(pool.map(lambda slot: claim(slot, 4), range(2, 10)))
    assert sum(result is not None for result in same) == 1
    assert sum(result is not None for result in many) == 3


@pytest.mark.parametrize(
    "change,digest",
    [
        (date(2026, 3, 8), "07:30"),
        (date(2026, 11, 1), "07:30"),
        (date(2026, 3, 8), "02:30"),  # A time the change skips.
        (date(2026, 11, 1), "01:30"),  # A time the change repeats.
    ],
)
def test_clock_changes_neither_repeat_nor_skip_a_digest(
    world: World, change: date, digest: str
) -> None:
    hour, minute = map(int, digest.split(":"))
    clock = datetime.min.replace(hour=hour, minute=minute).time()
    quiet_end = clock.replace(minute=0) if hour < 7 else clock.replace(hour=7, minute=0)
    world.rules = Rules(NEW_YORK, digest=clock, quiet_end=quiet_end)
    start = datetime.combine(change, datetime.min.time(), NEW_YORK) - timedelta(days=1)
    end = datetime.combine(change, datetime.min.time(), NEW_YORK) + timedelta(days=2)
    world.now = start.astimezone(UTC)
    world.item(world.now - timedelta(days=1))
    world.run(end.astimezone(UTC), 30 * MINUTE)
    digests = [moment.astimezone(NEW_YORK) for moment in world.named("Digest:")]
    assert [moment.date() for moment in digests] == [
        change + timedelta(days=offset) for offset in (-1, 0, 1)
    ]
    skipped = digest == "02:30" and change.month == 3
    assert [f"{moment:%H:%M}" for moment in digests] == [
        digest,
        "03:30" if skipped else digest,
        digest,
    ]
    gaps = [b.astimezone(UTC) - a.astimezone(UTC) for a, b in pairwise(digests)]
    assert all(timedelta(hours=22) < gap < timedelta(hours=26) for gap in gaps)
    assert all(not world.rules.quiet(moment) for moment, _ in world.sent)


def test_a_snoozed_item_is_silent_until_its_wake_time_and_then_open_again(world: World) -> None:
    world.no_reply_needed()
    ref = world.item(at(-24, day=-9), "Snoozed example", due_at=at(18, day=1))
    world.execute(
        "UPDATE crm.items SET status = 'snoozed', snoozed_until = %s, updated_at = %s "
        "WHERE ref = %s",
        at(8, day=1),
        at(-1),
        ref,
    )
    world.run(at(8, day=1))  # Two digest times pass while it sleeps.
    assert world.sent == []
    world.run(at(0, day=10), 30 * MINUTE)
    # That day's digest was settled as empty before the wake time, so the next day's is first.
    assert world.named("Digest:") == [at(7, 30, day) for day in range(2, 10)]
    assert world.named("Weekly review:") == [at(18, day=4)]
    # Quiet time counts from the wake, not from the change before it.
    assert world.named("Quiet for") == [at(12, day=8)]
    assert all("Snoozed example" in text for _, text in world.sent)


def test_erased_disabled_ignored_and_closed_sources_are_left_out(world: World) -> None:
    source, stamp = world.message(at(-2))
    kept, erased, closed = (world.item(at(-1), name) for name in ("Kept", "Erased", "Closed"))
    world.item(at(-1), "Only for information", kind="fyi")
    note = world.candidate(at(-1), "Erased note")
    other = world.candidate(at(-1), "Kept note")
    # The erased message was only context for these, never their citation.
    world.execute(
        "INSERT INTO crm.item_dependencies SELECT id, %s FROM crm.items WHERE ref = %s",
        source,
        erased,
    )
    world.execute(
        "INSERT INTO knowledge.candidate_dependencies (candidate_id, message_id) "
        "SELECT id, %s FROM knowledge.candidates WHERE ref = %s",
        source,
        note,
    )
    world.execute(
        "UPDATE crm.items SET status = 'done', resolution = 'user' WHERE ref = %s", closed
    )

    def visible() -> tuple[list[int], list[int]]:
        with psycopg.connect(world.relay) as connection:
            items = connection.execute(
                "SELECT ref FROM relay.open_items('-infinity', %s)", (at(0),)
            ).fetchall()
        return [row[0] for row in items], world.notes(at(0))

    assert visible() == ([kept, erased], [note, other])
    delete = {"timestamp": stamp + 50, "targetTimestamp": stamp}
    world.ingest.ingest(
        {
            "sourceUuid": world.sender,
            "dataMessage": {"timestamp": stamp + 50, "remoteDelete": delete},
        }
    )
    assert visible() == ([kept], [other])
    world.execute(
        "UPDATE ingest.conversations SET knowledge_enabled = false WHERE id = %s",
        world.conversation,
    )
    assert visible() == ([kept], [])
    world.execute(
        "UPDATE ingest.conversations SET knowledge_enabled = true WHERE id = %s", world.conversation
    )
    world.execute(
        "INSERT INTO crm.contact_prefs (contact_id, ignored) VALUES (%s, true)", world.contact
    )
    assert visible() == ([], [])
    world.execute("DELETE FROM crm.contact_prefs WHERE contact_id = %s", world.contact)
    assert world.ingest.disable(world.conversation)
    assert visible() == ([], [])


@pytest.mark.parametrize("cited", [True, False], ids=["citation", "context"])
def test_a_candidate_whose_source_was_edited_is_not_shown(world: World, cited: bool) -> None:
    source, stamp = world.message(at(-2))
    edited = world.candidate(at(-1), "Edited away")
    kept = world.candidate(at(-1), "Prefers tea")
    # The proposal recorded the revision it read, for what it cites and for its context alike.
    for table in ("candidate_sources", "candidate_dependencies")[0 if cited else 1 :]:
        world.execute(
            f"INSERT INTO knowledge.{table} (candidate_id, message_id, source_version_set) "  # noqa: S608
            "SELECT id, %s, true FROM knowledge.candidates WHERE ref = %s",
            source,
            edited,
        )
    assert world.notes(at(0)) == [edited, kept]
    data = {"timestamp": stamp + 50, "message": "canary edited text"}
    edit = {"targetSentTimestamp": stamp, "dataMessage": data}
    assert world.ingest.ingest({"sourceUuid": world.sender, "editMessage": edit}) == source
    assert world.notes(at(0)) == [kept]
    world.run(at(18))
    [text] = world.batches()
    assert "1 note to review" in text and "Prefers tea" in text and "Edited away" not in text
    # A new extraction reads the edited message, and the candidate is announced the next day.
    for table in ("candidate_sources", "candidate_dependencies"):
        world.execute(
            f"UPDATE knowledge.{table} link SET source_edited_at = message.edited_at "  # noqa: S608
            "FROM ingest.messages message WHERE message.id = link.message_id"
        )
    world.run(at(18, day=1))
    assert ["Edited away" in text for text in world.batches()] == [False, True]


def test_a_candidate_without_a_recorded_source_version_is_not_shown(world: World) -> None:
    ref = world.candidate(at(-1), "From an early version")
    assert world.notes(at(0)) == [ref]
    world.execute("UPDATE knowledge.candidate_dependencies SET source_version_set = false")
    assert world.notes(at(0)) == []


@pytest.mark.parametrize("status", ["approved", "rejected", "expired", "retracted"])
def test_a_decided_candidate_is_not_shown(world: World, status: str) -> None:
    decided, kept = (world.candidate(at(-1), name) for name in ("Decided", "Prefers tea"))
    world.execute("UPDATE knowledge.candidates SET status = %s WHERE ref = %s", status, decided)
    assert world.notes(at(0)) == [kept]
    world.run(at(18))
    [text] = world.batches()
    assert "1 note to review" in text and "Decided" not in text


def test_a_candidate_untouched_for_30_days_is_not_shown(world: World) -> None:
    changed = at(17) - timedelta(days=30)  # Exactly 30 days before the batch goes out.
    world.candidate(changed, "Too old to approve")
    world.candidate(changed + MINUTE, "Prefers tea")
    world.run(at(18))
    [text] = world.batches()
    assert "1 note to review" in text and "Too old to approve" not in text


def test_an_alert_leaves_out_an_ask_older_than_48_hours(world: World) -> None:
    due = at(9, day=5)
    world.item(at(10) - timedelta(hours=48, minutes=1), "Old news", due_at=due)
    world.now = at(10)
    world.run(at(10, 30))
    assert world.named("new ask") == []
    world.item(at(10, 30) - timedelta(hours=48), "Barely new", due_at=due)
    world.run(at(10, 40))
    [text] = [text for _, text in world.sent if "new ask" in text]
    assert "1 new ask" in text and "Barely new" in text and "Old news" not in text
