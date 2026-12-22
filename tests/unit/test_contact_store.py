from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from relance.web.contacts import Contacts, ContactUnavailable


def result(*, row: object = None, rows: list[dict[str, object]] | None = None) -> MagicMock:
    response = MagicMock()
    response.fetchone.return_value = row
    response.fetchall.return_value = [] if rows is None else rows
    return response


def test_scoped_contact_store_returns_only_records_available_to_the_page() -> None:
    contact, conversation = uuid4(), uuid4()
    connection = MagicMock()
    view = Contacts()
    connection.execute.side_effect = [result(), result()]
    with pytest.raises(ContactUnavailable):
        view.render(connection, contact, lambda page: page)

    connection.reset_mock()
    scope = {"id": conversation, "title": "Fixture conversation", "channel": "signal"}
    owner = {"display_name": "Synthetic contact", "vip": False}
    notes: list[dict[str, object]] = [{"subject": "Synthetic note", "body": "Private fixture"}]
    items: list[dict[str, object]] = [{"summary": "Synthetic item"}]
    connection.execute.side_effect = [
        result(),
        result(rows=[scope]),
        result(row=owner),
        result(rows=notes),
        result(rows=items),
    ]
    page = view.render(connection, contact, lambda page: page)
    assert page.contact == owner
    assert page.conversations == [scope]
    assert page.notes == notes
    assert page.items == items
    assert connection.execute.call_args.args[1] == (contact, [conversation])


def test_contact_changes_recheck_visibility_and_queue_only_vault_delivery() -> None:
    connection = MagicMock()
    view = Contacts()
    contact, conversation = uuid4(), uuid4()
    connection.execute.side_effect = [result(row={"updated": False})]
    with pytest.raises(ContactUnavailable):
        view.set_vip(connection, contact, True)
    connection.execute.assert_called_once()
    connection.reset_mock()
    with pytest.raises(ValueError):
        view.note(connection, contact, conversation, "", "Synthetic")
    connection.execute.assert_not_called()

    connection.execute.side_effect = [result(row={"recorded": True})]
    view.note(connection, contact, conversation, " Synthetic ", " Fixture text ")
    assert connection.execute.call_args.args == (
        "SELECT knowledge.web_add_contact_note(%s, %s, %s, %s) AS recorded",
        (contact, conversation, "Synthetic", "Fixture text"),
    )


def test_item_link_rechecks_the_current_contact_and_has_bounded_refs() -> None:
    connection = MagicMock()
    contact = uuid4()
    view = Contacts()
    for ref in (0, 2**63):
        with pytest.raises(ContactUnavailable):
            view.contact_for_item(connection, ref)
    connection.execute.assert_not_called()

    connection.execute.side_effect = [result()]
    with pytest.raises(ContactUnavailable):
        view.contact_for_item(connection, 42)

    connection.execute.side_effect = [result(row={"contact_id": contact}), result(), result()]
    with pytest.raises(ContactUnavailable):
        view.contact_for_item(connection, 42)

    present = result(row={"visible": True})
    connection.execute.side_effect = [result(row={"contact_id": contact}), result(), present]
    assert view.contact_for_item(connection, 42) == contact


def test_contact_index_locks_then_renders_the_current_rows() -> None:
    connection = MagicMock()
    active, disabled = uuid4(), uuid4()
    view = Contacts()
    rows = [{"id": active, "display_name": "Synthetic visible", "vip": False}]
    connection.execute.side_effect = [
        result(rows=[{"id": active}, {"id": disabled}]),
        result(),
        result(rows=rows),
    ]
    assert view.render_index(connection, lambda received: received) == rows
    assert connection.execute.call_args_list[1].args[1] == ([active, disabled],)
