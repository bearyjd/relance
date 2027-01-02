import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from relance.crm.items import Action, InvalidTransition, ItemStore
from relance.extraction.queue import ExtractionQueue
from relance.extraction.reader import IngestReader
from relance.knowledge.candidates import CandidateStore
from relance.worker import (
    MAX_RETRY,
    PURGE_STEPS,
    Job,
    Worker,
    build_jobs,
    create_app,
    enabled,
    from_env,
)

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)


def returning(*results: int | Exception) -> Callable[[datetime], Awaitable[int]]:
    return AsyncMock(side_effect=results)


def test_failures_back_off_to_a_cap_and_recover(caplog: pytest.LogCaptureFixture) -> None:
    private = "synthetic row content"
    job = Job("fixture", 30, returning(*[ValueError(private)] * 8, 100, 99), batch=100)
    worker = Worker([job], clock=lambda: NOW)

    async def run() -> list[float]:
        return [await worker.step(job) for _ in range(10)]

    with caplog.at_level(logging.WARNING):
        delays = asyncio.run(run())
    assert delays[:3] == [5, 10, 20] and max(delays) == delays[7] == MAX_RETRY
    # A full batch runs again at once, a partial one waits for its schedule.
    assert delays[8:] == [0, 30]
    assert worker.states["fixture"].failures == 0
    assert worker.states["fixture"].last_success == NOW
    assert "ValueError" in caplog.text and private not in caplog.text


def test_a_failing_or_stuck_job_does_not_stop_the_others() -> None:
    finished = asyncio.Event()
    runs = 0

    async def healthy(_: datetime) -> int:
        nonlocal runs
        runs += 1
        if runs == 3:
            finished.set()
        return 0

    async def stuck(_: datetime) -> int:
        await asyncio.Event().wait()
        return 0

    async def run() -> None:
        jobs = [
            Job("failing", 0, returning(RuntimeError(), RuntimeError())),
            Job("stuck", 0, stuck),
            Job("healthy", 0, healthy),
        ]
        worker = Worker(jobs)
        task = asyncio.create_task(worker.run())
        await asyncio.wait_for(finished.wait(), 2)
        assert not task.done() and worker.states["failing"].failures == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())


def test_registry_rejects_duplicates_and_follows_the_consumer_settings() -> None:
    job = Job("fixture", 1, returning())
    with pytest.raises(ValueError, match="unique"):
        Worker([job, job])

    def names(crm: bool, knowledge: bool) -> list[str]:
        ingest = cast(IngestReader, MagicMock())
        jobs = build_jobs("unused", ingest, crm=crm, knowledge=knowledge, keep_days=90)
        return [job.name for job in jobs]

    crm, knowledge = ["wake_items", "age_out_items"], ["expire_candidates"]
    assert names(True, True) == [
        "collect",
        "advance_purges",
        "expire_bodies",
        "prune_drafts",
        *crm,
        *knowledge,
    ]
    assert names(False, True) == [
        "collect",
        "advance_purges",
        "expire_bodies",
        "prune_drafts",
        *knowledge,
    ]
    assert names(True, False) == [
        "collect",
        "advance_purges",
        "expire_bodies",
        "prune_drafts",
        *crm,
    ]
    assert names(False, False) == ["collect", "advance_purges", "expire_bodies", "prune_drafts"]


def test_jobs_pass_the_worker_clock_to_each_transition(monkeypatch: pytest.MonkeyPatch) -> None:
    items, candidates, queue = MagicMock(), MagicMock(), MagicMock()
    expire = MagicMock(return_value=4)
    monkeypatch.setattr("relance.worker.expire_bodies", expire)
    prune = MagicMock(return_value=5)
    monkeypatch.setattr("relance.worker.prune_drafts", prune)
    items.return_value.apply_due.return_value = 1
    candidates.return_value.expire.return_value = 2
    queue.return_value.advance_purge.return_value = False
    monkeypatch.setattr("relance.worker.ItemStore", items)
    monkeypatch.setattr("relance.worker.CandidateStore", candidates)
    monkeypatch.setattr("relance.worker.ExtractionQueue", queue)
    monkeypatch.setattr("relance.worker.collect_events", AsyncMock(return_value=3))
    ingest = cast(IngestReader, MagicMock())
    jobs = build_jobs("unused", ingest, crm=True, knowledge=True, keep_days=7)

    async def run() -> list[int]:
        return [await job.run(NOW) for job in jobs]

    assert asyncio.run(run()) == [3, 0, 4, 5, 1, 1, 2]
    calls = items.return_value.apply_due.call_args_list
    assert [call.args[0] for call in calls] == [Action.WAKE, Action.AGED_OUT]
    assert all(call.kwargs == {"now": NOW, "limit": 100} for call in calls)
    candidates.return_value.expire.assert_called_once_with(now=NOW, limit=100)
    expire.assert_called_once_with("unused", days=7, now=NOW, limit=100)
    prune.assert_called_once_with("unused")


def test_a_failing_purge_leaves_the_others_and_collection_their_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue, collected = MagicMock(), AsyncMock(return_value=3)
    monkeypatch.setattr("relance.worker.ExtractionQueue", queue)
    monkeypatch.setattr("relance.worker.collect_events", collected)
    step = queue.return_value.advance_purge
    ingest = cast(IngestReader, MagicMock())
    jobs = build_jobs("unused", ingest, crm=False, knowledge=False, keep_days=90)
    collect, job = jobs[:2]
    assert (collect.name, job.name, job.section) == ("collect", "advance_purges", "purge")

    async def run() -> int:
        return await job.run(NOW)

    step.side_effect = [True, True, False]
    assert asyncio.run(run()) == 0
    assert step.call_count == 3
    # More steps are waiting than one run takes, so the job runs again at once.
    step.reset_mock(side_effect=True)
    step.return_value = True
    assert asyncio.run(run()) == job.batch
    assert step.call_count == PURGE_STEPS
    # However often it fails, the next run is no later, and collection does not notice.
    step.side_effect = psycopg.OperationalError("synthetic")
    worker = Worker(jobs, clock=lambda: NOW)

    async def alternate() -> list[tuple[float, float]]:
        return [(await worker.step(job), await worker.step(collect)) for _ in range(8)]

    assert asyncio.run(alternate()) == [(5, 5)] * 8
    assert worker.states["advance_purges"].failures == 8
    assert worker.states["collect"].failures == 0
    assert collected.await_count == 8
    # One failure leaves the other purges their turn. A second one ends the steps.
    for answers, calls in (
        ([psycopg.OperationalError("synthetic"), True, False], 3),
        ([psycopg.OperationalError("synthetic")] * 3, 2),
    ):
        step.reset_mock()
        step.side_effect = answers
        with pytest.raises(psycopg.OperationalError):
            asyncio.run(run())
        assert step.call_count == calls


@pytest.mark.parametrize("mode", ["simulator", "live"])
def test_health_reports_disabled_extraction_and_kept_work_in_every_mode(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = tmp_path / "token"
    token.write_text("synthetic\n")
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", mode)
    monkeypatch.setenv("DATABASE_URL", "unused")
    monkeypatch.setenv("RELANCE_INGEST_ORIGIN", "http://ingest:8000")
    monkeypatch.setenv("RELANCE_INGEST_READ_TOKEN_FILE", str(token))
    monkeypatch.setattr(
        "relance.worker.build_jobs", lambda *_, **__: [Job("fixture", 60, returning(0))]
    )
    monkeypatch.setattr(ExtractionQueue, "pending", lambda _: 7)
    with TestClient(from_env()) as client:
        body = client.get("/healthz").json()
    assert body["extraction"] == {"dispatch": "disabled", "pending": 7}


@pytest.mark.parametrize(
    "off,expected",
    [
        ("RELANCE_CRM_ENABLED", {"crm": False, "knowledge": True, "keep_days": 90}),
        ("RELANCE_KNOWLEDGE_ENABLED", {"crm": True, "knowledge": False, "keep_days": 90}),
    ],
)
def test_each_consumer_setting_reaches_only_its_own_jobs(
    off: str, expected: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = tmp_path / "token"
    token.write_text("synthetic\n")
    for name in ("RELANCE_CRM_ENABLED", "RELANCE_KNOWLEDGE_ENABLED", "RELANCE_RETENTION_DAYS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(off, "false")
    monkeypatch.setenv("DATABASE_URL", "unused")
    monkeypatch.setenv("RELANCE_INGEST_ORIGIN", "http://ingest:8000")
    monkeypatch.setenv("RELANCE_INGEST_READ_TOKEN_FILE", str(token))
    build = MagicMock(return_value=[])
    monkeypatch.setattr("relance.worker.build_jobs", build)
    from_env()
    # No model is on here, so nothing is written for either.
    assert build.call_args.kwargs == {**expected, "writes": False}


def test_compose_passes_both_consumer_settings_to_the_worker() -> None:
    compose = (Path(__file__).parents[2] / "compose.yaml").read_text()
    service = compose.split("\n  worker:\n")[1].split("\n\n")[0]
    for name in ("RELANCE_CRM_ENABLED", "RELANCE_KNOWLEDGE_ENABLED"):
        assert f"      {name}: ${{{name}:-true}}\n" in service
    assert "      RELANCE_RETENTION_DAYS: ${RELANCE_RETENTION_DAYS:-90}\n" in service


def test_health_reports_a_job_that_hangs_without_failing() -> None:
    now = NOW
    queue = MagicMock()
    queue.pending.return_value = 0
    hangs = False

    async def run(_: datetime) -> int:
        if hangs:
            await asyncio.Event().wait()
        return 0

    job = Job("fixture", 60, run)
    worker = Worker([job], clock=lambda: now)
    limit = timedelta(seconds=60 + MAX_RETRY)

    # A job that has never succeeded counts from the worker's start.
    now = NOW + limit
    assert worker.overdue() == set()
    now += timedelta(microseconds=1)
    assert worker.overdue() == {"fixture"}
    asyncio.run(worker.step(job))
    assert worker.overdue() == set()

    hangs = True
    with TestClient(create_app(worker, queue, AsyncMock())) as client:
        assert client.get("/healthz").json()["status"] == "ok"
        now += limit + timedelta(microseconds=1)
        body = client.get("/healthz").json()
    assert body["status"] == "degraded"
    assert body["jobs"]["fixture"]["overdue"] and body["jobs"]["fixture"]["failures"] == 0


def test_health_shows_failing_jobs_and_fails_without_a_database_or_runner() -> None:
    queue, ingest = MagicMock(), AsyncMock()
    queue.pending.return_value = 0
    worker = Worker([Job("fixture", 60, returning(RuntimeError()))])
    app = create_app(worker, queue, ingest)
    # Without the lifespan nothing runs the jobs.
    assert TestClient(app).get("/healthz").status_code == 503
    with TestClient(app) as client:
        worker.states["fixture"].failures = 1
        body = client.get("/healthz").json()
        assert body["status"] == "degraded" and body["jobs"]["fixture"]["failures"] == 1
        queue.pending.side_effect = psycopg.OperationalError()
        assert client.get("/healthz").status_code == 503
    ingest.aclose.assert_awaited_once()


def test_consumer_settings_reject_unknown_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELANCE_CRM_ENABLED", raising=False)
    assert enabled("RELANCE_CRM_ENABLED")
    monkeypatch.setenv("RELANCE_CRM_ENABLED", "false")
    assert not enabled("RELANCE_CRM_ENABLED")
    monkeypatch.setenv("RELANCE_CRM_ENABLED", "no")
    with pytest.raises(ValueError, match="must be true or false"):
        enabled("RELANCE_CRM_ENABLED")


def test_scheduled_item_transitions_record_the_system_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MagicMock()
    connection = manager.__enter__.return_value
    monkeypatch.setattr("relance.crm.items.psycopg.connect", MagicMock(return_value=manager))
    item = uuid4()
    connection.execute.return_value.fetchall.return_value = [
        {
            "id": item,
            "status": "open",
            "kind": "fyi",
            "created_at": NOW - timedelta(days=7),
            "snoozed_until": None,
            "resolution": None,
            "dismiss_reason": None,
            "closed_at": None,
        }
    ]
    assert ItemStore("unused").apply_due(Action.AGED_OUT, now=NOW) == 1
    selected, updated, event = connection.execute.call_args_list
    assert selected.args[1] == (NOW - timedelta(days=7), 100)
    assert updated.args[1] == ("done", None, "aged_out", None, NOW, NOW, item)
    assert event.args[1] == (item, "system", "aged_out", "open", "done", NOW)


def test_scheduled_transitions_reject_owner_actions_and_naive_times() -> None:
    store = ItemStore("unused")
    for action in set(Action) - {Action.WAKE, Action.AGED_OUT}:
        with pytest.raises(InvalidTransition, match="on a schedule"):
            store.apply_due(action, now=NOW)
    with pytest.raises(ValueError, match="aware time"):
        store.apply_due(Action.WAKE, now=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match="aware time"):
        CandidateStore("unused").expire(now=NOW.replace(tzinfo=None))


def test_pending_work_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = MagicMock()
    result = connect.return_value.__enter__.return_value.execute.return_value
    monkeypatch.setattr("relance.extraction.queue.psycopg.connect", connect)
    result.fetchone.return_value = (4,)
    assert ExtractionQueue("unused").pending() == 4
    result.fetchone.return_value = None
    with pytest.raises(RuntimeError, match="count pending"):
        ExtractionQueue("unused").pending()


def extracting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token, key = tmp_path / "token", tmp_path / "key"
    token.write_text("synthetic\n")
    key.write_bytes(bytes(32))
    key.chmod(0o400)
    for name, value in {
        "RELANCE_DEPLOY_MODE": "simulator",
        "RELANCE_EXTRACTION": "simulator",
        "DATABASE_URL": "unused",
        "RELANCE_INGEST_ORIGIN": "http://ingest:8000",
        "RELANCE_INGEST_READ_TOKEN_FILE": str(token),
        "RELANCE_FIELD_KEY_FILE": str(key),
        "RELANCE_CRM_ENABLED": "true",
        "RELANCE_KNOWLEDGE_ENABLED": "true",
    }.items():
        monkeypatch.setenv(name, value)


def test_extraction_runs_in_the_simulator_or_with_a_local_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extracting(tmp_path, monkeypatch)
    built: list[Worker] = []
    started: Callable[[], object] = from_env  # create_app is replaced below.

    def create(worker: Worker, *_: object, mode: str) -> str:
        built.append(worker)
        return mode

    monkeypatch.setattr("relance.worker.create_app", create)
    assert started() == "simulator" and {"extract", "write_drafts"} <= built[-1].states.keys()
    # Drafts answer items, which belong to the CRM.
    monkeypatch.setenv("RELANCE_CRM_ENABLED", "false")
    assert started() and "extract" in built[-1].states
    assert "write_drafts" not in built[-1].states
    # With both consumers off a result would be thrown away, so the work stays queued.
    monkeypatch.setenv("RELANCE_KNOWLEDGE_ENABLED", "false")
    assert started() == "disabled" and "extract" not in built[-1].states
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "live")
    with pytest.raises(ValueError, match="only in the simulator"):
        from_env()
    monkeypatch.delenv("RELANCE_DEPLOY_MODE")
    with pytest.raises(ValueError, match="only in the simulator"):
        from_env()
    # A local model may read real messages, and has to be named.
    monkeypatch.setenv("RELANCE_EXTRACTION", "local")
    monkeypatch.setenv("RELANCE_CRM_ENABLED", "true")
    monkeypatch.delenv("RELANCE_LOCAL_MODEL", raising=False)
    with pytest.raises(ValueError, match="RELANCE_LOCAL_MODEL"):
        from_env()
    monkeypatch.setenv("RELANCE_LOCAL_MODEL", "fixture:1b")
    assert started() == "local" and {"extract", "write_drafts"} <= built[-1].states.keys()


def test_health_names_the_simulated_dispatch(caplog: pytest.LogCaptureFixture) -> None:
    queue = MagicMock()
    queue.pending.return_value = 2
    worker = Worker([Job("fixture", 60, returning(0))])
    with TestClient(create_app(worker, queue, AsyncMock(), mode="simulator")) as client:
        body = client.get("/healthz").json()
    assert body["extraction"] == {"dispatch": "simulated", "pending": 2}
    assert "extraction_dispatch_simulated" in caplog.text


def test_only_the_extraction_overlay_mounts_the_field_key_in_the_worker() -> None:
    root = Path(__file__).parents[2]
    base = (root / "compose.yaml").read_text().split("\n  worker:\n")[1].split("\n\n")[0]
    assert "field" not in base and "RELANCE_EXTRACTION" not in base
    overlay = (root / "compose.extraction.yaml").read_text()
    # The volume setup refuses the setting in a live deployment before anything else starts.
    for service in ("initialize", "migrate", "relay", "worker"):
        part = overlay.split(f"\n  {service}:\n")[1]
        assert part.startswith("    environment:\n      RELANCE_EXTRACTION: simulator\n")
    assert overlay.count("field:/run/relance/field:ro") == 1
