import secrets
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi.testclient import TestClient

from relance.crm.corrections import CorrectionStore
from relance.crm.items import Action, InvalidTransition, ItemNotFound, ItemStore
from relance.ingest.store import IngestStore
from relance.web.auth import InactiveSession, Sessions
from relance.web.browser import SESSION, create_app
from relance.web.item_views import ItemViews


def test_item_navigation_escapes_text_and_mutations_require_live_owner_session() -> None:
    ingest = MagicMock(spec=IngestStore)
    items = MagicMock(spec=ItemStore)
    corrections = MagicMock(spec=CorrectionStore)
    views = MagicMock(spec=ItemViews)
    sessions = MagicMock(spec=Sessions)
    txn = MagicMock()
    conversation, message = uuid4(), uuid4()
    token = secrets.token_urlsafe(32)
    csrf = "fixture-csrf"
    shown_at = datetime(2026, 2, 3, tzinfo=UTC)
    version = shown_at.isoformat()
    evidence = "0" * 64
    sessions.active.side_effect = lambda value: value == token
    sessions.csrf.return_value = csrf
    sessions.authorized_write.side_effect = lambda token, write: write(txn)
    views.list_rows.return_value = [
        {
            "ref": 1,
            "kind": "ask",
            "status": "open",
            "updated_at": shown_at,
            "source_revision": evidence,
            "summary": "<synthetic item>",
            "confidence": 0.9,
            "title": "Fixture",
            "conversation_id": conversation,
            "source_ids": [message],
        }
    ]
    ingest.configured_conversations.return_value = [
        {"id": conversation, "enabled": True, "title": "Fixture"}
    ]
    ingest.messages.return_value = [
        {"from_me": False, "sent_at": datetime.now(UTC), "text": "<synthetic source>"}
    ]
    app = create_app(
        ingest,
        sessions,
        MagicMock(),
        ["relance.example.test"],
        item_views=views,
        items=items,
        corrections=corrections,
    )
    with TestClient(app, base_url="https://relance.example.test", follow_redirects=False) as client:
        action_url = f"/items/{conversation}/1"
        source_url = f"/conversations/{conversation}/messages/{message}"
        assert client.get("/items").headers["location"] == "/login"
        assert client.get(source_url).status_code == 303
        assert (
            client.post(
                action_url,
                data={"version": version, "evidence": evidence, "action": "done", "csrf": csrf},
            ).status_code
            == 401
        )
        client.cookies.set(SESSION, token, domain="relance.example.test")
        response = client.get("/items?view=waiting-on-me")
        assert response.status_code == 200
        assert "&lt;synthetic item&gt;" in response.text
        assert "<synthetic item>" not in response.text
        assert source_url in response.text and "90% confidence" in response.text
        views.list_rows.assert_called_once_with("waiting-on-me")
        assert client.get("/items?view=unknown").status_code == 404
        assert "&lt;synthetic source&gt;" in client.get(source_url).text
        ingest.messages.assert_called_once_with(conversation, 1, only=message)
        ingest.messages.return_value = []
        assert client.get(source_url).status_code == 404
        assert (
            client.post(
                action_url,
                data={"version": version, "evidence": evidence, "action": "done", "csrf": "wrong"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                action_url,
                data={
                    "version": version,
                    "evidence": evidence,
                    "action": "auto_done",
                    "csrf": csrf,
                },
            ).status_code
            == 422
        )
        items.apply_owner_action.assert_not_called()
        corrections.record.assert_not_called()
        completed = client.post(
            action_url,
            data={"version": version, "evidence": evidence, "action": "done", "csrf": csrf},
        )
        assert completed.status_code == 303 and completed.headers["location"] == "/items"
        items.apply_owner_action.assert_called_once_with(
            conversation,
            1,
            Action.DONE,
            until=None,
            transaction=txn,
            expected_updated_at=shown_at,
            expected_sources=evidence,
        )
        corrections.record.assert_called_once_with(
            txn, conversation, 1, "done", "Completed by the owner"
        )
        views.list_rows.return_value[0]["maybe_done"] = False
        assert 'value="still_open"' not in client.get("/items").text
        views.list_rows.return_value[0]["maybe_done"] = True
        page = client.get("/items").text
        assert "Maybe done" in page and 'value="still_open"' in page
        keep = {"version": version, "evidence": evidence, "action": "still_open", "csrf": csrf}
        assert client.post(action_url, data=keep).status_code == 303
        items.keep_open.assert_called_once_with(
            conversation,
            1,
            transaction=txn,
            expected_updated_at=shown_at,
            expected_sources=evidence,
        )
        # It is not a correction, and no other action was taken.
        items.apply_owner_action.assert_called_once()
        corrections.record.assert_called_once()
        items.keep_open.side_effect = InvalidTransition
        assert client.post(action_url, data=keep).status_code == 409
        items.apply_owner_action.side_effect = ItemNotFound
        assert (
            client.post(
                action_url,
                data={"version": version, "evidence": evidence, "action": "undo", "csrf": csrf},
            ).status_code
            == 404
        )
        items.apply_owner_action.side_effect = InvalidTransition
        assert (
            client.post(
                action_url,
                data={"version": version, "evidence": evidence, "action": "undo", "csrf": csrf},
            ).status_code
            == 409
        )
        sessions.authorized_write.side_effect = InactiveSession
        assert (
            client.post(
                action_url,
                data={"version": version, "evidence": evidence, "action": "undo", "csrf": csrf},
            ).status_code
            == 401
        )


def test_a_deep_link_shows_one_item_to_the_signed_in_owner() -> None:
    views, sessions = MagicMock(spec=ItemViews), MagicMock(spec=Sessions)
    token, conversation = secrets.token_urlsafe(32), uuid4()
    sessions.active.side_effect = lambda value: value == token
    sessions.csrf.return_value = "fixture-csrf"
    row = {
        "ref": 12,
        "kind": "ask",
        "status": "done",
        "updated_at": datetime(2026, 2, 3, tzinfo=UTC),
        "source_revision": "0" * 64,
        "summary": "<synthetic item>",
        "confidence": 0.9,
        "title": "Fixture",
        "conversation_id": conversation,
        "source_ids": [],
    }
    views.find.side_effect = lambda ref: [row] if ref == 12 else []
    app = create_app(
        MagicMock(spec=IngestStore),
        sessions,
        MagicMock(),
        ["relance.example.test"],
        item_views=views,
    )
    with TestClient(app, base_url="https://relance.example.test", follow_redirects=False) as client:
        assert client.get("/i/12").headers["location"] == "/login"
        views.find.assert_not_called()
        client.cookies.set(SESSION, token, domain="relance.example.test")
        page = client.get("/i/12")
        assert page.status_code == 200 and "Item 12" in page.text
        assert "&lt;synthetic item&gt;" in page.text and "<synthetic item>" not in page.text
        assert f'action="/items/{conversation}/12"' in page.text
        assert client.get("/i/13").status_code == 404
        assert client.get(f"/i/{2**63}").status_code == 422
        assert client.get("/i/0").status_code == 422
