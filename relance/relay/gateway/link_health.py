"""Content-free ntfy notices: link alerts and the optional highlight ping.

The topic URL is a secret, so it is never logged.
"""

import asyncio
import logging
from urllib.parse import urlsplit

import httpx2

logger = logging.getLogger(__name__)
ALERT = "Relance: check Signal link"
PING = "Relance: new highlight"
PUBLISH_WITHIN = 3.0
# The structured log writes the event, not the message.
FAILURES = {
    "Signal link alert delivery failed": "link_alert_failed",
    "Highlight ping delivery failed": "highlight_ping_failed",
}

# httpx2 logs every request URL at INFO.
for name in ("httpx2", "httpcore2"):
    logging.getLogger(name).setLevel(logging.WARNING)


async def publish(endpoint: str, text: str, failed: str) -> None:
    """Post a fixed text to the topic once. A failure is logged as `failed` and nothing else."""
    try:
        # The client's timeout is per read and write, so the whole attempt is bounded too.
        async with (
            asyncio.timeout(PUBLISH_WITHIN),
            httpx2.AsyncClient(timeout=PUBLISH_WITHIN, trust_env=False) as client,
        ):
            response = await client.post(endpoint, content=text.encode())
            response.raise_for_status()
    except Exception:  # Some errors are not HTTPError, and their text may hold the URL.
        event = FAILURES.get(failed, "ntfy_publish_failed")
        logger.warning(failed, extra={"event": event})


class LinkHealth:
    def __init__(self, silence_seconds: float, endpoint: str = "") -> None:
        if not 0 < silence_seconds <= 604800:
            raise ValueError("Invalid Signal silence interval")
        url = urlsplit(endpoint)
        if endpoint and (url.scheme != "https" or not url.hostname or url.username is not None):
            raise ValueError("Use an HTTPS ntfy topic URL")
        self.silence_seconds = silence_seconds
        self._endpoint = endpoint
        self._incident = False

    def received(self) -> None:
        self._incident = False

    async def unavailable(self) -> None:
        if not self._endpoint or self._incident:
            return
        self._incident = True
        await publish(self._endpoint, ALERT, "Signal link alert delivery failed")
