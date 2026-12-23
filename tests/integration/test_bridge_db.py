"""The Matrix bridge adapter on PostgreSQL, with the grants the ingest and web roles really get."""

import asyncio
import hashlib
import logging
import os
import secrets
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import psycopg
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest import matrix
from relance.ingest.matrix import MatrixReader, sync_once
from relance.ingest.matrix_store import BATCH, MatrixStore
from relance.ingest.store import IngestStore
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from scripts.matrix_simulator import BOT, DANA, ORIGIN, OWNER_USER, ROBIN, Homeserver

OWNER = UUID("00000000-0000-4000-8000-000000000001")
HOST = "relance.example.test"
ROLES = {"relance_web": "relance_bridge_web", "relance_ingest": "relance_bridge_ingest"}
ROOM = "!enabled:example.test"
OTHER = "!private:example.test"


class Deployment:
    def __init__(self, url: str) -> None:
        self.url = url
        self.protector = FieldProtector(secrets.token_bytes(32))
        self.server = Homeserver()
        urls = {}
        with psycopg.connect(url) as admin:
            for role, login in ROLES.items():
                password = secrets.token_hex(16)
                admin.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(login), sql.Literal(password)
                    )
                )
                urls[role] = make_conninfo(url, user=login, password=password)
            for grant in GRANTS:
                named = [role for role in ROLES if role in grant]
                if named and "compose_deployment" not in grant:
                    for role, login in ROLES.items():
                        grant = grant.replace(role, login)
                    admin.execute(grant.encode())
        self.store = MatrixStore(urls["relance_ingest"], self.protector, OWNER, {OWNER_USER}, {BOT})
        self.web = IngestStore(urls["relance_web"], self.protector, OWNER)
        self.sessions = Sessions(
            urls["relance_web"], PasswordHasher().hash(secrets.token_urlsafe(32))
        )
        self.token = self.sessions.create()

    def client(self, *, bridge: bool) -> TestClient:
        app = create_app(
            self.web,
            self.sessions,
            AsyncMock(**{"list_conversations.return_value": []}),
            [HOST],
            protector=self.protector,
            bridge=bridge,
        )
        client = TestClient(app, base_url=f"https://{HOST}", follow_redirects=False)
        client.cookies.set(SESSION, self.token)
        return client

    def form(self, **values: str) -> dict[str, str]:
        return {"csrf": self.sessions.csrf(self.token), **values}

    def enable(self, room: str = ROOM) -> UUID:
        response = self.client(bridge=True).post(
            "/settings/bridge",
            data=self.form(room=room, title="Bridged chat", kind="group", knowledge="no"),
        )
        assert response.status_code == 303, response.text
        return self.one("SELECT id FROM ingest.conversations WHERE external_id = %s", room)

    def read(self) -> None:
        async def run() -> None:
            reader = MatrixReader(ORIGIN, "fixture-token", transport=self.server.transport)
            try:
                await sync_once(reader, self.store)
            finally:
                await reader.close()

        asyncio.run(run())

    def rows(self, query: str, *values: object) -> list[tuple[object, ...]]:
        with psycopg.connect(self.url) as admin:
            return admin.execute(query.encode(), values).fetchall()

    def one(self, query: str, *values: object) -> UUID:
        return self.rows(query, *values)[0][0]  # type: ignore[return-value]

    def texts(self, conversation: UUID) -> list[str | None]:
        return [row["text"] for row in self.store.messages(conversation, 1000) or []]

    def events(self) -> list[object]:
        return [row[0] for row in self.rows("SELECT type FROM ingest.events ORDER BY seq")]


@pytest.fixture
def deployment() -> Iterator[Deployment]:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    try:
        yield Deployment(url)
    finally:
        with psycopg.connect(url) as cleanup:
            cleanup.execute(
                "TRUNCATE ingest.conversations, ingest.contacts, ingest.events, "
                "core.web_sessions CASCADE"
            )
            cleanup.execute("UPDATE ingest.bridge_cursor SET since = NULL")
            for login in ROLES.values():
                cleanup.execute(f"DROP OWNED BY {login}".encode())
                cleanup.execute(f"DROP ROLE {login}".encode())


def now_ms() -> int:
    return int((datetime.now(UTC) + timedelta(seconds=5)).timestamp() * 1000)


def test_only_enabled_rooms_are_stored_and_nothing_is_said_about_others(
    deployment: Deployment, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    server, now = deployment.server, now_ms()
    conversation = deployment.enable()
    server.names["@whatsapp_stranger:example.test"] = "canary stranger"
    server.message(OTHER, "@whatsapp_stranger:example.test", "canary body", now)
    server.message(ROOM, DANA, "written before enabling", now - 3_600_000)
    first = server.message(ROOM, DANA, "Could you bring the notes?", now)
    server.message(ROOM, OWNER_USER, "yes", now + 1, **{"m.mentions": {"user_ids": [DANA]}})
    server.message(ROOM, DANA, "same millisecond", now + 2)
    server.message(ROOM, DANA, "same millisecond too", now + 2)
    server.message(
        ROOM,
        ROBIN,
        "> <@whatsapp_dana:example.test> Could you bring the notes?\n\nI have them",
        now + 3,
        **{"m.relates_to": {"m.in_reply_to": {"event_id": first}}},
    )
    server.message(ROOM, DANA, "a notice from the bridge", now + 4, msgtype="m.notice")
    deployment.read()

    texts = deployment.texts(conversation)
    assert texts[:2] + texts[-1:] == ["Could you bring the notes?", "yes", "I have them"]
    assert {*texts[2:-1]} == {"same millisecond", "same millisecond too"}
    assert deployment.events() == ["message.created"] * 5
    assert deployment.rows("SELECT count(*) FROM ingest.conversations") == [(1,)]
    assert deployment.rows("SELECT display_name FROM ingest.contacts ORDER BY 1") == [
        ("Dana Example",),
        ("Robin Example",),
    ]
    stored = deployment.rows(
        "SELECT channel, from_me, quote_ts_ms, mentions_me FROM ingest.messages "
        "ORDER BY sent_ts_ms, dedupe_ordinal"
    )
    assert {row[0] for row in stored} == {"whatsapp"}
    assert [row[1] for row in stored] == [False, True, False, False, False]
    assert stored[-1][2] == now
    identities = deployment.rows("SELECT kind, value FROM ingest.identities")
    assert {kind for kind, _ in identities} == {"wa_jid"}
    assert "whatsapp_" not in str(identities)
    assert "canary" not in caplog.text and OTHER not in caplog.text
    assert not any("stranger" in path for _, path, _ in server.requests)

    # Reading the same events again, as after a lost cursor, changes nothing.
    with psycopg.connect(deployment.url) as admin:
        admin.execute("UPDATE ingest.bridge_cursor SET since = NULL")
    deployment.read()
    assert deployment.events() == ["message.created"] * 5


def test_edits_and_redactions(deployment: Deployment) -> None:
    server, now = deployment.server, now_ms()
    conversation = deployment.enable()
    first = server.message(ROOM, DANA, "first draft", now)
    server.message(
        ROOM, ROBIN, "a reply", now + 1, **{"m.relates_to": {"m.in_reply_to": {"event_id": first}}}
    )
    third = server.message(ROOM, DANA, "third", now + 2)
    deployment.read()
    server.edit(ROOM, DANA, first, "second draft", now + 10)
    server.edit(ROOM, ROBIN, first, "written by someone else", now + 11)
    deployment.read()
    server.edit(ROOM, DANA, first, "older edit", now + 5)
    deployment.read()
    assert deployment.texts(conversation) == ["second draft", "a reply", "third"]
    assert deployment.events() == ["message.created"] * 3 + ["message.edited"]

    server.redact(ROOM, first, now + 20)
    third_edit = server.edit(ROOM, DANA, third, "third, changed", now + 21)
    server.redact(ROOM, third_edit, now + 22)
    server.redact(ROOM, "$later", now + 23)
    server.message(ROOM, DANA, "redacted before it arrived", now + 24)
    server.events[-1][2]["event_id"] = "$later"
    deployment.read()
    server.edit(ROOM, DANA, first, "after the deletion", now + 30)
    deployment.read()

    assert deployment.texts(conversation) == [None, "a reply", None]
    assert deployment.events()[4:] == [
        "message.erased",
        "message.quote_erased",
        "message.edited",
        "message.erased",
    ]
    assert deployment.rows(
        "SELECT count(*) FROM ingest.messages WHERE erased_reason = 'remote' AND body_enc IS NULL"
    ) == [(2,)]
    assert deployment.rows(
        "SELECT count(*) FROM ingest.messages WHERE quote_ts_ms IS NOT NULL"
    ) == [(0,)]
    # Both a reply whose target was erased and one whose target is unknown keep only a mark.
    unknown = {"m.relates_to": {"m.in_reply_to": {"event_id": "$unknown"}}}
    server.message(ROOM, ROBIN, "a reply to something else", now + 31, **unknown)
    deployment.read()
    assert deployment.rows(
        "SELECT quote_lost FROM ingest.messages WHERE body_enc IS NOT NULL ORDER BY sent_ts_ms"
    ) == [(True,), (True,)]


def test_a_disabled_room_takes_deletions_and_nothing_else(deployment: Deployment) -> None:
    server, now = deployment.server, now_ms()
    conversation = deployment.enable()
    kept = server.message(ROOM, DANA, "kept", now)
    removed = server.message(ROOM, DANA, "removed", now + 1)
    deployment.read()
    assert (
        deployment.client(bridge=True)
        .post(f"/settings/{conversation}/disable", data=deployment.form())
        .status_code
        == 303
    )

    server.message(ROOM, DANA, "while disabled", now + 2)
    server.edit(ROOM, DANA, kept, "edited while disabled", now + 3)
    server.redact(ROOM, removed, now + 4)
    server.redact(ROOM, "$unknown", now + 5)
    deployment.read()
    assert deployment.events() == ["message.created"] * 2 + ["message.erased"]
    assert deployment.rows("SELECT count(*) FROM ingest.messages") == [(2,)]
    assert deployment.rows(
        "SELECT count(*) FROM ingest.bridge_events WHERE event_id = '$unknown'"
    ) == [(0,)]

    deployment.enable()
    deployment.read()
    assert deployment.texts(conversation) == ["kept", None]


def test_a_gap_in_a_busy_room_is_filled_including_deletions(deployment: Deployment) -> None:
    server, now = deployment.server, now_ms()
    server.timeline_limit = server.page_size = 2
    conversation = deployment.enable()
    first = server.message(ROOM, DANA, "line 0", now)
    deployment.read()
    server.redact(ROOM, first, now + 1)
    for index in range(1, 8):
        server.message(ROOM, DANA, f"line {index}", now + 1 + index)
    deployment.read()
    assert deployment.texts(conversation) == [None] + [f"line {index}" for index in range(1, 8)]


def blocked_behind(url: str, work: Callable[[], object]) -> Future[object]:
    """Start `work` and wait until PostgreSQL has it waiting on a lock."""
    pool = ThreadPoolExecutor(max_workers=1)
    running = pool.submit(work)
    pool.shutdown(wait=False)
    with psycopg.connect(url, autocommit=True) as admin:
        for _ in range(400):
            if admin.execute("SELECT 1 FROM pg_locks WHERE NOT granted").fetchone():
                return running
            time.sleep(0.01)
    raise AssertionError("nothing waited for a lock")


@pytest.mark.parametrize("writer", ["signal", "disable"])
def test_a_long_catch_up_lets_other_writers_in(
    writer: str, deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, now = deployment.server, now_ms()
    conversation = deployment.enable()
    total = 4 * BATCH
    for index in range(total):
        server.message(ROOM, DANA, f"line {index}", now + index)
    sender = "00000000-0000-4000-8000-000000000002"
    signal = deployment.web.enable(sender, "direct", "Signal chat")
    envelope = {
        "sourceUuid": sender,
        "timestamp": now,
        "dataMessage": {"timestamp": now, "message": "meanwhile"},
    }
    works: dict[str, Callable[[], object]] = {
        "signal": lambda: deployment.store.ingest(envelope),
        "disable": lambda: deployment.web.disable(conversation),
    }
    started: list[Future[object]] = []
    add = deployment.store._add

    def add_then_compete(*args: Any) -> None:
        add(*args)
        if not started:  # the catch-up now holds both locks
            started.append(blocked_behind(deployment.url, works[writer]))

    monkeypatch.setattr(deployment.store, "_add", add_then_compete)
    deployment.read()
    assert started[0].result(timeout=10)

    order = [
        row[0] for row in deployment.rows("SELECT conversation_id FROM ingest.events ORDER BY seq")
    ]
    if writer == "signal":
        # It got in after the first batch, not after the whole catch-up.
        assert order.index(signal) == BATCH and len(order) == total + 1
    else:
        assert order == [conversation] * BATCH  # nothing was stored once it was disabled


def test_web_route_and_export_import(deployment: Deployment) -> None:
    off, on = deployment.client(bridge=False), deployment.client(bridge=True)
    fields = {"room": ROOM, "title": "Bridged chat", "kind": "direct", "knowledge": "no"}
    assert off.post("/settings/bridge", data=deployment.form(**fields)).status_code == 404
    assert "bridge" not in off.get("/settings").text.lower()
    assert "untested against the live service" in on.get("/settings").text
    assert (
        on.post(
            "/settings/bridge", data=deployment.form(**(fields | {"room": "not a room"}))
        ).status_code
        == 422
    )
    assert on.post("/settings/bridge", data=fields | {"csrf": "wrong"}).status_code == 403

    conversation = deployment.enable()
    page = off.get("/settings").text
    assert "Bridged room, untested against the live service. The bridge adapter is off" in page
    assert f"/conversations/{conversation}/import" not in page
    assert on.get(f"/conversations/{conversation}/import").status_code == 404


def test_a_disappearing_message_is_kept_and_a_real_deletion_is_not(
    deployment: Deployment,
) -> None:
    server, now = deployment.server, now_ms()
    conversation = deployment.enable()
    timed = server.message(ROOM, DANA, "timed", now)
    forged = server.message(ROOM, DANA, "forged", now + 1)
    deployment.read()
    server.redact(ROOM, timed, now + 2, sender=BOT, reason="Message disappeared")
    server.redact(ROOM, forged, now + 3, reason="Message disappeared")
    deployment.read()
    assert deployment.texts(conversation) == ["timed", None]
    # Delete for everyone still reaches a message whose timer had already run out.
    server.redact(ROOM, timed, now + 4)
    deployment.read()
    assert deployment.texts(conversation) == [None, None]


def test_a_deletion_behind_the_message_limit_still_erases(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(matrix, "MAX_PAGES", 2)
    server, now = deployment.server, now_ms()
    server.timeline_limit = server.page_size = 2
    conversation = deployment.enable()
    first = server.message(ROOM, DANA, "deleted later", now)
    deployment.read()
    server.redact(ROOM, first, now + 1)
    for index in range(8):
        server.message(ROOM, DANA, f"line {index}", now + 2 + index)
    deployment.read()
    assert deployment.texts(conversation) == [None] + [f"line {index}" for index in range(2, 8)]


def test_a_bridge_user_is_not_recoverable_from_the_stored_identity(
    deployment: Deployment,
) -> None:
    user = "@whatsapp_12025550147:example.test"
    deployment.enable()
    deployment.server.message(ROOM, user, "hello", now_ms())
    deployment.read()
    [(value,)] = deployment.rows("SELECT value FROM ingest.identities WHERE kind = 'wa_jid'")
    assert value == deployment.protector.digest("bridge_user", user)
    assert value != hashlib.sha256(user.encode()).hexdigest()
