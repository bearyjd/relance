import secrets
from contextlib import suppress
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import psycopg
import pytest

from relance.db.fields import FieldProtector
from relance.web import search as search_module
from relance.web.search import SearchStore, SearchTimedOut, SearchUnavailable, _excerpt, normalize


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
    connection = MagicMock()
    monkeypatch.setattr(
        search_module._SearchConnection, "connect", lambda *args, **kwargs: connection
    )
    search = SearchStore("", protector)
    eligible = MagicMock()
    eligible.fetchone.return_value = {"id": scope}
    denied = MagicMock()
    denied.fetchone.return_value = None
    derived = MagicMock()
    derived.fetchall.return_value = []
    monkeypatch.setattr(search_module, "_remaining", lambda *_: None)
    connection.execute.side_effect = [derived] * 7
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
    resolved.fetchmany.side_effect = [[{"id": message}], []]
    connection.transaction.side_effect = lambda: suppress(psycopg.Rollback)
    visible = MagicMock()
    visible.fetchall.return_value = [{"id": scope, "title": "Synthetic scope"}]
    selected = MagicMock()
    selected.fetchall.return_value = [row]
    connection.execute.side_effect = [
        eligible,
        derived,
        derived,
        derived,
        eligible,
        selected,
        visible,
        derived,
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


def test_busy_search_returns_before_opening_a_database_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    search = SearchStore("", FieldProtector(secrets.token_bytes(32)))
    unexpected = MagicMock(side_effect=AssertionError("Undesired connection"))
    monkeypatch.setattr(search_module._SearchConnection, "connect", unexpected)
    for _ in range(search_module.MAX_CONCURRENT_SEARCHES):
        assert search._slots.acquire(blocking=False)
    with pytest.raises(SearchTimedOut):
        search.render("synthetic", None, lambda results, _: results)
    unexpected.assert_not_called()


@pytest.mark.parametrize("error", [psycopg.errors.QueryCanceled, psycopg.OperationalError])
def test_failed_connection_returns_the_search_slot(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    search = SearchStore("", FieldProtector(secrets.token_bytes(32)))
    connect = MagicMock(side_effect=error)
    monkeypatch.setattr(search_module._SearchConnection, "connect", connect)
    for _ in range(search_module.MAX_CONCURRENT_SEARCHES + 1):
        with pytest.raises(SearchTimedOut):
            search.render("synthetic", None, lambda results, _: results)
    assert connect.call_count == search_module.MAX_CONCURRENT_SEARCHES + 1


def test_search_bounds_named_database_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    from subprocess import CompletedProcess, TimeoutExpired
    from time import monotonic

    resolution = MagicMock(return_value=CompletedProcess([], 0, b"192.0.2.10 STREAM postgres\n"))
    monkeypatch.setattr(search_module, "run", resolution)
    dsn = search_module._numeric_dsn("host=postgres dbname=relance", monotonic() + 4)
    assert "host=postgres" in dsn and "hostaddr=192.0.2.10" in dsn
    assert resolution.call_args.kwargs["timeout"] == 1
    resolution.side_effect = TimeoutExpired([], 1)
    with pytest.raises(SearchTimedOut):
        search_module._numeric_dsn("host=postgres dbname=relance", monotonic() + 4)
