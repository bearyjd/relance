"""The audit entry of each owner action, and the page that lists them."""

import re
import secrets
from datetime import datetime
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from relance.db import audit
from relance.ingest.store import IngestStore
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.contacts import Contacts, ContactUnavailable

HOST = "relance.example.test"
ROOM = "!example:matrix.example"


def entries(connection: MagicMock) -> list[tuple[str, UUID | None, dict[str, Any]]]:
    return [
        (call.args[1][0], call.args[1][1], call.args[1][2].obj)
        for call in connection.execute.call_args_list
        if "core.append_audit" in call.args[0]
    ]


def test_each_consent_change_is_recorded_on_the_connection_that_makes_it() -> None:
    store = IngestStore("postgresql://unused", MagicMock(), uuid4())
    scope = uuid4()
    connection = MagicMock()
    connection.execute.return_value.fetchone.return_value = {"id": scope}
    store.enable(str(uuid4()), "direct", "Example", knowledge=True, transaction=connection)
    created = store.create_whatsapp("group", "Example", knowledge=False, transaction=connection)
    assert store.enable_whatsapp(scope, knowledge=True, transaction=connection)
    store.enable_bridged(ROOM, "direct", "Example", knowledge=False, transaction=connection)
    assert store.set_knowledge(scope, False, transaction=connection)
    assert store.disable(scope, transaction=connection)
    assert entries(connection) == [
        ("conversation.enabled", scope, {"knowledge": True}),
        ("conversation.enabled", created, {"knowledge": False}),
        ("conversation.enabled", scope, {"knowledge": True}),
        ("conversation.enabled", scope, {"knowledge": False}),
        ("conversation.knowledge_set", scope, {"knowledge": False}),
        ("conversation.disabled", scope, {}),
    ]


def test_a_change_that_found_nothing_is_not_recorded() -> None:
    store = IngestStore("postgresql://unused", MagicMock(), uuid4())
    connection = MagicMock()
    connection.execute.return_value.fetchone.return_value = None
    assert not store.enable_whatsapp(uuid4(), knowledge=True, transaction=connection)
    assert not store.set_knowledge(uuid4(), True, transaction=connection)
    assert not store.disable(uuid4(), transaction=connection)
    for enable, key in ((store.enable, str(uuid4())), (store.enable_bridged, ROOM)):
        with pytest.raises(ValueError):
            enable(key, "direct", "Example", knowledge=True, transaction=connection)
    with pytest.raises(ContactUnavailable):
        Contacts().set_vip(connection, uuid4(), True)
    assert entries(connection) == []


def test_vip_is_recorded_as_a_flag() -> None:
    connection, contact = MagicMock(), uuid4()
    Contacts().set_vip(connection, contact, False)
    assert entries(connection) == [("contact.vip_set", contact, {"vip": False})]


def test_a_session_and_its_entry_share_one_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = MagicMock()
    monkeypatch.setattr("relance.web.auth.psycopg.connect", connect)
    connection = connect.return_value.__enter__.return_value
    sessions = Sessions("postgresql://unused", PasswordHasher().hash(secrets.token_urlsafe(24)))
    token = sessions.create(known_device=True)
    connect.assert_called_once()
    assert "core.web_sessions" in connection.execute.call_args_list[0].args[0]
    sessions.record_failure(known_device=False)
    assert entries(connection) == [
        ("login.succeeded", None, {"known_browser": True}),
        ("login.failed", None, {"known_browser": False}),
    ]
    assert token not in repr(connection.execute.call_args_list)


def test_only_a_checked_password_is_recorded_as_a_failure() -> None:
    sessions = MagicMock(spec=Sessions)
    sessions.active.return_value = False
    sessions.password_matches.return_value = False
    sessions.device_token.return_value = "fixture-device"
    sessions.take_attempt.side_effect = [True, False]
    app = create_app(MagicMock(spec=IngestStore), sessions, MagicMock(), [HOST])
    with TestClient(app, base_url=f"https://{HOST}") as client:
        for status in (401, 429):
            challenge = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text)
            assert challenge is not None
            form = {"csrf": challenge[1], "password": "wrong"}
            assert client.post("/login", data=form).status_code == status
            sessions.record_failure.assert_called_once_with(known_device=False)
    sessions.create.assert_not_called()


def entry(number: int, action: str, object_id: UUID | None = None, **detail: int) -> dict[str, Any]:
    return {
        "id": number,
        "at": datetime(2026, 3, 4, 12, 0),
        "action": action,
        "object_type": None if object_id is None else action.partition(".")[0],
        "object_id": object_id,
        "detail": detail,
    }


def test_the_page_needs_a_session_and_pages_by_entry() -> None:
    sessions = MagicMock(spec=Sessions)
    sessions.csrf.return_value = "fixture-csrf"
    connection, scope = MagicMock(), uuid4()
    sessions.authorized_read.side_effect = lambda _token, read: read(connection)
    app = create_app(MagicMock(spec=IngestStore), sessions, MagicMock(), [HOST])
    with TestClient(app, base_url=f"https://{HOST}", follow_redirects=False) as client:
        sessions.active.return_value = False
        assert client.get("/audit").headers["location"] == "/login"
        connection.execute.assert_not_called()
        sessions.active.return_value = True
        client.cookies.set(SESSION, "fixture")
        found = connection.execute.return_value.fetchall
        found.return_value = []
        assert "No entries." in client.get("/audit").text
        found.return_value = [
            entry(300, "conversation.imported", scope, added=4, skipped=0),
            entry(299, "command.snooze"),
            entry(298, "login.failed", known_browser=False),
            *(entry(n, "login.succeeded") for n in range(297, 199, -1)),
        ]
        page = client.get("/audit?before=301").text
        assert connection.execute.call_args.args[1] == {"before": 301, "limit": audit.SHOWN + 1}
        assert f'href="/conversations/{scope}"' in page and "Added: 4, Skipped: 0" in page
        assert "Command: snooze" in page and "Known browser: no" in page
        assert "04 Mar 2026, 12:00:00 UTC" in page
        assert page.count("<li>") == audit.SHOWN and 'href="/audit?before=201"' in page
        for bad in ("0", "x", str(2**63)):
            assert client.get(f"/audit?before={bad}").status_code == 422
