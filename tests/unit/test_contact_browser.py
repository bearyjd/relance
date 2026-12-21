import secrets
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi.testclient import TestClient

from relance.ingest.store import IngestStore
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.contacts import ContactPage, Contacts, ContactUnavailable


def test_contact_actions_use_owner_sessions_and_csrf() -> None:
    ingest = MagicMock(spec=IngestStore)
    sessions = MagicMock(spec=Sessions)
    contacts = MagicMock(spec=Contacts)
    txn = MagicMock()
    contact, conversation = uuid4(), uuid4()
    token = secrets.token_urlsafe(32)
    sessions.active.side_effect = lambda supplied: supplied == token
    sessions.csrf.return_value = "fixture-csrf"
    sessions.authorized_write.side_effect = lambda supplied, write: write(txn)
    sessions.authorized_read.side_effect = lambda supplied, read: read(txn)
    contacts.render_index.side_effect = lambda _tx, draw: draw(
        [{"id": contact, "display_name": "<synthetic fixture>", "vip": False}]
    )
    fixture_page = ContactPage(
        {"id": contact, "display_name": "<synthetic contact>", "vip": True},
        [{"id": conversation, "title": "Fixture conversation"}],
        [{"subject": "<synthetic note>", "body": "Synthetic"}],
    )
    contacts.render.side_effect = lambda _tx, contact, draw: draw(fixture_page)
    contacts.contact_for_item.return_value = contact
    app = create_app(ingest, sessions, MagicMock(), ["relance.example.test"], contacts=contacts)
    with TestClient(app, base_url="https://relance.example.test", follow_redirects=False) as web:
        scope = f"/contacts/{contact}"
        form = {"vip": "on", "csrf": "fixture-csrf"}
        note = {
            "subject": "Fixture",
            "body": "Private synthetic entry",
            "csrf": "fixture-csrf",
            "conversation": str(conversation),
        }
        assert web.get("/contacts").headers["location"] == "/login"
        assert web.get(scope).status_code == 303
        assert web.post(f"{scope}/vip", data=form).status_code == 401
        web.cookies.set(SESSION, token, domain="relance.example.test")
        assert "&lt;synthetic fixture&gt;" in web.get("/contacts").text
        assert "&lt;synthetic note&gt;" in web.get(scope).text
        assert "&lt;synthetic note&gt;" in web.get("/contacts/by-item/1").text
        contacts.contact_for_item.assert_called_once_with(txn, 1)
        assert web.post(f"{scope}/vip", data={**form, "csrf": "wrong"}).status_code == 403
        assert web.post(f"{scope}/vip", data={**form, "vip": "wrong"}).status_code == 422
        contacts.set_vip.assert_not_called()
        assert web.post(f"{scope}/vip", data=form).headers["location"] == scope
        contacts.set_vip.assert_called_once_with(txn, contact, True)
        assert web.post(f"{scope}/notes", data={**note, "csrf": "wrong"}).status_code == 403
        assert web.post(f"{scope}/notes", data=note).status_code == 303
        contacts.note.assert_called_once_with(
            txn, contact, conversation, "Fixture", "Private synthetic entry"
        )
        contacts.render.side_effect = ContactUnavailable
        assert web.get(scope).status_code == 404
        contacts.note.side_effect = ContactUnavailable
        assert web.post(f"{scope}/notes", data=note).status_code == 404
