from datetime import UTC, datetime

import pytest

from relance.extraction.queue import MAX_PAGE, ExtractionQueue, IngestEvent


def test_invalid_page_fails_before_database_access() -> None:
    event = IngestEvent(3, "message.created", None, None, datetime(2026, 2, 3, tzinfo=UTC))
    queue = ExtractionQueue("unused")
    with pytest.raises(ValueError, match="Invalid ingest event page"):
        queue.consume(-1, [])
    with pytest.raises(ValueError, match="Invalid ingest event page"):
        queue.consume(0, [event] * (MAX_PAGE + 1))
    with pytest.raises(ValueError, match="sequence must advance"):
        queue.consume(0, [event, event])
    with pytest.raises(ValueError, match="sequence must advance"):
        queue.consume(event.seq, [event])
