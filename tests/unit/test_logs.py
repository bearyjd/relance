"""Log lines carry known events and checked values, never messages or exception text."""

import io
import json
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import uvicorn

from relance import serve
from relance.db.fields import FieldProtector
from relance.logs import EVENTS, JsonFormatter, configure, log_event
from relance.relay.gateway.link_health import FAILURES

ROOT = Path(__file__).resolve().parents[2]
CANARY = "Zanzibar-canary +12025550142"
KEYS = {"time", "level", "service", "logger", "event", "error", "job", "at"} | {
    "delay_seconds",
    "delivery",
}


@pytest.fixture
def lines() -> Iterator[io.StringIO]:
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(JsonFormatter("worker"))
    root = logging.getLogger()
    root.addHandler(handler)
    level = root.level
    root.setLevel(logging.INFO)
    try:
        yield output
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


def parsed(output: str) -> list[dict[str, object]]:
    records = [json.loads(line) for line in output.splitlines()]
    for record in records:
        assert record.keys() <= KEYS
    return records


def test_only_known_events_and_checked_values_are_written(lines: io.StringIO) -> None:
    log = logging.getLogger("relance.fixture")
    log_event(
        log,
        logging.WARNING,
        "worker_job_failed",
        job="collect",
        error=ValueError,
        delay_seconds=5.0,
    )
    # A string is not a class, an unlisted job is not one of ours, and other fields are dropped.
    log_event(
        log,
        logging.WARNING,
        "worker_job_failed",
        job=CANARY,
        error=CANARY,
        delay_seconds=CANARY,
        delivery=True,
        body=CANARY,
    )
    log_event(log, logging.WARNING, CANARY)
    log.warning("Failed for %s", CANARY, extra={"body": CANARY})
    log.warning(CANARY)
    foreign = logging.getLogger("uvicorn.error")
    foreign.error(f"Traceback ... {CANARY}")
    foreign.error("x", extra={"event": "service_started", "fields": {"job": "collect"}})
    logging.getLogger(CANARY).error(CANARY)
    try:
        raise KeyError(CANARY)
    except KeyError:
        foreign.exception("Exception in ASGI application %s", CANARY)

    records = parsed(lines.getvalue())
    assert "Zanzibar" not in lines.getvalue() and "5550142" not in lines.getvalue()
    assert records[0]["event"] == "worker_job_failed"
    assert (records[0]["job"], records[0]["error"], records[0]["delay_seconds"]) == (
        "collect",
        "ValueError",
        5.0,
    )
    assert records[1].keys() == {"time", "level", "service", "logger", "event"}
    assert [record["event"] for record in records[2:8]] == ["external_log"] * 6
    assert "job" not in records[6]
    assert records[7]["logger"] == "other"
    assert records[8]["error"] == "KeyError" and records[8]["logger"] == "uvicorn.error"


def test_an_error_names_the_line_of_our_code(lines: io.StringIO) -> None:
    try:
        FieldProtector(b"short")
    except ValueError:
        logging.getLogger("relance.fixture").exception("unused")
    (record,) = parsed(lines.getvalue())
    assert str(record["at"]).startswith("db/fields.py:")


FACTORY = """
import asyncio, logging, sys, threading, warnings
from contextlib import asynccontextmanager
from fastapi import FastAPI

CANARY = %r

class Bad:
    def __del__(self):
        raise RuntimeError(CANARY)
    def __repr__(self):
        return CANARY

def broken():
    raise RuntimeError(CANARY)

@asynccontextmanager
async def failing(_):
    raise RuntimeError(CANARY)
    yield

def startup():
    return FastAPI(lifespan=failing)

def noisy():
    def raises():
        raise RuntimeError(CANARY)
    thread = threading.Thread(target=raises, name=CANARY)
    thread.start()
    thread.join()
    Bad()
    warnings.warn(CANARY)
    print_nothing = logging.getLogger("psycopg")
    print_nothing.warning("row %%s", CANARY)
    logging.getLogger("relance.fixture").info("%%s %%s", CANARY)  # A broken format.
    raise SystemExit(0)
"""


def served(tmp_path: Path, factory: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "canary_app.py").write_text(FACTORY % CANARY)
    return subprocess.run(
        [sys.executable, "-m", "relance.serve", "web", f"canary_app:{factory}", "127.0.0.1"],
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), str(tmp_path)])},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("factory", ["broken", "startup", "noisy"])
def test_a_served_process_writes_no_exception_text(tmp_path: Path, factory: str) -> None:
    result = served(tmp_path, factory)
    output = result.stdout + result.stderr
    assert "Zanzibar" not in output and "5550142" not in output
    records = parsed(result.stderr)
    assert records[0]["event"] == "service_started" and result.stdout == ""
    if factory == "broken":
        assert result.returncode != 0
        assert records[-1]["event"] == "unhandled_error" and records[-1]["error"] == "RuntimeError"
    elif factory == "startup":
        assert result.returncode != 0 and len(records) > 1
    else:
        # A thread, an object's finaliser, a warning and a library's record.
        assert [r["event"] for r in records].count("unhandled_error") == 2
        assert {"py.warnings", "psycopg"} <= {r["logger"] for r in records}


def test_a_worker_count_from_the_environment_starts_no_unfiltered_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    result = served(tmp_path, "noisy")
    assert "Zanzibar" not in result.stdout + result.stderr
    assert result.returncode == 0 and parsed(result.stderr)[0]["event"] == "service_started"


def test_configure_replaces_every_handler_and_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    root, ours = logging.getLogger(), logging.getLogger("relance")
    saved = (root.handlers[:], root.level, ours.level, logging.raiseExceptions)
    output = io.StringIO()
    monkeypatch.setattr(sys, "stderr", output)
    for module, name in ((sys, "excepthook"), (sys, "unraisablehook"), (threading, "excepthook")):
        monkeypatch.setattr(module, name, getattr(module, name))
    try:
        configure("not a service " + CANARY)
        sys.excepthook(ValueError, ValueError(CANARY), None)
        threading.excepthook(
            MagicMock(exc_type=OSError, exc_value=None, exc_traceback=None, thread=None)
        )
        sys.unraisablehook(MagicMock(exc_type=KeyError, exc_value=None, exc_traceback=None))
        assert logging.raiseExceptions is False and len(root.handlers) == 1
    finally:
        logging.captureWarnings(False)
        root.handlers[:], logging.raiseExceptions = saved[0], saved[3]
        root.setLevel(saved[1])
        ours.setLevel(saved[2])
    records = parsed(output.getvalue())
    assert [record["error"] for record in records] == ["ValueError", "OSError", "KeyError"]
    assert {record["service"] for record in records} == {"other"}
    assert "Zanzibar" not in output.getvalue()


def test_serve_binds_the_fixed_port_without_access_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    installed, run = MagicMock(), MagicMock()
    monkeypatch.setattr(serve, "configure", installed)
    monkeypatch.setattr(uvicorn, "run", run)
    serve.main("web", "relance.web.browser:from_env", "127.0.0.1")
    installed.assert_called_once_with("web")
    options = run.call_args.kwargs
    assert options["log_config"] is None and options["access_log"] is False
    assert (options["port"], options["factory"], options["lifespan"]) == (8000, True, "on")
    assert options["workers"] == 1


def test_every_publish_failure_has_an_event_of_its_own() -> None:
    assert set(FAILURES.values()) <= EVENTS
    assert len(set(FAILURES.values())) == len(FAILURES) == 3
