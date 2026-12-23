"""When a highlight is due and what it says, without a database."""

import asyncio
import logging
from dataclasses import fields
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx2
import psycopg
import pytest

from relance.relay import scheduler as scheduling
from relance.relay import service
from relance.relay.highlights import Composer, Rules, plain, web_origin
from relance.relay.scheduler import Scheduler
from relance.relay.service import MAX_MESSAGE, TAG, NotSent, Relay
from relance.relay.store import Candidate, Draft, Highlight, Item, Ref, RelayStore, Snapshot

ORIGIN = "https://relance.example"
NEW_YORK = ZoneInfo("America/New_York")
NOW = datetime(2026, 3, 4, 7, 30, tzinfo=UTC)  # A Wednesday.
RULES = Rules(ZoneInfo("UTC"))


def item(ref: int, **changes: Any) -> Item:
    values: dict[str, Any] = {
        "ref": ref,
        "kind": "ask",
        "channel": "signal",
        "name": "Dana Example",
        "summary": f"Send example {ref}",
        "due_at": None,
        "vip": False,
        "created_at": NOW - timedelta(days=1),
        "updated_at": NOW - timedelta(days=1),
    }
    return Item(**{**values, **changes})


def compose(kind: Highlight, *items: Item, now: datetime = NOW, **seen: Any) -> Draft | None:
    composer = Composer(RULES, ORIGIN, MAX_MESSAGE - len(TAG))
    return composer.compose(kind, now, Snapshot(items, **seen))


def test_defaults_are_the_recorded_decisions() -> None:
    assert (RULES.digest, RULES.quiet_start, RULES.quiet_end) == (time(7, 30), time(21), time(7))
    assert (RULES.daily_cap, RULES.batch, MAX_MESSAGE) == (12, timedelta(minutes=5), 1800)


@pytest.mark.parametrize(
    "clock,quiet",
    [("20:59:59", False), ("21:00:00", True), ("00:00:00", True), ("06:59:59", True)]
    + [("07:00:00", False), ("12:00:00", False)],
)
def test_quiet_hours_include_their_start_and_exclude_their_end(clock: str, quiet: bool) -> None:
    now = datetime.fromisoformat(f"2026-03-04T{clock}+00:00")
    assert RULES.quiet(now) is quiet
    daytime = Rules(RULES.zone, quiet_start=time(1), quiet_end=time(5))
    assert not daytime.quiet(now)
    assert daytime.quiet(now.replace(hour=1))


def test_a_schedule_inside_quiet_hours_is_refused() -> None:
    with pytest.raises(ValueError, match="quiet hours"):
        Rules(RULES.zone, digest=time(6, 59))


def test_a_daily_slot_opens_on_time_and_belongs_to_its_day() -> None:
    assert RULES.slot("digest", NOW - timedelta(microseconds=1)) is None
    assert RULES.slot("digest", NOW) == "2026-03-04"
    assert RULES.slot("digest", NOW + timedelta(hours=13)) == "2026-03-04"
    assert RULES.slot("stale", NOW) is RULES.slot("candidates", NOW) is None


def test_a_missed_weekly_review_stays_due_until_the_next_one() -> None:
    sunday = datetime(2026, 3, 8, 18, 0, tzinfo=UTC)
    assert RULES.slot("weekly", sunday) == "2026-03-08"
    assert RULES.slot("weekly", sunday - timedelta(microseconds=1)) == "2026-03-01"
    assert RULES.slot("weekly", sunday + timedelta(days=6)) == "2026-03-08"


@pytest.mark.parametrize(
    "day,at,expected",
    [
        (date(2026, 3, 7), time(7, 30), "2026-03-07T12:30+00:00"),
        (date(2026, 3, 8), time(7, 30), "2026-03-08T11:30+00:00"),  # Clocks went forward.
        (date(2026, 11, 1), time(7, 30), "2026-11-01T12:30+00:00"),  # And back.
        (date(2026, 3, 8), time(2, 30), "2026-03-08T07:30+00:00"),  # This time does not exist.
        (date(2026, 11, 1), time(1, 30), "2026-11-01T05:30+00:00"),  # The first of two.
    ],
)
def test_a_slot_opens_once_per_local_day_across_dst(day: date, at: time, expected: str) -> None:
    rules = Rules(NEW_YORK, digest=at, quiet_start=time(21), quiet_end=time(0, 30))
    start = datetime.combine(day, time(), NEW_YORK).astimezone(UTC)
    minutes = [start + timedelta(minutes=n) for n in range(25 * 60)]
    local = [m for m in minutes if m.astimezone(NEW_YORK).date() == day]
    due = [m for m in local if rules.slot("digest", m) == day.isoformat()]
    assert due[0] == datetime.fromisoformat(expected)
    assert due == local[local.index(due[0]) :]  # Never closes and reopens.


def test_the_cap_counts_a_local_day_of_the_right_length() -> None:
    rules = Rules(NEW_YORK)
    noon = datetime(2026, 3, 8, 16, 0, tzinfo=UTC)
    assert rules.day_start(noon) == datetime(2026, 3, 8, 5, 0, tzinfo=UTC)
    assert rules.day_start(noon + timedelta(days=1)) == datetime(2026, 3, 9, 4, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "text",
    [
        "https://evil.example/a?b=c",
        "HTTPS://EVIL.EXAMPLE",
        "(https://evil.example)",
        "www.evil.example",
        "evil.com",
        "evil.example/report.pdf",
        "me@evil.com",
        "mailto:me",
        "sgnl://evil",
        "192.0.2.1:8000/x",
        "ev\u200bil.c\u200bom",
        "https:\u200b//evil.example",
        "\uff48\uff54\uff54\uff50\uff53\uff1a\uff0f\uff0fevil",
        "evil\u3002com",
        "\U0001f600.com",
        "evil.xn--p1ai",
        # Top-level domains written with combining marks.
        "evil.\u092d\u093e\u0930\u0924",
        "evil.\u0915\u0949\u092e",
        "evil.\u09ad\u09be\u09b0\u09a4",
        "evil.\u0b87\u0ba8\u0bcd\u0ba4\u0bbf\u0baf\u0bbe",
        "evil.\u0c2d\u0c3e\u0c30\u0c24\u0c4d",
        "evil.\u0dbd\u0d82\u0d9a\u0dcf",
        "\u0909\u0926\u093e\u0939\u0930\u0923.\u092d\u093e\u0930\u0924/a",
        "evil.txt\u093ecom",
        # Characters that are drawn as nothing but are not format characters.
        "evil.c\u034fom",
        "evil.c\ufe0fom",
        "evil.\ufe0fcom",
        "evil.c\u180bom",
        "evil.c\u2065om",
        "evil.c\U000e0100om",
        "https:\ufe0f//evil",
        "ww\u3164w.evil",
        "192.0.\u034f2.1",
    ],
)
def test_links_from_messages_are_removed(text: str) -> None:
    assert plain(f"See {text} now", 160) == "See [link] now"


def test_ordinary_text_survives_on_one_line() -> None:
    assert plain("Send report.pdf at 5.30, e.g. today...", 160) == (
        "Send report.pdf at 5.30, e.g. today..."
    )
    assert plain(" one\r\n2. two\u2028\u202ethree\x00four ", 160) == "one 2. two three four"
    assert plain("a" * 20, 10) == "a" * 9 + "…"
    assert (
        plain("\u0915\u0940 5.30 \u092c\u091c\u0947", 160) == "\u0915\u0940 5.30 \u092c\u091c\u0947"
    )
    assert plain("a\u034fb\u3164c\ufe0fd\U000e0100e", 160) == "abcde"


@pytest.mark.parametrize(
    "text,shown",
    [
        # Two sentences with no space between them are not a domain.
        ("了解しました。明日送ります。", "了解しました。 明日送ります。"),
        ("好的。我明天发给你。", "好的。 我明天发给你。"),
        ("資料はPDF。よろしく", "資料はPDF。 よろしく"),
        ("了解。OKです", "了解。 OKです"),
        ("「はい。」と言った。", "「はい。」と言った。"),
        # Where the stop could still join a domain, the space keeps a phone from linking it.
        ("evil。中国", "evil。 中国"),
        ("例子。com", "例子。 com"),
        ("例子｡中国", "例子。 中国"),
        ("evil。\u092d\u093e\u0930\u0924", "evil。 \u092d\u093e\u0930\u0924"),
        # A link costs only the sentence that holds it.
        ("了解。evil.comを見て。明日。", "了解。 [link] 明日。"),
        ("詳細はexample。comです。", "[link]"),
    ],
)
def test_an_ideographic_full_stop_ends_a_sentence(text: str, shown: str) -> None:
    assert plain(text, 160) == shown


def test_the_digest_lists_what_is_due_today_then_the_oldest() -> None:
    rows = [item(n) for n in range(1, 8)]
    rows.append(item(12, due_at=NOW + timedelta(hours=3), channel="whatsapp", name="Sam"))
    draft = compose("digest", *rows)
    assert draft is not None
    assert draft.text.splitlines() == [
        "Digest: 8 open, 1 due today",
        "12. [WA] Sam: Send example 12 (due today)",
        f"{ORIGIN}/i/12",
        *(
            line
            for n in range(1, 6)
            for line in (f"{n}. Dana Example: Send example {n}", f"{ORIGIN}/i/{n}")
        ),
        f"+2 more: {ORIGIN}/items",
    ]
    assert draft.refs == tuple(Ref("item", n) for n in (12, 1, 2, 3, 4, 5))
    assert compose("digest") is None


def test_an_alert_needs_a_recent_enough_ask_that_matters_and_waits_for_its_batch() -> None:
    due = NOW + timedelta(days=1)
    opened = NOW - RULES.batch
    late = {"created_at": NOW}
    assert compose("alert", item(1, vip=True, **late), item(2, due_at=due, **late)) is None
    draft = compose(
        "alert",
        item(1, vip=True, created_at=opened),
        item(2, due_at=due, **late),
        item(3),
        item(4, vip=True, kind="question"),
        item(5, vip=True, created_at=opened),
        told=frozenset({"5"}),
    )
    assert draft is not None and draft.keys == ("1", "2")
    assert draft.text.startswith("2 new asks\n1. ") and "(due 5 Mar)" in draft.text
    single = compose("alert", item(1, vip=True))
    assert single is not None and single.text.startswith("1 new ask\n")


def test_a_stale_nudge_is_repeated_only_after_a_change() -> None:
    old = NOW - RULES.stale_after
    first = compose(
        "stale", item(1, updated_at=old), item(2, updated_at=old + timedelta(seconds=1))
    )
    assert first is not None and first.refs == (Ref("item", 1),)
    assert first.text.startswith("Quiet for 7 days: 1 item\n1. ")
    told = frozenset(first.keys)
    assert compose("stale", item(1, updated_at=old), told=told) is None
    changed = item(1, updated_at=old + timedelta(days=1))
    assert compose("stale", changed, told=told, now=NOW + timedelta(days=1)) is not None


def test_candidates_are_batched_by_subject_with_their_own_numbers() -> None:
    rows = (Candidate(4, "Dana", "Old"), Candidate(5, "Dana", "Prefers evil.com"))
    draft = compose("candidates", candidates=rows, told=frozenset({"4"}))
    assert draft == Draft(
        f"1 note to review: {ORIGIN}/knowledge\n5. Dana: Prefers [link]",
        (Ref("candidate", 5),),
        ("5",),
    )
    assert compose("candidates", candidates=rows, told=frozenset({"4", "5"})) is None


def test_the_weekly_review_counts_everything() -> None:
    rows = [item(1), item(2, kind="waiting_on_them")]
    draft = compose("weekly", *rows, candidates=(Candidate(5, "Dana", "Example"),))
    assert draft is not None and len(draft.refs) == 2
    assert draft.text.startswith("Weekly review: 2 open, 1 waiting on them, 1 note to review\n1. ")
    notes = compose("weekly", candidates=(Candidate(5, "Dana", "Example"),))
    assert notes is not None and notes.text.endswith(f"\n{ORIGIN}/knowledge") and not notes.refs
    assert compose("weekly") is None


@pytest.mark.parametrize("kind", ["digest", "alert", "stale", "weekly", "candidates"])
def test_no_highlight_passes_the_length_limit_or_drops_rows_silently(kind: Highlight) -> None:
    wide = {"name": "n" * 500, "summary": "s" * 5000}
    old = NOW - timedelta(days=30)
    rows = [
        item(10**17 + n, vip=True, due_at=NOW, created_at=old, updated_at=old, **wide)
        for n in range(200)
    ]
    candidates = tuple(Candidate(10**17 + n, "n" * 500, "s" * 5000) for n in range(200))
    composer = Composer(RULES, "https://" + "o" * 112, MAX_MESSAGE - len(TAG))
    draft = composer.compose(kind, NOW, Snapshot(tuple(rows), candidates))
    assert draft is not None and len(TAG + draft.text) <= MAX_MESSAGE
    assert 1 < len(draft.refs) < 200
    assert f"\n+{200 - len(draft.refs)} more: " in draft.text
    if draft.keys:
        assert len(draft.keys) == 200


def test_the_web_origin_is_checked() -> None:
    for good in (ORIGIN, "http://localhost:8000"):
        assert web_origin(good) == good
    for bad in (
        "",
        "relance.example",
        "ftp://relance.example",
        f"{ORIGIN}/",
        f"{ORIGIN}/path",
        f"{ORIGIN}?q",
        "https://user@relance.example",
        "https://",
        "https://relance.example\n",
        "https://" + "a" * 120,
    ):
        with pytest.raises(ValueError):
            web_origin(bad)


class Bench:
    """A scheduler whose store and gateway are controlled by the test."""

    def __init__(self, *failures: Exception | None) -> None:
        self.store = MagicMock(spec=RelayStore)
        self.relay = MagicMock(spec=Relay)
        self.relay.transmit.side_effect = list(failures) if failures else None
        self.now = datetime(2026, 3, 8, 18, 0, tzinfo=UTC)  # Every kind is due.
        self.store.claim_highlight.side_effect = lambda kind, slot, **_: (7, Draft(f"{kind} text"))
        self.scheduler = Scheduler(self.relay, self.store, RULES, ORIGIN, clock=lambda: self.now)

    def texts(self) -> list[str]:
        return [call.args[1].split()[0] for call in self.relay.transmit.call_args_list]


def test_a_tick_sends_each_due_kind_in_priority_order() -> None:
    bench = Bench()
    asyncio.run(bench.scheduler.tick())
    assert bench.texts() == ["digest", "alert", "weekly", "stale", "candidates"]
    alert = bench.store.claim_highlight.call_args_list[1]
    assert alert.args == ("alert", None)
    assert alert.kwargs["since"] == bench.now - RULES.alert_within
    bench.store.release_highlight.assert_not_called()


def test_quiet_hours_that_begin_during_a_tick_stop_it() -> None:
    bench = Bench()
    bench.now = datetime(2026, 3, 8, 20, 59, 59, tzinfo=UTC)

    async def slow(*_: object) -> None:
        bench.now += timedelta(seconds=1)

    bench.relay.transmit.side_effect = slow
    asyncio.run(bench.scheduler.tick())
    assert bench.texts() == ["digest"]


def test_only_a_highlight_that_never_left_is_released(caplog: pytest.LogCaptureFixture) -> None:
    unsent = Bench(NotSent("synthetic"))
    asyncio.run(unsent.scheduler.tick())
    unsent.store.release_highlight.assert_called_once_with(7)
    assert unsent.texts() == ["digest"]
    unknown = Bench(httpx2.ReadTimeout("synthetic"), psycopg.OperationalError(), None, None, None)
    asyncio.run(unknown.scheduler.tick())
    unknown.store.release_highlight.assert_not_called()
    assert len(unknown.texts()) == 5
    assert len(caplog.records) == 3 and "text" not in caplog.text


def test_one_ping_follows_the_highlights_of_a_tick() -> None:
    bench, order = Bench(), []
    bench.relay.transmit.side_effect = lambda *_: order.append("highlight")
    bench.relay.ping.side_effect = lambda: order.append("ping")
    asyncio.run(bench.scheduler.tick())
    assert order == ["highlight"] * 5 + ["ping"]


@pytest.mark.parametrize(
    "failures",
    [
        (NotSent("synthetic"),),
        (httpx2.ReadTimeout("synthetic"),) * 5,
    ],
)
def test_no_ping_without_a_confirmed_highlight(failures: tuple[Exception, ...]) -> None:
    bench = Bench(*failures)
    asyncio.run(bench.scheduler.tick())
    bench.relay.ping.assert_not_called()


def test_a_confirmed_highlight_is_pinged_even_if_the_tick_then_fails() -> None:
    unsent = Bench(None, NotSent("synthetic"))
    asyncio.run(unsent.scheduler.tick())
    unsent.relay.ping.assert_awaited_once()
    broken = Bench()
    broken.store.claim_highlight.side_effect = [(7, Draft("Example")), psycopg.OperationalError()]
    with pytest.raises(psycopg.OperationalError):
        asyncio.run(broken.scheduler.tick())
    broken.relay.ping.assert_awaited_once()


def test_no_ping_when_there_is_nothing_to_say_or_in_quiet_hours() -> None:
    silent = Bench()
    silent.store.claim_highlight.side_effect = lambda *_, **__: None
    asyncio.run(silent.scheduler.tick())
    silent.relay.ping.assert_not_called()
    late = Bench()
    late.now = datetime(2026, 3, 8, 20, 59, 59, tzinfo=UTC)

    async def slow(*_: object) -> None:
        late.now += timedelta(seconds=1)

    late.relay.transmit.side_effect = slow
    asyncio.run(late.scheduler.tick())
    assert late.texts() == ["digest"]
    late.relay.ping.assert_not_called()


def test_no_ping_once_the_relay_is_stopping() -> None:
    bench, started = Bench(), asyncio.Event()

    async def slow(*_: object) -> None:
        started.set()
        await asyncio.sleep(0.05)

    bench.relay.transmit.side_effect = slow

    async def run() -> None:
        task = asyncio.create_task(bench.scheduler.run())
        await started.wait()
        await bench.scheduler.stop(task)

    asyncio.run(run())
    bench.relay.ping.assert_not_called()


@pytest.mark.parametrize("answer", ["ok", "error", "unreachable", "stall"])
def test_a_ping_request_is_empty_bounded_and_never_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, answer: str
) -> None:
    monkeypatch.setattr(service, "PING_WITHIN", 0.05)
    requests: list[tuple[str, bytes, str]] = []

    async def gateway(request: httpx2.Request) -> httpx2.Response:
        requests.append((request.url.path, request.content, request.headers["authorization"]))
        if answer == "stall":
            await asyncio.Event().wait()
        if answer == "unreachable":
            raise httpx2.ConnectError("private fixture")
        return httpx2.Response(204 if answer == "ok" else 500)

    async def run() -> None:
        async with (
            asyncio.timeout(5),
            httpx2.AsyncClient(
                transport=httpx2.MockTransport(gateway), base_url="http://gateway"
            ) as client,
        ):
            store = MagicMock(spec=RelayStore)
            await Relay(store, client, "example", UUID(int=1)).ping()
            assert not store.method_calls

    asyncio.run(run())
    assert requests == [("/ping", b"", "Bearer example")]
    assert bool(caplog.records) is (answer != "ok")
    assert "private fixture" not in caplog.text


def test_the_schedule_survives_a_failed_tick(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(scheduling, "TICK", 0.001)
    bench, sent = Bench(), asyncio.Event()
    bench.store.claim_highlight.side_effect = [
        psycopg.OperationalError("private fixture"),
        *[(7, Draft("Example"))] * 5,
    ]

    async def send(*_: object) -> None:
        sent.set()

    bench.relay.transmit.side_effect = send

    async def run() -> None:
        task = asyncio.create_task(bench.scheduler.run())
        await asyncio.wait_for(sent.wait(), 5)
        await bench.scheduler.stop(task)
        assert task.done()

    with caplog.at_level(logging.ERROR):
        asyncio.run(run())
    assert "OperationalError" in caplog.text and "private fixture" not in caplog.text


def test_stopping_finishes_the_claimed_highlight_and_starts_no_other() -> None:
    bench = Bench()
    started, delivered = asyncio.Event(), []

    async def slow(_: int, text: str) -> None:
        started.set()
        await asyncio.sleep(0.05)
        delivered.append(text)

    bench.relay.transmit.side_effect = slow

    async def run() -> None:
        task = asyncio.create_task(bench.scheduler.run())
        await started.wait()
        await bench.scheduler.stop(task)

    asyncio.run(run())
    assert delivered == ["digest text"]


def test_stopping_does_not_wait_forever(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scheduling, "STOP_WITHIN", 0.01)
    bench, started = Bench(), asyncio.Event()

    async def stuck(*_: object) -> None:
        started.set()
        await asyncio.Event().wait()

    bench.relay.transmit.side_effect = stuck

    async def run() -> None:
        task = asyncio.create_task(bench.scheduler.run())
        await started.wait()
        await asyncio.wait_for(bench.scheduler.stop(task), 5)
        assert task.cancelled()

    asyncio.run(run())


@pytest.mark.parametrize(
    "told,sent,draft,written",
    [
        ([], 0, Draft("Example", (Ref("item", 1),), ("1",)), [("2026-03-04", 7), ("1", 7)]),
        ([], 0, None, [("2026-03-04", None)]),
        ([("2026-03-04",)], 0, Draft("Example"), []),
        ([], 12, Draft("Example"), []),
    ],
)
def test_a_claim_is_written_once_and_within_the_cap(
    monkeypatch: pytest.MonkeyPatch,
    told: list[tuple[str]],
    sent: int,
    draft: Draft | None,
    written: list[tuple[str, int | None]],
) -> None:
    connect = MagicMock()
    monkeypatch.setattr("relance.relay.store.psycopg.connect", connect)
    connection = connect.return_value.__enter__.return_value
    rows: list[tuple[str, int | None]] = []

    def execute(query: str, values: tuple[Any, ...] = ()) -> Any:
        result = MagicMock()
        if query.startswith("SELECT key"):
            return told
        if query.startswith("SELECT count"):
            result.fetchone.return_value = (sent,)
        if "INTO relay.outbound (" in query:
            result.fetchone.return_value = (7,)
        if "INTO relay.highlights" in query:
            rows.append((values[1], values[2]))
        return result

    connection.execute.side_effect = execute
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.execute.return_value = []
    store = RelayStore("postgresql://unused")
    claimed = store.claim_highlight(
        "digest",
        "2026-03-04",
        now=NOW,
        since=NOW,
        day_start=NOW,
        cap=12,
        compose=lambda seen: draft,
    )
    assert rows == written
    assert claimed == ((7, draft) if written and draft else None)
    store.release_highlight(7)
    assert connection.execute.call_args.args[1] == (7,)


def test_a_claim_records_the_version_read_with_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = MagicMock()
    monkeypatch.setattr("relance.relay.store.psycopg.connect", connect)
    connection = connect.return_value.__enter__.return_value
    recorded: list[tuple[Any, ...]] = []

    def execute(query: str, values: tuple[Any, ...] = ()) -> Any:
        result = MagicMock()
        if query.startswith("SELECT key"):
            return []
        result.fetchone.return_value = (0,) if query.startswith("SELECT count") else (7,)
        if "INTO relay.outbound_refs" in query:
            recorded.append(values)
        return result

    connection.execute.side_effect = execute
    cursor = connection.cursor.return_value.__enter__.return_value
    found = {field.name: getattr(item(3), field.name) for field in fields(Item)}
    cursor.execute.side_effect = lambda query, _: (
        [{**found, "version": "item-version"}]
        if "open_items" in query
        else [{"ref": 3, "name": "Dana", "subject": "Example", "version": "2"}]
    )
    seen: list[Snapshot] = []

    def compose(snapshot: Snapshot) -> Draft:
        seen.append(snapshot)
        return Draft("Example", (Ref("item", 3), Ref("candidate", 3)))

    RelayStore("postgresql://unused").claim_highlight(
        "digest", None, now=NOW, since=NOW, day_start=NOW, cap=12, compose=compose
    )
    assert seen == [Snapshot((item(3),), (Candidate(3, "Dana", "Example"),))]
    assert recorded == [(7, "item", 3, "item-version"), (7, "candidate", 3, "2")]


def test_text_from_messages_is_absent_from_representations() -> None:
    held = (item(1, summary="private fixture"), Candidate(1, "private fixture", "private fixture"))
    assert "private fixture" not in repr(held) + repr(Draft("private fixture"))
