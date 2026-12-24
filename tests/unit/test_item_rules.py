"""Which collected events reach the item rules, and with what."""

from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import psycopg
import pytest

from relance.extraction.queue import ExtractionQueue, IngestEvent

SCOPE, MESSAGE = uuid4(), uuid4()
NOTE = ("SELECT crm.raise_voice_note(%s)", (MESSAGE,))
FLAG = ("SELECT crm.flag_done_reactions(%s, %s::uuid[])", (SCOPE, [MESSAGE]))


@pytest.mark.parametrize(
    "event,crm,called",
    [
        ("message.created", True, [NOTE]),
        ("message.created", False, []),
        ("message.reacted", True, [FLAG]),
        ("message.reacted", False, []),
        ("message.edited", True, []),
        ("message.expired", True, []),
    ],
)
def test_only_the_crm_setting_lets_an_event_reach_its_rule(
    monkeypatch: pytest.MonkeyPatch, event: str, crm: bool, called: list[object]
) -> None:
    connect = MagicMock()
    execute = connect.return_value.__enter__.return_value.execute
    execute.return_value.fetchone.side_effect = [(0, 0), None]
    monkeypatch.setattr(psycopg, "connect", connect)
    page = [IngestEvent(1, event, SCOPE, MESSAGE, datetime(2026, 2, 3, tzinfo=UTC))]
    assert ExtractionQueue("unused", crm=crm).consume(0, page)
    calls = [call.args for call in execute.call_args_list]
    assert [call for call in calls if "SELECT crm." in call[0]] == called
    # A reaction is no text, so it never becomes extraction work.
    queued = any("INSERT INTO core.extraction_pending" in call[0] for call in calls)
    assert queued == (event in {"message.created", "message.edited"})
