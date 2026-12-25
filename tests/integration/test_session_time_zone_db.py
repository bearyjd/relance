"""The session's time zone must not move a cutoff that decides expiry or what a page shows."""

import os
import re
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

import relance
from relance.crm.items import Action as ItemAction
from relance.crm.items import ItemStore
from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.ingest.store import IngestStore
from relance.knowledge import proposals
from relance.knowledge.candidates import Action, CandidateStore, InvalidDecision
from relance.web.item_views import ItemViews
from relance.web.knowledge_views import KnowledgeViews
from relance.web.search import SearchStore

OWNER = UUID("00000000-0000-4000-8000-000000000001")
WINDOW, WEEK = timedelta(hours=720), timedelta(hours=168)
HOUR = timedelta(hours=1)


def made_up_zone(before: str, after: str) -> str:
    """A zone that any caller may set. Its clock changed three days ago."""
    change, back = (
        (datetime.now(UTC) + timedelta(days=days)).timetuple().tm_yday for days in (-3, 100)
    )
    # A year without 29 February has 365 numbered days.
    return f"AAA{before}BBB{after},J{min(change, 365)}/0,J{min(back, 365)}/0"


# POSIX counts west as positive, so the first clock went forward and the second went back.
ZONES = {"utc": ("0", "0"), "forward": ("0", "-10"), "back": ("-10", "0")}


class World:
    def __init__(self, url: str) -> None:
        self.url = url
        self.protector = FieldProtector(secrets.token_bytes(32))
        self.ingest = IngestStore(url, self.protector, OWNER)
        self.sender = str(uuid4())
        self.scope = self.ingest.enable(self.sender, "direct", "Synthetic zone", knowledge=True)
        self.sent = int(datetime.now(UTC).timestamp() * 1000) - 60_000

    def execute(self, statement: str, *values: object) -> list[tuple[object, ...]]:
        with psycopg.connect(self.url) as connection:
            cursor = connection.execute(statement.encode(), values)
            return cursor.fetchall() if cursor.description else []

    def candidate(self, subject: str, age: timedelta, status: str = "pending") -> tuple[int, UUID]:
        """A candidate last changed or decided this long ago, with a source of its own."""
        self.sent += 1
        source = self.ingest.ingest(
            {
                "sourceUuid": self.sender,
                "dataMessage": {"timestamp": self.sent, "message": "Fixture"},
            }
        )
        assert source is not None
        at = datetime.now(UTC) - age
        with psycopg.connect(self.url) as connection:
            row = connection.execute(
                "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, "
                "original_subject, original_body, confidence, status, created_at, updated_at, "
                "decided_at) VALUES ('decision', %s, %s, 'pelican', %s, 'pelican', 0.9, %s, %s, "
                "%s, %s) RETURNING id, ref",
                (self.scope, subject, subject, status, at, at)
                + (at if status == "rejected" else None,),
            ).fetchone()
            assert row is not None
            for table in ("candidate_sources", "candidate_dependencies"):
                connection.execute(
                    f"INSERT INTO knowledge.{table} "  # noqa: S608
                    "(candidate_id, message_id, source_version_set) VALUES (%s, %s, true)",
                    (row[0], source),
                )
        return int(row[1]), source

    def pair(self, status: str = "pending") -> None:
        """One candidate an hour inside the review window and one an hour past it."""
        self.candidate("live", WINDOW - HOUR, status)
        self.candidate("over", WINDOW + HOUR, status)


@pytest.fixture(params=list(ZONES))
def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    zone = made_up_zone(*ZONES[request.param])
    monkeypatch.setenv("PGTZ", zone)  # libpq sets it for every connection the stores open.
    made = World(url)
    try:
        shift = {"utc": timedelta(), "forward": 10 * HOUR, "back": -10 * HOUR}[request.param]
        for days in (7, 30):
            # The zone is hostile: calendar days would move both cutoffs.
            assert made.execute(
                "SELECT current_setting('TimeZone'), (now() - %s * interval '1 day') "
                "- (now() - %s * interval '24 hours')",
                days,
                days,
            ) == [(zone, shift)]
        yield made
    finally:
        for table in ("knowledge.notes", "knowledge.candidates", "crm.items", "ingest.events"):
            if table == "knowledge.candidates":
                made.execute(
                    "DELETE FROM knowledge.sink_deliveries entry WHERE NOT EXISTS "
                    "(SELECT 1 FROM knowledge.notes note WHERE note.id = entry.note_id)"
                )
            made.execute(f"DELETE FROM {table} WHERE conversation_id = %s", made.scope)  # noqa: S608
        made.execute("DELETE FROM ingest.conversations WHERE id = %s", made.scope)


def test_a_decision_uses_the_same_window(world: World) -> None:
    store = CandidateStore(world.url)

    def outcome(ref: int, action: Action) -> str | None:
        try:
            return store.decide(world.scope, ref, action, expected_revision=1).status
        except InvalidDecision as refused:
            return refused.code

    for age, approved, undone in (
        (WINDOW - HOUR, "approved", "pending"),
        (WINDOW + HOUR, "expired", "expired"),
    ):
        ref, _ = world.candidate(f"pending {age}", age)
        assert outcome(ref, Action.APPROVE) == approved
        ref, _ = world.candidate(f"rejected {age}", age, "rejected")
        assert outcome(ref, Action.UNDO) == undone
    # Only a rejection inside the window blocks the same text.
    for age, expected in ((WINDOW - HOUR, "rejected_match"), (WINDOW + HOUR, "approved")):
        world.candidate(f"same {age}", age, "rejected")
        ref, _ = world.candidate(f"same {age}", HOUR)
        assert outcome(ref, Action.APPROVE) == expected


@pytest.mark.parametrize("given", [True, False])
def test_the_expiry_job_uses_the_same_window(world: World, given: bool) -> None:
    world.pair()
    world.pair("rejected")
    CandidateStore(world.url).expire(limit=500, now=datetime.now(UTC) if given else None)
    assert set(
        world.execute(
            "SELECT status, subject FROM knowledge.candidates WHERE conversation_id = %s",
            world.scope,
        )
    ) == {("pending", "live"), ("expired", ""), ("rejected", "live"), ("rejected", "")}


def test_matching_a_proposal_uses_the_same_window(world: World) -> None:
    for status in ("pending", "rejected"):
        for age, matched in ((WINDOW - HOUR, True), (WINDOW + HOUR, False)):
            subject = f"{status} {age}"
            _, source = world.candidate(subject, age, status)
            with psycopg.connect(world.url, row_factory=dict_row) as connection:
                found, _ = proposals._match(
                    connection, world.scope, "decision", subject, "pelican", [source]
                )
            assert (found is not None) is matched, subject


def test_every_view_of_candidates_uses_the_same_window(world: World) -> None:
    world.pair()
    world.pair("rejected")
    search = SearchStore(world.url, world.protector)
    with psycopg.connect(world.url, row_factory=dict_row) as connection:
        for status in ("pending", "rejected"):
            rows = KnowledgeViews().render_review(connection, lambda rows, _: rows, status=status)
            shown = [row["subject"] for row in rows if row["conversation_id"] == world.scope]
            assert shown == ["live"], status
        matches, _ = search._find(connection, "pelican", world.scope, monotonic() + 4)
        assert [row["subject"] for row in matches.candidates] == ["live"]
        highlights = connection.execute(
            "SELECT subject FROM relay.pending_candidates(clock_timestamp()) "
            "WHERE name = 'Synthetic zone' ORDER BY subject"
        ).fetchall()
        assert [row["subject"] for row in highlights] == ["live"]


def test_items_age_out_and_leave_recently_closed_after_the_same_week(world: World) -> None:
    now = datetime.now(UTC)
    for summary, age in (("live", WEEK - HOUR), ("over", WEEK + HOUR)):
        world.execute(
            "INSERT INTO crm.items (kind, channel, conversation_id, summary, confidence, status, "
            "resolution, closed_at) VALUES ('ask', 'signal', %s, %s, 0.9, 'done', 'user', %s)",
            world.scope,
            summary,
            now - age,
        )
    rows = ItemViews(world.url, clock=lambda: now).list_rows("recently-closed")
    shown = [row["summary"] for row in rows if row["conversation_id"] == world.scope]
    assert shown == ["live"]
    world.execute("DELETE FROM crm.items WHERE conversation_id = %s", world.scope)

    for summary, age in (("live", WEEK - HOUR), ("over", WEEK + HOUR)):
        world.execute(
            "INSERT INTO crm.items (kind, channel, conversation_id, summary, confidence, "
            "created_at, updated_at) VALUES ('fyi', 'signal', %s, %s, 0.9, %s, %s)",
            world.scope,
            summary,
            now - age,
            now - age,
        )
    ItemStore(world.url).apply_due(ItemAction.AGED_OUT, now=now, limit=500)
    assert set(
        world.execute(
            "SELECT summary, status FROM crm.items WHERE conversation_id = %s", world.scope
        )
    ) == {("live", "open"), ("over", "done")}


def test_ageing_out_survives_a_clock_change_in_a_real_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    monkeypatch.setenv("PGTZ", "America/New_York")
    world = World(url)
    now = datetime(2025, 11, 5, tzinfo=UTC)  # The clocks went back on 2 November.
    try:
        world.execute(
            "INSERT INTO crm.items (kind, channel, conversation_id, summary, confidence, "
            "created_at, updated_at) VALUES ('fyi', 'signal', %s, 'over', 0.9, %s, %s)",
            world.scope,
            now - WEEK,
            now - WEEK,
        )
        ItemStore(url).apply_due(ItemAction.AGED_OUT, now=now, limit=500)
        assert world.execute(
            "SELECT status FROM crm.items WHERE conversation_id = %s", world.scope
        ) == [("done",)]
    finally:
        world.execute("DELETE FROM crm.items WHERE conversation_id = %s", world.scope)
        world.execute("DELETE FROM ingest.conversations WHERE id = %s", world.scope)


# An interval with days or months, in any form PostgreSQL accepts for a constant one.
LITERAL = re.compile(
    r"\binterval\s*(?:\(\d\)\s*)?'(?P<typed>[^']*)'(?P<field>\s*(?:year|month|day)\b)?"
    r"|'(?P<cast>[^']*)'\s*\)*\s*::\s*(?:pg_catalog\.)?\"?interval\b"
    r"|\bcast\s*\(\s*'(?P<call>[^']*)'\s+as\s+interval\b"
    r"|(?P<unit>'\s*(?:day|week|mon|month|year)s?\s*')"
    r"|\bmake_interval\s*\((?P<made>[^)]*)",
    re.IGNORECASE,
)


def calendar_intervals(connection: psycopg.Connection, source: str) -> list[str]:
    """Find intervals whose length depends on the session's time zone."""
    found = []
    for match in LITERAL.finditer(source):
        text = next((match[name] for name in ("typed", "cast", "call") if match[name]), None)
        if match["made"] is not None:
            wrong = re.match(r"\s*(hours|mins|secs)\s*(=>|:=)", match["made"]) is None or bool(
                re.search(r"\b(years|months|weeks|days)\s*(=>|:=)", match["made"])
            )
        elif match["unit"] or match["field"] or text is None:
            wrong = True
        else:
            try:
                with connection.transaction():
                    row = connection.execute(
                        "SELECT extract(day FROM span) <> 0 OR extract(month FROM span) <> 0 "
                        "OR extract(year FROM span) <> 0 FROM CAST(%s AS interval) AS span",
                        (text,),
                    ).fetchone()
                wrong = row is None or row[0] is not False
            except psycopg.errors.DataError:
                wrong = True  # Built from parts, so it cannot be checked.
        if wrong:
            found.append(match[0])
    return found


CATALOGUE = """
    SELECT entry.oid::regprocedure::text, pg_get_functiondef(entry.oid)
      FROM pg_proc entry WHERE entry.prokind IN ('f', 'p') AND entry.pronamespace = ANY(%(ours)s)
    UNION ALL SELECT entry.oid::regclass::text, pg_get_viewdef(entry.oid)
      FROM pg_class entry WHERE entry.relkind IN ('v', 'm') AND entry.relnamespace = ANY(%(ours)s)
    UNION ALL SELECT entry.oid::regclass::text, pg_get_indexdef(entry.oid)
      FROM pg_class entry WHERE entry.relkind = 'i' AND entry.relnamespace = ANY(%(ours)s)
    UNION ALL SELECT entry.conname, pg_get_constraintdef(entry.oid)
      FROM pg_constraint entry WHERE entry.connamespace = ANY(%(ours)s)
    UNION ALL SELECT entry.adrelid::regclass::text, pg_get_expr(entry.adbin, entry.adrelid)
      FROM pg_attrdef entry JOIN pg_class owner ON owner.oid = entry.adrelid
     WHERE owner.relnamespace = ANY(%(ours)s)
    UNION ALL SELECT entry.tgname, pg_get_triggerdef(entry.oid)
      FROM pg_trigger entry JOIN pg_class owner ON owner.oid = entry.tgrelid
     WHERE owner.relnamespace = ANY(%(ours)s)
"""


def test_no_function_view_or_query_counts_in_calendar_days() -> None:
    """Hours have one length. Days and months depend on a time zone the caller sets."""
    url = os.environ["DATABASE_URL"]
    migrate(url)
    with psycopg.connect(url) as connection:

        def stored() -> dict[str, list[str]]:
            ours = connection.execute(
                "SELECT array_agg(oid) FROM pg_namespace "
                "WHERE nspname IN ('core', 'ingest', 'crm', 'knowledge', 'relay')"
            ).fetchone()
            assert ours is not None and len(ours[0]) == 5
            rows = connection.execute(CATALOGUE, {"ours": ours[0]}).fetchall()
            assert len(rows) > 100
            return {
                name: hits for name, text in rows if (hits := calendar_intervals(connection, text))
            }

        assert stored() == {}
        # The check sees a new occurrence in each kind of object.
        connection.execute(
            "CREATE FUNCTION knowledge.zone_fixture() RETURNS timestamptz LANGUAGE sql "
            "AS $$ SELECT now() - interval '30 days' $$"
        )
        connection.execute(
            "CREATE VIEW knowledge.zone_view AS SELECT now() - interval '1 month' AS start"
        )
        connection.execute(
            "CREATE TABLE knowledge.zone_table "
            "(until timestamptz DEFAULT now() + interval '1 week')"
        )
        assert set(stored()) == {
            "knowledge.zone_fixture()",
            "knowledge.zone_view",
            "knowledge.zone_table",
        }
        connection.rollback()

        for text in (
            "interval '30 days'",
            "INTERVAL '1 month'",
            "interval '1 day 2 hours'",
            "interval 'P1D'",
            "interval '1' day",
            "'30 days'::interval",
            "('30 days')::interval",
            "CAST('1 week' AS interval)",
            "(keep || ' days')::interval",
            "make_interval(days => keep)",
            "make_interval(hours => 1, days => 2)",
            "make_interval(0, 0, 0, 30)",
            "interval '%s hours'",
            "date_trunc('day', now())",
        ):
            assert calendar_intervals(connection, text), text
        for text in ("interval '720 hours'", "make_interval(hours => 24)", "'day off'"):
            assert calendar_intervals(connection, text) == [], text

        # Merged migrations cannot change. What they left in the database is checked above.
        root = Path(relance.__file__).parent
        sources = [path for path in root.rglob("*.py") if "migrations" not in path.parts]
        assert len(sources) > 50
        assert {
            str(path.relative_to(root)): hits
            for path in sources
            if (hits := calendar_intervals(connection, path.read_text()))
        } == {}
