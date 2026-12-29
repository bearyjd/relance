"""Health and metrics routes expose counts and states, under labels from closed sets."""

import asyncio
import re
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from relance.extraction.budget import CallBudget
from relance.extraction.queue import Backlog, ExtractionQueue
from relance.extraction.reader import IngestReader
from relance.ingest.app import create_app as ingest_app
from relance.ingest.store import IngestStore
from relance.knowledge.vault import VaultSink
from relance.metrics import Sample, exposition
from relance.relay.app import create_app as relay_app
from relance.relay.gateway.app import create_app as gateway_app
from relance.relay.gateway.signal import SignalAdapter, SignalNotReached
from relance.web import browser
from relance.web.auth import Sessions
from relance.web.browser import SESSION
from relance.web.browser import create_app as web_app
from relance.worker import Job, Worker, create_app, job_app

OWNER = uuid4()
LINE = re.compile(r'relance_[a-z_]+(\{(state|job|task)="[a-z_]+"\})? \d+(\.\d+)?')
NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)


def values(text: str) -> dict[str, float]:
    lines = text.splitlines()
    assert lines and all(LINE.fullmatch(line) for line in lines)
    return {name: float(value) for name, value in (line.rsplit(" ", 1) for line in lines)}


def test_a_label_outside_its_closed_set_is_refused() -> None:
    for labels in ({"job": "Synthetic contact"}, {"contact": "up"}, {"state": str(uuid4())}):
        with pytest.raises(ValueError, match="closed set"):
            exposition([Sample("fixture", 1, labels)])
    assert bytes(exposition([Sample("fixture", 1.23456)]).body) == b"relance_fixture 1.235\n"


def test_worker_metrics_count_queued_and_failed_segments() -> None:
    queue = MagicMock(spec=ExtractionQueue)
    queue.pending.return_value = 10
    queue.backlog.return_value = [Backlog(uuid4(), 7, 0), Backlog(uuid4(), 3, 2)]
    ingest = MagicMock(spec=IngestReader)
    ingest.aclose = AsyncMock()
    collect = Job("collect", 5, AsyncMock(return_value=0))
    worker = Worker([collect], clock=lambda: NOW)
    asyncio.run(worker.step(collect))
    worker.states["collect"].failures = 2
    with TestClient(create_app(Worker([], clock=lambda: NOW), queue, ingest)) as client:
        text = client.get("/metrics").text
        assert values(text) == {
            "relance_extraction_queue_messages": 10,
            "relance_extraction_failed_messages": 2,
            'relance_extraction_segments{state="queued"}': 1,
            'relance_extraction_segments{state="failed"}': 1,
        }
        queue.backlog.side_effect = psycopg.OperationalError("synthetic private detail")
        refused = client.get("/metrics")
        assert refused.status_code == 503 and "private" not in refused.text

    worker._clock = lambda: NOW + timedelta(seconds=90)
    assert {(s.name, s.value) for s in worker.samples()} == {
        ("job_failures", 2),
        ("job_overdue", False),
        ("job_last_success_age_seconds", 90),
    }


def test_vault_metrics_count_deliveries() -> None:
    sink = VaultSink("unused", Path("unused"))
    sink.report = MagicMock(  # type: ignore[method-assign]
        return_value=(False, {"vault": {"pending": 4, "retrying": 1}})
    )
    with TestClient(job_app(Worker([]), sink.report, measure=sink.samples)) as client:
        assert values(client.get("/metrics").text) == {
            'relance_vault_deliveries{state="pending"}': 4,
            'relance_vault_deliveries{state="retrying"}': 1,
        }


def test_ingest_metrics_give_the_last_event_age() -> None:
    store = MagicMock(spec=IngestStore)
    client = TestClient(ingest_app(store, "synthetic-token"))
    store.last_event_age.return_value = None
    assert client.get("/metrics").text == ""
    store.last_event_age.return_value = 12.5
    assert values(client.get("/metrics").text) == {"relance_ingest_last_event_age_seconds": 12.5}
    store.last_event_age.side_effect = psycopg.OperationalError("synthetic private detail")
    refused = client.get("/metrics")
    assert refused.status_code == 503 and "private" not in refused.text


def test_relay_metrics_report_stopped_tasks() -> None:
    app = relay_app(
        MagicMock(),
        AsyncMock(),
        gateway_origin="http://gateway",
        self_token="fixture",  # noqa: S106 - fixture value
        send_token="fixture",  # noqa: S106 - fixture value
        owner=OWNER,
        origin="http://localhost:8000",
    )
    assert values(TestClient(app).get("/metrics").text) == {
        'relance_task_running{task="self_stream"}': 0,
        'relance_task_running{task="scheduler"}': 0,
    }


def test_gateway_reports_only_the_link_state(tmp_path: Path) -> None:
    adapter = SignalAdapter(tmp_path / "absent.sock", OWNER)
    client = TestClient(gateway_app(adapter, MagicMock()))

    def state() -> str:
        health = client.get("/healthz").json()
        assert health.keys() == {"status", "link"}
        assert health["status"] == ("ok" if health["link"] == "up" else "degraded")
        found = values(client.get("/metrics").text)
        assert set(found) == {
            f'relance_signal_link{{state="{name}"}}' for name in ("up", "down", "unknown")
        }
        assert found[f'relance_signal_link{{state="{health["link"]}"}}'] == 1
        assert sum(found.values()) == 1
        return str(health["link"])

    assert state() == "unknown"

    async def fail() -> None:
        with pytest.raises(SignalNotReached):
            await anext(adapter.events())

    asyncio.run(fail())
    assert state() == "down"


def test_the_link_is_up_only_while_a_subscription_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    class Connection:
        async def subscribe(
            self, identifiers: set[str], opened: Any, check: Any
        ) -> AsyncGenerator[dict[str, Any], None]:
            opened()
            while True:
                yield {}

    class Adapter(SignalAdapter):
        def _connect(self) -> Any:
            context = MagicMock()
            context.__aenter__ = AsyncMock(return_value=(Connection(), set()))
            context.__aexit__ = AsyncMock(return_value=False)
            return context

    monkeypatch.setattr(
        "relance.relay.gateway.signal.classify", lambda *_: ("ingest", {"fixture": 1})
    )
    adapter = Adapter(Path("unused"), OWNER)

    async def run() -> None:
        events = adapter.events()
        await anext(events)
        assert adapter.link == "up"
        await events.aclose()

    asyncio.run(run())
    assert adapter.link == "unknown"


def test_settings_shows_queued_and_failed_segments_of_enabled_conversations() -> None:
    queued, failed, off = uuid4(), uuid4(), uuid4()
    store = MagicMock(spec=IngestStore)
    store.configured_conversations.return_value = [
        {
            "id": identifier,
            "external_id": str(identifier),
            "title": title,
            "enabled": enabled,
            "channel": "signal",
            "knowledge_enabled": False,
        }
        for identifier, title, enabled in (
            (queued, "Synthetic <queued>", True),
            (failed, "Synthetic failed", True),
            (off, "Synthetic disabled", False),
        )
    ]
    sessions = MagicMock(spec=Sessions)
    sessions.active.return_value = True
    sessions.csrf.return_value = "fixture-csrf"
    discovery = MagicMock()
    discovery.list_conversations = AsyncMock(return_value=[])
    queue = MagicMock(spec=ExtractionQueue)
    queue.backlog.return_value = [
        Backlog(queued, 1, 0),
        Backlog(failed, 5, 3),
        Backlog(off, 9, 0),
    ]

    budget = MagicMock(spec=CallBudget, calls=200)
    budget.spent_until.return_value = None

    def page(source: ExtractionQueue | None) -> str:
        app = web_app(
            store, sessions, discovery, ["relance.example.test"], queue=source, budget=budget
        )
        with TestClient(app, base_url="https://relance.example.test") as client:
            client.cookies.set(SESSION, "fixture")
            return str(client.get("/settings").text)

    text = page(queue)
    assert "Synthetic &lt;queued&gt;" in text and "Queued · 1 message<" in text
    assert "Failed, waiting to retry · 5 messages, 3 failed" in text
    assert "Synthetic disabled" not in text and "9 message" not in text
    assert "model calls" not in text
    budget.spent_until.return_value = datetime(2026, 2, 4, tzinfo=UTC)
    assert "limit of 200 model calls is reached" in page(queue)
    assert "until 2026-02-04 00:00 UTC." in page(queue)
    queue.backlog.return_value = []
    assert "Nothing is queued." in page(queue)
    assert "Waiting for extraction" not in page(None)


def test_the_deployed_web_service_is_given_the_extraction_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, secret = tmp_path / "field.key", tmp_path / "secret"
    key.write_bytes(bytes(range(32)))
    key.chmod(0o600)
    secret.write_text("fixture")
    for name, value in {
        "DATABASE_URL": "unused",
        "RELANCE_FIELD_KEY_FILE": str(key),
        "RELANCE_SIGNAL_OWNER_ACI": str(UUID(int=1)),
        "RELANCE_WEB_PASSWORD_FILE": str(secret),
        "RELANCE_GATEWAY_ORIGIN": "http://gateway.invalid",
        "RELANCE_GATEWAY_DISCOVERY_TOKEN_FILE": str(secret),
        "RELANCE_WEB_HOSTS": "testserver",
        "RELANCE_DAILY_MODEL_CALLS": "30",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("RELANCE_LABELLING", raising=False)
    monkeypatch.setattr(browser, "Sessions", MagicMock())
    built = MagicMock()
    monkeypatch.setattr(browser, "create_app", built)

    browser.from_env()

    assert isinstance(built.call_args.kwargs["queue"], ExtractionQueue)
    assert built.call_args.kwargs["budget"].calls == 30


def test_an_unverified_owner_is_logged_without_the_reason(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = SignalAdapter(tmp_path / "absent.sock", OWNER)
    app = gateway_app(adapter, MagicMock(), verify_owner_on_startup=True)
    with pytest.raises(SignalNotReached), TestClient(app):
        pass
    assert "signal_owner_unverified error=SignalNotReached" in caplog.text
