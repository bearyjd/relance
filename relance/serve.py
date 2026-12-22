"""Serve one application with structured logging installed before any of its code runs."""

import logging
import sys

import uvicorn

from relance.logs import configure, log_event

logger = logging.getLogger("relance.serve")


def main(service: str, application: str, host: str) -> None:
    configure(service)
    log_event(logger, logging.INFO, "service_started")
    uvicorn.run(
        application,
        factory=True,
        lifespan="on",
        host=host,
        port=8000,
        # A spawned worker would not run configure(), so WEB_CONCURRENCY must not apply.
        workers=1,
        log_config=None,
        access_log=False,
        server_header=False,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3])
