import secrets
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import psycopg
import pytest

from relance.db.fields import FieldProtector
from relance.web import search as search_module
from relance.web.search import SearchStore, SearchUnavailable, _excerpt, normalize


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
    monkeypatch.setattr(search_module, "_remaining", lambda *_: None)
    connection.execute.side_effect = [derived] * 6
    assert search.render("synthetic", None, lambda result, _: result).messages == []
    connection.cursor.assert_not_called()
    connection.execute.side_effect = [denied]
    with pytest.raises(SearchUnavailable):
        search.render("synthetic", scope, lambda result, _: result)
    connection.cursor.assert_not_called()

    resolved = connection.cursor.return_value.__enter__.return_value
    now = datetime(2026, 2, 3, tzinfo=UTC)
    row = {
        "id": message,
        "sent_at": now,
        "body_enc": protector.protect("message", message, "Synthetic result text"),
        "key_version": protector.key_version,
    }
    resolved.fetchmany.side_effect = [[row], []]
    visible = MagicMock()
    visible.fetchall.return_value = [{"id": scope, "title": "Synthetic scope"}]
    selected = MagicMock()
    selected.fetchall.return_value = [row]
    connection.execute.side_effect = [
        eligible,
        derived,
        derived,
        visible,
        visible,
        derived,
        derived,
        selected,
    ]
    matches = search.render("SYNTHETIC RESULT", scope, lambda result, _: result)
    assert matches.messages == [{"id": message, "sent_at": now, "excerpt": "Synthetic result text"}]
    assert resolved.execute.call_args.args[1][0] == scope
    assert not matches.scan_limited


def test_excerpt_position_accounts_for_unicode_case_folding() -> None:
    excerpt = _excerpt("ß" * 900 + " Focus", "FOCUS")
    assert excerpt is not None and excerpt.endswith("Focus")
