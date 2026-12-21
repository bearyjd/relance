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
