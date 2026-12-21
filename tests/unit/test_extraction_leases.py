from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from relance.extraction.leases import Leases, Work

NOW = datetime(2026, 2, 3, tzinfo=UTC)


def response(*, row: object = None, rows: list[dict[str, object]] | None = None) -> MagicMock:
    result = MagicMock()
    result.fetchone.return_value = row
    result.fetchall.return_value = [] if rows is None else rows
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
    connection.execute.side_effect = [*clock, response(row={"enabled": True}), response(row=(1,))]
    assert leases.claim(scope) is None
    assert connection.execute.call_count == 4


def test_lease_acknowledges_only_current_generation_and_defers_without_dropping_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MagicMock()
    connection = manager.__enter__.return_value
    monkeypatch.setattr(Leases, "_connect", lambda _: manager)
    scope, message = uuid4(), uuid4()
    available = response(rows=[{"message_id": message, "event_seq": 1, "last_activity_at": None}])
    clock = [response(row={"seq": 1}), response(row={"stamp": NOW})]
    enabled = response(row={"enabled": True})
    connection.execute.side_effect = [*clock, enabled, response(), available, response()]
    leases = Leases("unused")
    claimed = leases.claim(scope)
    assert claimed is not None and claimed.jobs == (Work(message, 1),)

    apply = MagicMock()
    connection.execute.side_effect = [
        *clock,
        enabled,
        response(rows=[{"message_id": message, "event_seq": 2, "attempts": 0}]),
        response(),
    ]
    assert not leases.settle(claimed, apply)
    apply.assert_not_called()

    current = response(rows=[{"message_id": message, "event_seq": 1, "attempts": 0}])
    connection.execute.side_effect = [*clock, current, response()]
    assert leases.defer(claimed)
    assert connection.execute.call_args.args[1] == (
        1,
        NOW + timedelta(minutes=1),
        claimed.id,
        message,
    )

    connection.execute.side_effect = [*clock, enabled, current, response()]
    assert leases.settle(claimed, apply)
    apply.assert_called_once_with(connection)
