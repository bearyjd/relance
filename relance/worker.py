"""Background process that collects ingest events and runs the scheduled state transitions."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse

from relance.crm.items import Action, ItemStore
from relance.db.fields import FieldProtector
from relance.extraction.budget import daily_calls
from relance.extraction.mode import Mode, extraction_mode
from relance.extraction.queue import ExtractionQueue, collect_events
from relance.extraction.reader import IngestReader
from relance.ingest.retention import (
    expire_bodies,
    prune_drafts,
    record_writing,
    retention_days,
)
from relance.knowledge.candidates import CandidateStore
from relance.logs import log_event
from relance.metrics import Sample, exposition

logger = logging.getLogger(__name__)
BATCH = 100
PURGE_STEPS = 20
FIRST_RETRY = 5.0
MAX_RETRY = 300.0


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Job:
    """One periodic task. `run` gets the time and returns how many of `batch` rows it handled."""

    name: str
    every: float
    run: Callable[[datetime], Awaitable[int]]
    batch: int = BATCH
    section: str = "jobs"  # where /healthz reports it
    max_retry: float = MAX_RETRY


@dataclass
class JobState:
    failures: int = 0
    last_success: datetime | None = None


class Worker:
    """Run each registered job on its own schedule, so a failing one delays only itself."""

    def __init__(self, jobs: Sequence[Job], *, clock: Callable[[], datetime] = utc_now) -> None:
        self._jobs = tuple(jobs)
        self._clock = clock
        self._started = clock()
        self.sections = {job.name: job.section for job in self._jobs}
        self.states = {job.name: JobState() for job in self._jobs}
        if len(self.states) != len(self._jobs):
            raise ValueError("Worker job names must be unique")

    async def step(self, job: Job) -> float:
        """Run a job once and return the seconds to wait before its next run."""
        state = self.states[job.name]
        try:
            now = self._clock()
            handled = await job.run(now)
        except Exception as error:
            state.failures += 1
            delay = min(job.max_retry, FIRST_RETRY * 2.0 ** min(state.failures - 1, 10))
            # Driver and HTTP messages can quote rows or URLs, so log only the error class.
            log_event(
                logger,
                logging.WARNING,
                "worker_job_failed",
                job=job.name,
                error=type(error),
                delay_seconds=delay,
            )
            return delay
        state.failures, state.last_success = 0, now
        return 0 if handled >= job.batch else job.every

    def overdue(self) -> set[str]:
        """Name the jobs without a recent success, including one that hangs without failing."""
        now = self._clock()
        return {
            job.name
            for job in self._jobs
            if now - (self.states[job.name].last_success or self._started)
            > timedelta(seconds=job.every + MAX_RETRY)
        }

    def samples(self) -> list[Sample]:
        """Each job's failures, whether it is overdue and how long ago it last succeeded."""
        now, overdue = self._clock(), self.overdue()
        samples = []
        for name, state in self.states.items():
            label = {"job": name}
            samples.append(Sample("job_failures", state.failures, label))
            samples.append(Sample("job_overdue", name in overdue, label))
            if state.last_success is not None:
                age = max(0.0, (now - state.last_success).total_seconds())
                samples.append(Sample("job_last_success_age_seconds", age, label))
        return samples

    async def _repeat(self, job: Job) -> None:
        while True:
            await asyncio.sleep(await self.step(job))

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            for job in self._jobs:
                group.create_task(self._repeat(job))


def build_jobs(
    url: str,
    ingest: IngestReader,
    *,
    crm: bool,
    knowledge: bool,
    keep_days: int,
    writes: bool | None = None,
) -> list[Job]:
    """List the jobs to run. Collection also applies erasures, so it is always on.

    Purges and retention cover all stored data, so they run whichever consumers are on.
    """
    queue, items, candidates = ExtractionQueue(url, crm=crm), ItemStore(url), CandidateStore(url)

    async def collect(_: datetime) -> int:
        return await collect_events(queue, ingest, limit=BATCH)

    async def purge(_: datetime) -> int:
        # A purge that fails must not delay the others, and is still reported and retried. A
        # second failure ends the steps, as each can take the whole time limit.
        failure = None
        more = False
        for _step in range(PURGE_STEPS):
            try:
                more = await asyncio.to_thread(queue.advance_purge, limit=BATCH)
            except psycopg.Error as error:
                if failure is not None:
                    break
                failure = error
                continue
            if not more:
                break
        if failure is not None:
            raise failure
        return BATCH if more else 0

    async def wake(now: datetime) -> int:
        return await asyncio.to_thread(items.apply_due, Action.WAKE, now=now, limit=BATCH)

    async def age_out(now: datetime) -> int:
        return await asyncio.to_thread(items.apply_due, Action.AGED_OUT, now=now, limit=BATCH)

    async def expire(now: datetime) -> int:
        return await asyncio.to_thread(candidates.expire, now=now, limit=BATCH)

    async def retain(now: datetime) -> int:
        return await asyncio.to_thread(expire_bodies, url, days=keep_days, now=now, limit=BATCH)

    async def prune(_: datetime) -> int:
        if writes is not None:  # Recorded at the first run, and again if the database lost it.
            await asyncio.to_thread(record_writing, url, writes)
        return await asyncio.to_thread(prune_drafts, url)

    jobs = [
        Job("collect", 5, collect),
        # The database makes a failed purge wait. The job itself must not wait longer each time,
        # or one purge that keeps failing would hold up the others.
        Job("advance_purges", 5, purge, section="purge", max_retry=FIRST_RETRY),
        Job("expire_bodies", 600, retain, section="retention"),
        Job("prune_drafts", 30, prune, section="retention"),
    ]
    if crm:
        jobs += [Job("wake_items", 30, wake), Job("age_out_items", 600, age_out)]
    if knowledge:
        jobs.append(Job("expire_candidates", 600, expire))
    return jobs


def job_app(
    worker: Worker,
    report: Callable[[], tuple[bool, dict[str, Any]]],
    *,
    close: Callable[[], Awaitable[None]] | None = None,
    measure: Callable[[], list[Sample]] = list,
) -> FastAPI:
    """Run the jobs and serve their health, with the service's own (healthy, details) report."""
    tasks: list[asyncio.Task[None]] = []

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(worker.run())
        tasks.append(task)
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            if close is not None:
                await close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/healthz")
    def health() -> dict[str, Any]:
        if not tasks or tasks[0].done():
            raise HTTPException(status_code=503, detail="Worker jobs are not running")
        try:
            healthy, details = report()
        except psycopg.Error:
            raise HTTPException(status_code=503, detail="Worker database unavailable") from None
        overdue = worker.overdue()
        failing = overdue or any(state.failures for state in worker.states.values())
        sections: dict[str, dict[str, Any]] = {"jobs": {}}
        for name, state in worker.states.items():
            sections.setdefault(worker.sections[name], {})[name] = {
                "failures": state.failures,
                "last_success": state.last_success,
                "overdue": name in overdue,
            }
        return {
            "status": "degraded" if failing or not healthy else "ok",
            **details,
            **sections,
        }

    @app.get("/metrics")
    def metrics() -> PlainTextResponse:
        try:
            samples = measure()
        except psycopg.Error:
            raise HTTPException(status_code=503, detail="Worker database unavailable") from None
        return exposition([*samples, *worker.samples()])

    return app


def create_app(
    worker: Worker, queue: ExtractionQueue, ingest: IngestReader, *, mode: Mode = "disabled"
) -> FastAPI:
    dispatch = {"disabled": "disabled", "simulator": "simulated", "local": "local"}[mode]
    event = f"extraction_dispatch_{dispatch}"
    log_event(logger, logging.WARNING, event)

    def report() -> tuple[bool, dict[str, Any]]:
        return True, {"extraction": {"dispatch": dispatch, "pending": queue.pending()}}

    def measure() -> list[Sample]:
        backlog = queue.backlog()
        messages = sum(row.messages for row in backlog)
        failed = [row for row in backlog if row.failed]
        return [
            Sample("extraction_queue_messages", messages),
            Sample("extraction_failed_messages", sum(row.failed for row in failed)),
            Sample("extraction_segments", len(backlog) - len(failed), {"state": "queued"}),
            Sample("extraction_segments", len(failed), {"state": "failed"}),
        ]

    return job_app(worker, report, close=ingest.aclose, measure=measure)


def enabled(name: str) -> bool:
    value = os.environ.get(name, "true")
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return value == "true"


def local_model() -> str:
    name = os.environ.get("RELANCE_LOCAL_MODEL", "")
    if not name:
        raise ValueError("Set RELANCE_LOCAL_MODEL to the name of the model to use")
    return name


def extraction_job(
    url: str, ingest: IngestReader, *, mode: Mode, crm: bool, knowledge: bool, calls: int
) -> Job:
    # Imported here, so a worker with extraction disabled loads no code that can run a model.
    from relance.extraction.dispatch import local, simulated

    # The key opens the owner's corrections. Message text comes from ingest already decrypted.
    protector = FieldProtector.from_file(Path(os.environ["RELANCE_FIELD_KEY_FILE"]))
    if mode == "local":
        extractor = local(
            url, ingest, protector, local_model(), crm=crm, knowledge=knowledge, calls=calls
        )
    else:
        extractor = simulated(url, ingest, protector, crm=crm, knowledge=knowledge, calls=calls)
    # A pass that stored something runs again at once, until no conversation has work left.
    return Job("extract", 10, extractor.run, batch=1)


def draft_job(url: str, ingest: IngestReader, *, mode: Mode, calls: int) -> Job:
    # As above: only a worker that extracts.
    from relance.extraction import suggestions
    from relance.extraction.drafts import Drafter, local, simulated

    writer: Drafter = (
        local(url, ingest, local_model(), calls=calls)
        if mode == "local"
        else simulated(url, ingest, calls=calls)
    )
    suggester = (
        suggestions.local(url, ingest, local_model(), calls=calls)
        if mode == "local"
        else suggestions.simulated(url, ingest, calls=calls)
    )

    async def write(now: datetime) -> int:
        # Replies about items, then messages to people. A failure of one is retried with both.
        return await writer.run(now) + await suggester.run()

    return Job("write_drafts", 5, write)


def from_env() -> FastAPI:
    url = os.environ["DATABASE_URL"]
    ingest = IngestReader(
        os.environ["RELANCE_INGEST_ORIGIN"],
        Path(os.environ["RELANCE_INGEST_READ_TOKEN_FILE"]).read_text().strip(),
    )
    crm, knowledge = enabled("RELANCE_CRM_ENABLED"), enabled("RELANCE_KNOWLEDGE_ENABLED")
    calls = daily_calls()
    # With both consumers off nothing would use a result, so the work is kept.
    mode = extraction_mode()
    extract = mode != "disabled" and (crm or knowledge)
    # Drafts and suggestions are written only with the CRM on.
    writes = extract and crm
    jobs = build_jobs(
        url, ingest, crm=crm, knowledge=knowledge, keep_days=retention_days(), writes=writes
    )
    if extract:
        jobs.append(
            extraction_job(url, ingest, mode=mode, crm=crm, knowledge=knowledge, calls=calls)
        )
        if writes:
            jobs.append(draft_job(url, ingest, mode=mode, calls=calls))
    return create_app(
        Worker(jobs), ExtractionQueue(url), ingest, mode=mode if extract else "disabled"
    )
