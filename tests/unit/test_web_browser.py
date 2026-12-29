import asyncio
import re
import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
import psycopg
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from relance.ingest.store import IngestStore
from relance.web.auth import InactiveSession, Sessions, main
from relance.web.browser import LOGIN_CSRF, SESSION, GatewayDiscovery, create_app


def form_token(source: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', source)
    assert match is not None
    return match[1]


def test_host_sessions_and_csrf_on_every_browser_mutation() -> None:
    store = MagicMock(spec=IngestStore)
    sessions = MagicMock(spec=Sessions)
    discovery = MagicMock()
    visible = str(uuid4())
    active_token = secrets.token_urlsafe(32)
    transaction = MagicMock()
    sessions.authorized_write.side_effect = lambda token, operation: operation(transaction)
    sessions.active.side_effect = lambda token: token == active_token
    fixture = secrets.token_urlsafe(20)
    sessions.password_matches.side_effect = lambda password: password == fixture
    sessions.create.return_value = active_token
    sessions.csrf.return_value = "fixture-csrf"
    sessions.device_token.return_value = "fixture-device"
    discovery.list_conversations = AsyncMock(
        return_value=[
            {"id": visible, "type": "direct", "name": "<untrusted contact>"},
        ]
    )
    store.configured_conversations.return_value = []
    app = create_app(store, sessions, discovery, ["relance.example.test"])
    with TestClient(app, base_url="https://relance.example.test", follow_redirects=False) as client:
        assert client.get("/", headers={"Host": "unexpected.example.test"}).status_code == 400
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/").headers["location"] == "/login"
        assert client.get("/settings").status_code == 303
        assert client.post("/settings/enable", data={"csrf": "missing"}).status_code == 401
        assert client.post("/logout", data={"csrf": "missing"}).status_code == 401
        page = client.get("/login")
        assert LOGIN_CSRF in page.headers["set-cookie"]
        assert (
            client.post("/login", data={"password": fixture, "csrf": "broken"}).status_code == 403
        )
        bad = client.post("/login", data={"password": "wrong", "csrf": form_token(page.text)})
        assert bad.status_code == 401
        valid = client.post("/login", data={"password": fixture, "csrf": form_token(bad.text)})
        assert valid.headers["location"] == "/"
        cookie = next(
            value for value in valid.headers.get_list("set-cookie") if value.startswith(SESSION)
        )
        assert all(clause in cookie for clause in ("Secure", "HttpOnly", "SameSite=lax", "Path=/"))
        assert client.get("/login").headers["location"] == "/"

        page = client.get("/settings")
        assert "&lt;untrusted contact&gt;" in page.text and "<untrusted contact>" not in page.text
        assert page.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert not store.enable.called
        params = {"csrf": "broken", "id": visible, "kind": "direct", "knowledge": "no"}
        assert client.post("/settings/enable", data=params).status_code == 403
        assert (
            client.post(
                "/settings/enable", data={**params, "csrf": "fixture-csrf", "id": "unknown"}
            ).status_code
            == 404
        )
        enabled = client.post("/settings/enable", data={**params, "csrf": "fixture-csrf"})
        assert enabled.status_code == 303
        store.enable.assert_called_once_with(
            visible, "direct", "<untrusted contact>", knowledge=False, transaction=transaction
        )

        address = uuid4()
        store.configured_conversations.return_value = [
            {
                "id": address,
                "external_id": visible,
                "type": "direct",
                "title": "<untrusted contact>",
                "enabled": True,
                "knowledge_enabled": False,
            }
        ]
        store.messages.return_value = [
            {
                "from_me": True,
                "sent_at": datetime.now(UTC),
                "text": "<untrusted message>",
                "expires_in_seconds": 30,
            }
        ]
        assert "untrusted contact" in client.get("/").text
        history = client.get(f"/conversations/{address}")
        assert "&lt;untrusted message&gt;" in history.text
        assert "Disappearing · 30 s" in history.text
        assert client.get(f"/conversations/{uuid4()}").status_code == 404
        assert (
            client.post(f"/settings/{address}/disable", data={"csrf": "broken"}).status_code == 403
        )
        assert (
            client.post(f"/settings/{address}/disable", data={"csrf": "fixture-csrf"}).status_code
            == 303
        )
        assert client.post("/logout", data={"csrf": "broken"}).status_code == 403
        assert (
            client.post(
                f"/settings/{address}/knowledge",
                data={
                    "knowledge": "yes",
                    "csrf": "broken",
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/settings/{address}/knowledge",
                data={
                    "knowledge": "yes",
                    "csrf": "fixture-csrf",
                },
            ).status_code
            == 303
        )
        store.set_knowledge.assert_called_once_with(address, True, transaction=transaction)
        sessions.authorized_write.side_effect = InactiveSession
        assert (
            client.post(f"/settings/{address}/disable", data={"csrf": "fixture-csrf"}).status_code
            == 401
        )
        store.disable.assert_called_once_with(address, transaction=transaction)
        result = client.post("/logout", data={"csrf": "fixture-csrf"})
        assert result.headers["location"] == "/login"
        sessions.revoke.assert_called_once_with(active_token)
        assert client.get("/settings").status_code == 303


def test_login_form_rejects_unsupported_and_excessive_bodies() -> None:
    app = create_app(
        MagicMock(spec=IngestStore),
        MagicMock(spec=Sessions),
        MagicMock(),
        ["relance.example.test"],
    )
    with TestClient(app, base_url="https://relance.example.test", follow_redirects=False) as client:
        assert client.post("/login", json={"password": "ignored"}).status_code == 415
        response = client.post(
            "/login",
            content=b"a" * 8193,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert response.status_code == 413
        assert client.post("/login", data={"password": "too few fields"}).status_code == 422


def test_password_hash_verification_and_rotation() -> None:
    url = "postgresql:///synthetic_test"
    hasher = PasswordHasher()
    first = Sessions(url, hasher.hash("example fixture"))
    second = Sessions(url, hasher.hash("rotated fixture"))
    assert first.password_matches("example fixture")
    assert not first.password_matches("rotated fixture")
    assert second.csrf("fixture-session") != first.csrf("fixture-session")
    assert not first.active("too short")


def test_gateway_failure_and_storage_failure_are_generic() -> None:
    store = MagicMock(spec=IngestStore)
    store.configured_conversations.return_value = []
    sessions = MagicMock(spec=Sessions)
    sessions.active.return_value = True
    discovery = AsyncMock(spec=GatewayDiscovery)
    discovery.list_conversations.side_effect = httpx2.ConnectError("synthetic private diagnostic")
    app = create_app(store, sessions, discovery, ["relance.example.test"])
    with TestClient(app, base_url="https://relance.example.test") as client:
        assert "Signal is unavailable" in client.get("/settings").text
        store.configured_conversations.side_effect = psycopg.Error("synthetic private diagnostic")
        response = client.get("/settings")
        assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
        assert "diagnostic" not in response.text


def test_repeated_bad_passwords_are_rate_limited() -> None:
    sessions = MagicMock(spec=Sessions)
    sessions.active.return_value = False
    sessions.password_matches.return_value = False
    sessions.device_token.return_value = "fixture-device"
    sessions.take_attempt.side_effect = [True] * 5 + [False]
    app = create_app(MagicMock(spec=IngestStore), sessions, MagicMock(), ["relance.example.test"])
    with TestClient(app, base_url="https://relance.example.test") as client:
        response = client.get("/login")
        for _ in range(5):
            response = client.post(
                "/login", data={"csrf": form_token(response.text), "password": "fixture"}
            )
            assert response.status_code == 401
        assert (
            client.post(
                "/login",
                data={"csrf": form_token(response.text), "password": "fixture"},
            ).status_code
            == 429
        )
        assert sessions.password_matches.call_count == 5


def test_session_store_never_binds_the_browser_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = MagicMock()
    connect = MagicMock(return_value=connection)
    monkeypatch.setattr("relance.web.auth.psycopg.connect", connect)
    db = connection.__enter__.return_value
    db.execute.return_value.fetchone.return_value = (1,)
    sessions = Sessions(
        "postgresql:///synthetic_test", PasswordHasher().hash(secrets.token_urlsafe(24))
    )
    token = sessions.create()
    assert sessions.active(token)
    sessions.revoke(token)
    for call in db.execute.call_args_list:
        assert token not in repr(call.args)
    assert len(token) == 43
    assert sessions.ready()
    write = MagicMock(return_value="stored")
    assert sessions.authorized_write(token, write) == "stored"
    write.assert_called_once_with(db)
    db.execute.return_value.fetchone.return_value = None
    with pytest.raises(InactiveSession):
        sessions.authorized_write(token, write)
    db.execute.side_effect = psycopg.Error("fixture database unavailable")
    assert not sessions.ready()


def test_discovery_uses_only_display_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        response: object = [
            {"id": "example", "type": "direct", "name": "Example", "notes": "unused"},
            {"id": 404, "type": "group", "name": "Invalid"},
        ]

        def mock(request: httpx2.Request) -> httpx2.Response:
            assert request.url.path == "/conversations"
            return httpx2.Response(200, json=response)

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(mock), base_url="http://gateway")
        monkeypatch.setattr("relance.web.browser.httpx2.AsyncClient", lambda **kwargs: client)
        discovery = GatewayDiscovery("http://gateway", secrets.token_urlsafe(32))
        assert await discovery.list_conversations() == [
            {"id": "example", "type": "direct", "name": "Example"},
        ]

    asyncio.run(run())


def test_password_cli_creates_private_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "owner-verifier"
    password = secrets.token_urlsafe(24)
    monkeypatch.setattr(sys, "argv", ["relance.web.auth", str(target)])
    monkeypatch.setattr("relance.web.auth.getpass.getpass", lambda prompt: password)
    main()
    assert target.stat().st_mode & 0o777 == 0o600
    assert Sessions("postgresql:///synthetic_test", target.read_text().strip()).password_matches(
        password
    )


def test_a_second_sign_in_tab_does_not_spoil_the_first() -> None:
    sessions = MagicMock(spec=Sessions)
    sessions.active.return_value = False
    app = create_app(MagicMock(spec=IngestStore), sessions, MagicMock(), ["relance.example.test"])
    with TestClient(app, base_url="https://relance.example.test") as client:
        first = form_token(client.get("/login").text)
        assert form_token(client.get("/login").text) == first
        client.cookies.clear()
        assert form_token(client.get("/login").text) != first


def test_settings_sorts_and_searches_a_long_contact_list() -> None:
    store = MagicMock(spec=IngestStore)
    store.configured_conversations.return_value = []
    sessions = MagicMock(spec=Sessions)
    sessions.active.return_value = True
    sessions.csrf.return_value = "fixture-csrf"
    discovery = MagicMock()
    names = ["", "zed", "Bea", "ana", *(f"contact {number:03d}" for number in range(150))]
    discovery.list_conversations = AsyncMock(
        return_value=[{"id": str(uuid4()), "type": "direct", "name": name} for name in names]
    )
    app = create_app(store, sessions, discovery, ["relance.example.test"])
    with TestClient(app, base_url="https://relance.example.test") as client:
        client.cookies.set("__Host-relance_session", "fixture-session")
        page = client.get("/settings").text
        assert page.index("<div>ana") < page.index("<div>Bea") < page.index("<div>contact 000")
        assert "Showing 100 of 154" in page and "<div>zed" not in page
        found = client.get("/settings", params={"q": " ZE "}).text
        assert "<div>zed" in found and "<div>ana" not in found
        assert "No conversation has that" in client.get("/settings", params={"q": "nobody"}).text
