from unittest.mock import MagicMock
from uuid import uuid4

import psycopg
import pytest

from relance.web.contacts import Contacts, ContactUnavailable


def result(*, row: object = None, rows: list[dict[str, object]] | None = None) -> MagicMock:
    response = MagicMock()
    response.fetchone.return_value = row
    response.fetchall.return_value = [] if rows is None else rows
    return response


def test_scoped_contact_store_returns_only_records_available_to_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contact, conversation = uuid4(), uuid4()
    manager = MagicMock()
    connection = manager.__enter__.return_value
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: manager)
    view = Contacts("unused")
    connection.execute.side_effect = [result()]
    with pytest.raises(ContactUnavailable):
        view.render(contact, lambda page: page)

    connection.reset_mock()
    scope = {"id": conversation, "title": "Fixture conversation"}
    owner = {"display_name": "Synthetic contact", "vip": False}
    notes: list[dict[str, object]] = [{"subject": "Synthetic note", "body": "Private fixture"}]
    items: list[dict[str, object]] = [{"summary": "Synthetic item"}]
    connection.execute.side_effect = [
        result(rows=[scope]),
        result(row=owner),
        result(rows=notes),
        result(rows=items),
    ]
    page = view.render(contact, lambda page: page)
    assert page.contact == owner
    assert page.conversations == [scope]
    assert page.notes == notes
    assert page.items == items
    assert connection.execute.call_args.args[1] == (contact, [conversation])


def test_contact_changes_recheck_visibility_and_queue_only_vault_delivery() -> None:
    connection = MagicMock()
    view = Contacts("unused")
    contact, conversation, note = uuid4(), uuid4(), uuid4()
    connection.execute.side_effect = [result()]
    with pytest.raises(ContactUnavailable):
        view.set_vip(connection, contact, True)
    connection.execute.assert_called_once()
    connection.reset_mock()
    with pytest.raises(ValueError):
        view.note(connection, contact, "", "Synthetic")
    connection.execute.assert_not_called()

    connection.execute.side_effect = [
        result(row={"id": conversation}),
        result(row={"id": note}),
        result(),
    ]
    view.note(connection, contact, " Synthetic ", " Fixture text ")
    assert connection.execute.call_args_list[1].args[1] == (contact, "Synthetic", "Fixture text")
    assert "vault" in connection.execute.call_args.args[0]
    assert connection.execute.call_args.args[1] == (note,)
