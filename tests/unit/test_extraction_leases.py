from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from relance.db.limits import LIMITS
from relance.extraction.leases import LEASE_SECONDS, Early, Lease, Leases, Work

NOW = datetime(2026, 2, 3, tzinfo=UTC)


def response(*, row: object = None, rows: list[dict[str, object]] | None = None) -> MagicMock:
    result = MagicMock()
    result.fetchone.return_value = row
    result.fetchall.return_value = [] if rows is None else rows
    result.rowcount = 0
    return result


def test_claim_does_not_load_jobs_for_disabled_or_currently_leased_conversations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MagicMock()
    connection = manager.__enter__.return_value
    monkeypatch.setattr(Leases, "_connect", lambda _: manager)
    leases = Leases("unused")
    scope = uuid4()
    clock = [response(row={"seq": 0}), response(row={"stamp": NOW})]
    connection.execute.side_effect = [*clock, response()]
    assert leases.claim(scope) is None
    assert connection.execute.call_count == 3
    connection.reset_mock()
    connection.execute.side_effect = [*clock, response(row={"version": "41"}), response(row=(1,))]
    assert leases.claim(scope) is None
    assert connection.execute.call_count == 4


@pytest.mark.parametrize("knowledge", [True, False])
def test_work_that_no_active_consumer_would_use_is_not_leased(
    monkeypatch: pytest.MonkeyPatch, knowledge: bool
) -> None:
    manager = MagicMock()
    connection = manager.__enter__.return_value
    monkeypatch.setattr(Leases, "_connect", lambda _: manager)
    connection.execute.side_effect = [
        response(row={"seq": 0}),
        response(row={"stamp": NOW}),
        response(row={"version": "41"}),
        response(),
    ]
    assert Leases("unused").claim(uuid4(), crm=False, knowledge=knowledge) is None
    statements = [call.args[0] for call in connection.execute.call_args_list]
    assert len(statements) == (4 if knowledge else 3)
    assert not any("extraction_pending" in statement for statement in statements)


def test_lease_retries_only_current_generation_and_release_preserves_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MagicMock()
    connection = manager.__enter__.return_value
    monkeypatch.setattr(Leases, "_connect", lambda _: manager)
    scope, message = uuid4(), uuid4()
    available = response(rows=[{"message_id": message, "event_seq": 1, "last_activity_at": None}])
    clock = [response(row={"seq": 1}), response(row={"stamp": NOW})]
    enabled = response(row={"version": "41"})
    connection.execute.side_effect = [
        *clock,
        enabled,
        response(),
        response(),
        available,
        response(),
    ]
    leases = Leases("unused")
    claimed = leases.claim(scope)
    assert claimed is not None and claimed.jobs == (Work(message, 1),)

    stale = response(rows=[{"message_id": message, "event_seq": 2, "attempts": 0}])
    connection.execute.side_effect = [*clock, enabled, stale, response()]
    assert not leases.defer(claimed)

    current = response(rows=[{"message_id": message, "event_seq": 1, "attempts": 0}])
    connection.execute.side_effect = [*clock, enabled, current, response()]
    assert leases.defer(claimed)
    assert connection.execute.call_args.args[1] == (
        [message],
        [1],
        [NOW + timedelta(minutes=1)],
        claimed.id,
        scope,
    )

    released = response()
    released.rowcount = 1
    connection.execute.side_effect = [*clock, released]
    assert leases.release(claimed)
    assert "DELETE" not in connection.execute.call_args.args[0]


def test_a_clock_change_in_the_session_zone_does_not_lengthen_a_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MagicMock()
    connection = manager.__enter__.return_value
    monkeypatch.setattr(Leases, "_connect", lambda _: manager)
    # One second before New York repeats an hour.
    now = datetime(2026, 11, 1, 5, 59, 59, tzinfo=UTC)
    connection.execute.side_effect = [
        response(row={"seq": 1}),
        response(row={"stamp": now.astimezone(ZoneInfo("America/New_York"))}),
        response(row={"version": "41"}),
        response(),
        response(),
        response(rows=[{"message_id": uuid4(), "event_seq": 1, "last_activity_at": None}]),
        response(),
    ]
    lease = Leases("unused").claim(uuid4())
    assert lease is not None
    assert lease.expires_at.astimezone(UTC) - now == timedelta(seconds=LEASE_SECONDS)


def test_narrowing_returns_the_later_jobs_and_keeps_the_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MagicMock()
    connection = manager.__enter__.return_value
    monkeypatch.setattr(Leases, "_connect", lambda _: manager)
    first, second = Work(uuid4(), 1), Work(uuid4(), 2)
    lease = Lease(uuid4(), uuid4(), (first, second), NOW)
    connection.execute.side_effect = [
        response(row={"seq": 1}),
        response(row={"stamp": NOW}),
        response(),
    ]
    kept = Leases("unused").narrow(lease, 1)
    assert (kept.id, kept.jobs, kept.expires_at) == (lease.id, (first,), NOW)
    statement, values = connection.execute.call_args.args
    assert values == (lease.id, lease.conversation, [first.message_id])
    assert "DELETE" not in statement and "attempts" not in statement
    for count in (0, 2):
        with pytest.raises(ValueError, match="narrowed lease"):
            Leases("unused").narrow(lease, count)


def test_ready_conversations_are_listed_through_a_bounded_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MagicMock()
    scope = uuid4()
    manager.__enter__.return_value.execute.return_value = response(
        rows=[{"conversation_id": scope}]
    )
    connect = MagicMock(return_value=manager)
    monkeypatch.setattr("relance.extraction.leases.psycopg.connect", connect)
    assert Leases("unused").ready() == [scope]
    assert LIMITS.items() <= connect.call_args.kwargs.items()


def test_early_work_names_the_messages_and_the_vip_mark_without_leasing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MagicMock()
    connection = manager.__enter__.return_value
    monkeypatch.setattr(Leases, "_connect", lambda _: manager)
    leases, scope, message = Leases("unused"), uuid4(), uuid4()

    def look(waited: timedelta, vip: bool = False) -> Early | None:
        job = {"message_id": message, "event_seq": 1, "last_activity_at": NOW - waited}
        connection.execute.side_effect = [
            response(row={"seq": 1}),
            response(row={"stamp": NOW}),
            response(row={"version": "41"}),
            response(rows=[job]),
            response(row={"vip": vip}),
        ]
        return leases.early(scope)

    assert look(timedelta(seconds=119)) is None
    assert look(timedelta(minutes=2)) == Early(frozenset({message}), vip=False)
    assert look(timedelta(minutes=2), vip=True) == Early(frozenset({message}), vip=True)
    statements = [call.args[0] for call in connection.execute.call_args_list]
    assert not any("UPDATE core" in statement for statement in statements)

    connection.execute.reset_mock()
    connection.execute.side_effect = [
        response(row={"seq": 1}),
        response(row={"stamp": NOW}),
        response(),
    ]
    assert leases.early(scope) is None  # Disabled, so its work is not even looked at.
    assert connection.execute.call_count == 3
