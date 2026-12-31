"""One JSON object per log line, holding only values that cannot carry message data.

A formatted message or an exception text can quote a row, a URL or a whole envelope, so neither
is ever written. A line holds a known event name, a few fields whose values are checked, and for
an exception its class and the line of our code that raised it.
"""

import json
import logging
import sys
import threading
import traceback
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType

PACKAGE = Path(__file__).parent
SERVICES = frozenset(
    {
        "web",
        "ingest",
        "gateway",
        "worker",
        "relay",
        "vault",
        "initialize",
        "migrate",
        "backup",
        "restore",
    }
)
SOURCES = frozenset({"relance", "uvicorn", "asyncio", "httpx2", "psycopg", "alembic", "py"})
JOBS = frozenset(
    {
        "collect",
        "extract",
        "wake_items",
        "age_out_items",
        "expire_candidates",
        "expire_bodies",
        "deliver_vault",
        "advance_purges",
        "prune_drafts",
        "write_drafts",
    }
)
EVENTS = frozenset(
    {
        "acknowledgement_not_confirmed",
        "bridge_failed",
        "bridge_history_cut_short",
        "bridge_read_failed",
        "command_failed",
        "draft_delivery_failed",
        "draft_failed",
        "draft_not_confirmed",
        "extraction_dispatch_disabled",
        "extraction_dispatch_local",
        "extraction_dispatch_simulated",
        "extraction_output_at_limit",
        "extraction_segment_failed",
        "extraction_urgency_unread",
        "follow_ups_failed",
        "gateway_stream_interrupted",
        "highlight_not_confirmed",
        "highlight_not_sent",
        "highlight_ping_failed",
        "highlight_ping_not_requested",
        "highlights_scheduler_failed",
        "ingest_record_rejected",
        "label_recheck_failed",
        "link_alert_failed",
        "model_calls_used_up",
        "ntfy_publish_failed",
        "restart_alert_failed",
        "self_message_dropped",
        "self_message_waiting",
        "self_stream_interrupted",
        "service_started",
        "signal_owner_unverified",
        "signal_message_unreadable",
        "signal_stream_ended",
        "storage_unavailable",
        "unhandled_error",
        "vault_delivery_failed",
        "worker_job_failed",
        "worker_removal_unconfirmed",
    }
)
NUMBERS = ("delay_seconds", "delivery")

logger = logging.getLogger(__name__)


def log_event(logger: logging.Logger, level: int, event: str, **fields: object) -> None:
    """Log a named event. Pass an exception as `error=type(error)`, never the error itself."""
    shown = [value.__name__ if isinstance(value, type) else value for value in fields.values()]
    logger.log(
        level,
        " ".join([event, *(f"{name}=%s" for name in fields)]),
        *shown,
        extra={"event": event, "fields": fields},
        stacklevel=2,
    )


def _raised_at(trace: TracebackType | None) -> str | None:
    """Name the deepest line of this package in a traceback: code, never data."""
    found = None
    for frame, line in traceback.walk_tb(trace):
        path = Path(frame.f_code.co_filename)
        if path.is_relative_to(PACKAGE):
            found = f"{path.relative_to(PACKAGE).as_posix()}:{line}"
    return found


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self._service = service if service in SERVICES else "other"

    def format(self, record: logging.LogRecord) -> str:
        source = record.name.split(".", 1)[0]
        ours = source == "relance"
        event = record.__dict__.get("event") if ours else None
        line: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "service": self._service,
            "logger": record.name if source in SOURCES else "other",
            "event": event if isinstance(event, str) and event in EVENTS else "external_log",
        }
        fields = record.__dict__.get("fields") if ours else None
        if isinstance(fields, dict):
            error = fields.get("error")
            if isinstance(error, type) and issubclass(error, BaseException):
                line["error"] = error.__name__
            job = fields.get("job")
            if isinstance(job, str) and job in JOBS:
                line["job"] = job
            for name in NUMBERS:
                if type(fields.get(name)) in (int, float):
                    line[name] = fields[name]
        if record.exc_info and record.exc_info[0] is not None:
            line["error"] = record.exc_info[0].__name__
            if (at := _raised_at(record.exc_info[2])) is not None:
                line["at"] = at
        return json.dumps(line, allow_nan=False)


def _unhandled(
    kind: type[BaseException], value: BaseException | None, trace: TracebackType | None
) -> None:
    logger.critical(
        "unhandled_error",
        # Only the class and the traceback are read; some classes need arguments to build.
        exc_info=(kind, value or BaseException(), trace),
        extra={"event": "unhandled_error"},
    )


def configure(service: str) -> None:
    """Send every log record, warning and unhandled exception through the formatter."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter(service))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    logging.getLogger("relance").setLevel(logging.INFO)
    logging.raiseExceptions = False  # A handler failure would print the record's arguments.
    logging.captureWarnings(True)
    sys.excepthook = _unhandled
    threading.excepthook = lambda args: _unhandled(
        args.exc_type, args.exc_value, args.exc_traceback
    )
    # The default prints the object that failed, whose representation can hold anything.
    sys.unraisablehook = lambda args: _unhandled(args.exc_type, args.exc_value, args.exc_traceback)
