import secrets
from datetime import date
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi.testclient import TestClient

from relance.crm.people import FIELDS, Person, Profile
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
        [Person(contact, "<synthetic fixture>")]
    )
    contacts.today.return_value = date(2026, 3, 1)
    fixture_page = ContactPage(
        {"id": contact, "display_name": "<synthetic contact>", "vip": True},
        [{"id": conversation, "title": "Fixture conversation"}],
        [{"subject": "<synthetic note>", "body": "Synthetic"}],
        profile=Profile(company="<synthetic company>", tags=("alpha",)),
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
        assert "&lt;synthetic company&gt;" in web.get(scope).text
        profile = dict.fromkeys(FIELDS, "") | {"csrf": "fixture-csrf", "company": "Example Co"}
        profile |= {"tier": "1", "cadence_days": "30", "tags": "a, A, b"}
        assert web.post(f"{scope}/profile", data={**profile, "tier": "4"}).status_code == 422
        contacts.save_profile.assert_not_called()
        assert web.post(f"{scope}/profile", data=profile).headers["location"] == scope
        contacts.save_profile.assert_called_once_with(
            txn,
            contact,
            Profile(tier=1, company="Example Co", tags=("a", "b"), cadence_days=30),
        )
        assert web.get("/contacts?show=nonsense").status_code == 422
        assert web.get("/contacts/reach-out").status_code == 200
        contacts.render.side_effect = ContactUnavailable
        assert web.get(scope).status_code == 404
        contacts.note.side_effect = ContactUnavailable
        assert web.post(f"{scope}/notes", data=note).status_code == 404
