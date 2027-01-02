from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from psycopg import sql

from relance.web.contacts import Contacts, ContactUnavailable


def result(*, row: object = None, rows: list[dict[str, object]] | None = None) -> MagicMock:
    response = MagicMock()
    response.fetchone.return_value = row
    response.fetchall.return_value = [] if rows is None else rows
    return response


def database(contact: UUID, scope: dict[str, Any]) -> MagicMock:
    """Answer each query by what it reads."""
    identity, now = uuid4(), datetime(2026, 3, 1, 12, tzinfo=UTC)
    answers = {
        "SELECT ingest.web_lock_contacts": [],
        "FROM ingest.web_person_chats": [
            {"contact_id": contact, "conversation_id": scope["id"], "authored": True}
        ],
        "SELECT id, type FROM ingest.conversations": [scope],
        "SELECT id, title, channel, type": [scope],
        "SELECT contact.id, contact.display_name": [
            {"id": contact, "display_name": "Synthetic contact", "vip": False}
        ],
        "SELECT id, contact_id FROM ingest.identities": [{"id": identity, "contact_id": contact}],
        "SELECT id FROM ingest.identities": [{"id": identity}],
        "SELECT DISTINCT contact_id": [{"contact_id": contact}],
        "FROM crm.contact_profiles": [],
        "FROM crm.follow_people()": [],
        "FROM crm.follow_ups": [],
        "FROM crm.follow_snoozed(": [],
        "FROM ingest.merge_log": [],
        "FROM knowledge.notes": [
            {"subject": "Synthetic note", "body": "Private fixture", "conversation_id": None}
        ],
        "SELECT identity.contact_id, count(*)": [{"contact_id": contact, "open": 2}],
        "SELECT item.id, item.ref": [],
        "SELECT item.id AS item_id": [],
        "max(least(sent_at, stored_at, now())) AS last": [
            {
                "conversation_id": scope["id"],
                "author_identity_id": identity,
                "from_me": False,
                "last": now,
                "recent": 3,
            }
        ],
        "count(*) AS exchanges": [{"from_me": False, "exchanges": 1}],
    }

    def execute(query: str | sql.Composed, _values: object = None) -> MagicMock:
        text = query if isinstance(query, str) else query.as_string()
        (rows,) = [rows for part, rows in answers.items() if part in " ".join(text.split())]
        rows = [dict(row) for row in rows]
        return result(row=rows[0] if rows else None, rows=rows)

    connection = MagicMock()
    connection.execute.side_effect = execute
    return connection


def test_the_list_and_the_page_join_a_person_with_their_direct_chat() -> None:
    contact = uuid4()
    scope = {
        "id": uuid4(),
        "title": "Fixture",
        "channel": "signal",
        "type": "direct",
        "knowledge_enabled": False,
    }
    # Nothing to show and nothing kept: no page.
    unknown = MagicMock()
    unknown.execute.return_value = result()
    with pytest.raises(ContactUnavailable):
        Contacts().render(unknown, contact, lambda page: page)
    view = Contacts(clock=lambda: datetime(2026, 3, 2, tzinfo=UTC))
    (person,) = view.render_index(database(contact, scope), lambda rows: rows)
    assert (person.name, person.open_items, person.waiting) == ("Synthetic contact", 2, True)
    page = view.render(database(contact, scope), contact, lambda page: page)
    assert page.conversations == page.authored == [scope]
    assert page.notes == [{"subject": "Synthetic note", "body": "Private fixture", "channel": None}]
    assert (page.facts.recent, page.facts.theirs_started, page.facts.mine_started) == (3, 1, 0)
    assert page.messages == []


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
