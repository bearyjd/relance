import secrets
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import psycopg
import pytest

from relance.db.fields import FieldProtector
from relance.web.search import SearchStore, SearchUnavailable, normalize


def test_search_validates_the_term_without_echoing_private_text() -> None:
    assert normalize("  fixture \t input ") == "fixture input"
    for term in (" x ", "x" * 161, "synthetic\x00marker"):
        with pytest.raises(ValueError, match="2–160") as failure:
            normalize(term)
        assert term not in str(failure.value)


def test_search_only_opens_message_stream_for_an_enabled_explicit_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope, message = uuid4(), uuid4()
    protector = FieldProtector(secrets.token_bytes(32))
    manager = MagicMock()
    connection = manager.__enter__.return_value
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: manager)
    search = SearchStore("unused", protector)
    eligible = MagicMock()
    eligible.fetchone.return_value = {"id": scope}
    denied = MagicMock()
    denied.fetchone.return_value = None
    derived = MagicMock()
    derived.fetchall.return_value = []
    connection.execute.side_effect = [MagicMock(), derived, derived]
    assert search.find("synthetic").messages == []
    connection.cursor.assert_not_called()
    connection.execute.side_effect = [denied]
    with pytest.raises(SearchUnavailable):
        search.find("synthetic", scope)
    connection.cursor.assert_not_called()

    resolved = connection.cursor.return_value.__enter__.return_value
    now = datetime(2026, 2, 3, tzinfo=UTC)
    resolved.__iter__.return_value = iter(
        [
            {
                "id": message,
                "sent_at": now,
                "body_enc": protector.protect("message", message, "Synthetic result text"),
                "key_version": protector.key_version,
            }
        ]
    )
    connection.execute.side_effect = [eligible, derived, derived]
    matches = search.find("SYNTHETIC RESULT", scope)
    assert matches.messages == [{"id": message, "sent_at": now, "excerpt": "Synthetic result text"}]
    assert resolved.execute.call_args.args[1][0] == scope
    assert not matches.scan_limited
