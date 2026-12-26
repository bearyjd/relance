import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from relance.extraction.queue import ExtractionQueue, IngestEvent
from relance.ingest.retention import expire_bodies, retention_days
from relance.worker import Job, Worker, create_app

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)


def test_the_setting_defaults_to_90_days(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELANCE_RETENTION_DAYS", raising=False)
    assert retention_days() == 90
    for value in ("1", "30", "3650"):
        monkeypatch.setenv("RELANCE_RETENTION_DAYS", value)
        assert retention_days() == int(value)


@pytest.mark.parametrize(
    "value", ["", "0", "-1", "3651", "99999", "030", " 90", "90\n", "90.5", "1e2", "off", "٩٠"]
)
def test_any_other_setting_stops_the_worker(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELANCE_RETENTION_DAYS", value)
    with pytest.raises(ValueError, match="whole number from 1 to 3650"):
        retention_days()


def test_a_run_stops_at_its_limit_or_when_nothing_is_due(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = MagicMock()
    execute = connect.return_value.__enter__.return_value.execute
    monkeypatch.setattr(psycopg, "connect", connect)
    execute.return_value.fetchone.side_effect = [(60,), (40,)]
    assert expire_bodies("unused", days=90, now=NOW) == 100
    assert [call.args[1] for call in execute.call_args_list] == [(NOW, 90, 100), (NOW, 90, 40)]
    # Every batch commits by itself.
    assert connect.call_args.kwargs["autocommit"] is True
    execute.return_value.fetchone.side_effect = [(60,), (0,)]
    assert expire_bodies("unused", days=90, now=NOW) == 60
    with pytest.raises(ValueError, match="aware time"):
        expire_bodies("unused", days=90, now=NOW.replace(tzinfo=None))


def test_an_expired_message_leaves_the_queue_without_a_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = MagicMock()
    execute = connect.return_value.__enter__.return_value.execute
    scope, message = uuid4(), uuid4()
    execute.return_value.fetchone.side_effect = [(0, 0), None]
    monkeypatch.setattr(psycopg, "connect", connect)
    queue = ExtractionQueue("unused")
    redactions = MagicMock()
    monkeypatch.setattr(queue, "_redactions", redactions)
    assert queue.consume(0, [IngestEvent(1, "message.expired", scope, message, NOW)])
    redactions.apply.assert_not_called()
    statements = [call.args[0] for call in execute.call_args_list]
    assert [text.split(" ")[:3] for text in statements if text.startswith("DELETE")] == [
        ["DELETE", "FROM", "crm.corrections"],
        ["DELETE", "FROM", "core.extraction_pending"],
    ]
    assert not any("INSERT" in text for text in statements)


def test_health_reports_retention_apart_and_a_failure_degrades_it() -> None:
    queue = MagicMock()
    queue.pending.return_value = 0
    run = AsyncMock(side_effect=[0, RuntimeError()])
    job = Job("expire_bodies", 60, run, section="retention")
    worker = Worker([job], clock=lambda: NOW)
    client = TestClient(create_app(worker, queue, AsyncMock()))
    with client:
        body = client.get("/healthz").json()
        assert body["jobs"] == {} and body["status"] == "ok"
        assert body["retention"]["expire_bodies"]["failures"] == 0
        asyncio.run(worker.step(job))
        body = client.get("/healthz").json()
    assert body["status"] == "degraded"
    assert body["retention"]["expire_bodies"]["failures"] == 1
