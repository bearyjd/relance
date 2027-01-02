"""The daily limit on model calls: the setting, the day it covers, and what is counted when."""

import asyncio
import secrets
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest
from test_drafts import snapshot as draft_snapshot
from test_extraction_dispatch import NOW, Rig, lease

from relance.extraction import budget
from relance.extraction.budget import BudgetSpent, CallBudget, Count, current, daily_calls
from relance.extraction.drafts import Request
from relance.extraction.drafts import simulated as simulated_drafter
from relance.extraction.fake import FakeLLM
from relance.relay.drafts import wording
from relance.relay.store import Ref, TakenDraft

TODAY = date(2026, 2, 3)
BERLIN = ZoneInfo("Europe/Berlin")


def test_the_limit_is_200_unless_the_owner_sets_another(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELANCE_DAILY_MODEL_CALLS", raising=False)
    assert daily_calls() == 200
    for value in ("10", "200", "100000"):
        monkeypatch.setenv("RELANCE_DAILY_MODEL_CALLS", value)
        assert daily_calls() == int(value)
    compose = (Path(__file__).parents[2] / "compose.yaml").read_text()
    for service in ("worker", "web"):
        part = compose.split(f"\n  {service}:\n")[1].split("\n\n")[0]
        assert "RELANCE_DAILY_MODEL_CALLS: ${RELANCE_DAILY_MODEL_CALLS:-200}\n" in part


@pytest.mark.parametrize("value", ["", "0", "9", "-20", "1e3", " 20", "20\n", "٢٠", "100001"])
def test_an_invalid_limit_stops_the_service(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("RELANCE_DAILY_MODEL_CALLS", value)
    with pytest.raises(ValueError, match="RELANCE_DAILY_MODEL_CALLS must be"):
        daily_calls()


@pytest.mark.parametrize(
    "day,later_day,expected",
    [
        (-400, None, (0, 0, None)),
        (-1, None, (0, 0, None)),
        (0, None, (0, 7, None)),
        (1, None, (1, 7, None)),  # A worker that read its clock just before midnight.
        (400, None, (1, 7, 400)),  # A clock that was far ahead does not block the days until then.
        (400, 500, (1, 7, 500)),  # The clock went back twice.
        (1, 400, (1, 7, 400)),
        (-400, 0, (0, 7, None)),  # The clock went back and has returned.
        (-1, 0, (0, 7, None)),
        (-1, 400, (0, 0, None)),  # The clock had been ahead, and tomorrow is over.
        (-400, -1, (0, 0, None)),  # The clock returned after the day ended.
    ],
)
def test_only_a_later_day_starts_at_zero(
    day: int, later_day: int | None, expected: tuple[int, int, int | None]
) -> None:
    def on(days: int | None) -> date | None:
        return None if days is None else TODAY + timedelta(days=days)

    stored = Count(TODAY + timedelta(days=day), 7, on(later_day))
    assert current(stored, TODAY) == (on(expected[0]), expected[1], on(expected[2]))


class Row:
    """The one database row, without a database."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.value: tuple[date, int, date | None] | None = (date(2000, 1, 1), 0, None)
        connect = MagicMock()
        connect.return_value.__enter__.return_value.execute = self.execute
        connect.return_value.__exit__.return_value = False
        monkeypatch.setattr("relance.extraction.budget.psycopg.connect", connect)

    def execute(
        self, query: str, params: tuple[date, int, date | None] | tuple[int] | None = None
    ) -> MagicMock:
        if params is not None:
            assert query.startswith("UPDATE core.model_calls")
            assert self.value is not None
            self.value = params if len(params) == 3 else (self.value[0], *params, self.value[2])
        return MagicMock(fetchone=lambda: self.value)


@pytest.mark.parametrize(
    "start,hours",
    [
        (datetime(2026, 3, 28, 23, tzinfo=UTC), 23),  # Summer time starts.
        (datetime(2026, 7, 1, 22, tzinfo=UTC), 24),
        (datetime(2026, 10, 24, 22, tzinfo=UTC), 25),  # Summer time ends.
    ],
)
def test_the_day_is_the_one_of_the_time_zone_however_long_it_is(
    monkeypatch: pytest.MonkeyPatch, start: datetime, hours: int
) -> None:
    row, now = Row(monkeypatch), start
    calls = CallBudget("unused", 1, zone=BERLIN, clock=lambda: now)
    calls.take()
    assert row.value == ((start.astimezone(BERLIN)).date(), 1, None)
    end = start + timedelta(hours=hours)
    # Every hour of the day is over the limit, the repeated one too.
    for hour in range(hours):
        now = start + timedelta(hours=hour, minutes=59)
        assert calls.spent_until() == end
        with pytest.raises(BudgetSpent):
            calls.take()
    now = end
    assert calls.spent_until() is None
    calls.take()
    now = start  # The clock goes back over midnight.
    with pytest.raises(BudgetSpent):
        calls.take()


def test_the_last_call_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    row = Row(monkeypatch)
    calls = CallBudget("unused", 2, clock=lambda: NOW)
    calls.take()
    assert caplog.text == ""
    calls.take()
    for _ in range(2):
        with pytest.raises(BudgetSpent):
            calls.take()
    assert caplog.text.count("model_calls_used_up") == 1
    assert row.value == (NOW.date(), 2, None)
    row.value = None  # Without a count nothing may be called.
    with pytest.raises(RuntimeError, match="not initialized"):
        calls.take()
    for check in (calls.available, calls.spent_until):
        with pytest.raises(RuntimeError, match="not initialized"):
            check()


def test_the_check_before_leasing_saves_a_corrected_day(monkeypatch: pytest.MonkeyPatch) -> None:
    row, now = Row(monkeypatch), NOW
    calls = CallBudget("unused", 10, clock=lambda: now)
    ahead = NOW.date() + timedelta(days=400)
    row.value = Count(ahead, 10)  # Used up while the clock was far ahead.
    for days in (0, 1):
        now = NOW + timedelta(days=days)
        assert not calls.available()
        assert row.value == (NOW.date() + timedelta(days=1), 10, ahead)
        assert calls.spent_until() == datetime(2026, 2, 5, tzinfo=UTC)
    now = NOW + timedelta(days=2)
    assert calls.available()
    assert row.value == (now.date(), 0, None)


def test_a_clock_two_days_ahead_blocks_as_long_as_settings_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row, now = Row(monkeypatch), NOW
    calls = CallBudget("unused", 10, clock=lambda: now)
    row.value = (NOW.date() + timedelta(days=2), 10, None)
    for days in (0, 1, 2):
        now = NOW + timedelta(days=days)
        for _ in range(2):  # Before and after the worker saves the day.
            assert calls.spent_until() == datetime(2026, 2, 6, tzinfo=UTC)
            assert not calls.available()
    now = NOW + timedelta(days=3)
    assert calls.spent_until() is None and calls.available()


def test_a_segment_over_the_limit_is_released_and_ends_the_pass(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rig, first, second, third = Rig(monkeypatch), lease(1), lease(1, uuid4()), lease(1, uuid4())
    rig.budget.take.side_effect = [None, BudgetSpent()]
    assert rig.run(first, second, third) == 1
    rig.leases.release.assert_called_once_with(second)
    rig.leases.defer.assert_not_called()
    assert rig.leases.claim.call_count == 2 and rig.provider.extract.await_count == 1
    assert "extraction_segment_failed" not in caplog.text


def test_nothing_is_leased_or_read_while_no_call_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(monkeypatch)
    rig.budget.available.return_value = False
    assert rig.run(lease(1)) == 0
    rig.leases.claim.assert_not_called()


def test_a_retried_answer_is_counted_again_and_stops_at_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig, held = Rig(monkeypatch), lease(1)
    rig.provider.extract.side_effect = lambda _: {"unexpected": True}
    rig.budget.take.side_effect = [None, BudgetSpent()]
    assert rig.run(held) == 0
    assert rig.budget.take.call_count == 2 and rig.provider.extract.await_count == 1
    rig.leases.release.assert_called_once_with(held)
    rig.leases.defer.assert_not_called()


def test_no_call_is_made_when_it_cannot_be_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    rig, held = Rig(monkeypatch), lease(1)
    rig.budget.take.side_effect = psycopg.OperationalError()
    assert rig.run(held) == 0
    rig.provider.extract.assert_not_awaited()
    rig.leases.defer.assert_called_once_with(held)


def test_a_draft_over_the_limit_is_refused_without_a_call(monkeypatch: pytest.MonkeyPatch) -> None:
    connect, model = MagicMock(), AsyncMock(wraps=FakeLLM().draft)
    execute = connect.return_value.__enter__.return_value.execute
    monkeypatch.setattr("relance.extraction.drafts.psycopg.connect", connect)
    monkeypatch.setattr(FakeLLM, "draft", model)
    monkeypatch.setattr(CallBudget, "take", MagicMock(side_effect=[None, BudgetSpent()]))
    text = draft_snapshot("Could you send the map?")
    source, scope = text.messages[-1].id, text.conversation_id
    asked = [Request(uuid4(), scope, "ask", [source]) for _ in range(2)]
    execute.return_value.fetchall.return_value = asked
    ingest = MagicMock(snapshot=AsyncMock(return_value=text))
    assert asyncio.run(simulated_drafter("unused", ingest).run(NOW)) == 2
    model.assert_awaited_once()
    assert [call.args for call in execute.call_args_list[1:]] == [
        ("SELECT relay.finish_draft(%s, %s)", (asked[0].id, "Yes, I can send the map.")),
        ("SELECT relay.refuse_draft(%s)", (asked[1].id,)),
    ]


def test_the_owner_is_told_why_there_is_no_draft() -> None:
    taken = TakenDraft(Ref("item", 12), "whatsapp", None, over_budget=True)
    assert wording(taken) == (
        "[WA] No draft for item 12: today's model calls are used up. Ask again tomorrow."
    )


def test_the_worker_passes_the_setting_to_both_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relance import worker

    seen: list[int] = []
    monkeypatch.setattr(
        budget.CallBudget, "__init__", lambda _self, _url, calls: seen.append(calls)
    )
    key = tmp_path / "key"
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o400)
    monkeypatch.setenv("RELANCE_FIELD_KEY_FILE", str(key))
    worker.extraction_job(
        "unused", MagicMock(), crm=True, knowledge=True, calls=11, mode="simulator"
    )
    worker.draft_job("unused", MagicMock(), calls=12, mode="simulator")
    assert seen == [11, 12, 12]  # Drafts and suggestions.
