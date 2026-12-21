"""Content-free link alerts, with at most one attempt per incident."""

import logging
from urllib.parse import urlsplit

import httpx2

logger = logging.getLogger(__name__)
ALERT = "Relance: check Signal link"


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
        try:
            async with httpx2.AsyncClient(timeout=3, trust_env=False) as client:
                response = await client.post(self._endpoint, content=ALERT.encode())
                response.raise_for_status()
        except httpx2.HTTPError:
            logger.warning("Signal link alert delivery failed")
