"""P4-01 and P4-06: WhatsApp rows are marked everywhere and take the same commands.

Messages arrive through the real importer from a synthetic export. Commands run under the
deployed relay grants and answer through the gateway, whose fixture fails on anything but a send
to the owner's own chat. Pages render under the deployed web grants. All data is fictional.
"""

import os
import re
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from test_command_exec_db import (
    CLEAR,
    LATER,
    ORIGIN,
    OWNER,
    World,
    db,
    sent,
    signal_socket,
    world,
)

from relance.crm.items import ItemStore
from relance.db.fields import FieldProtector
from relance.deploy import GRANTS
from relance.ingest.store import IngestStore
from relance.ingest.whatsapp_export import Export, parse_export
from relance.ingest.whatsapp_import import import_export
from relance.knowledge.candidates import CandidateStore
from relance.relay.highlights import Composer, Rules
from relance.relay.service import TAG
from relance.relay.store import Candidate, Item, Snapshot
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.contacts import Contacts
from relance.web.item_views import ItemViews
from relance.web.knowledge_views import KnowledgeViews
from relance.web.label_file import LabelFile
from relance.web.labelling import Labelling
from relance.web.search import SearchStore

__all__ = ["sent", "signal_socket", "world"]  # Fixtures shared with the command tests.

HOST = "relance.example.test"
WEB_ROLE = "relance_channel_web_fixture"
EXPORT = """20/12/2025, 09:14 - Messages and calls are end-to-end encrypted.
20/12/2025, 09:15 - Dana Fictive: Synthetic body text
20/12/2025, 09:16 - Robin: yes
"""


def as_whatsapp(world: World, protector: FieldProtector, export: str = EXPORT) -> None:
    """Replace the Signal conversation with an imported WhatsApp one of the same name."""
    db(CLEAR)
    world.ingest = IngestStore(os.environ["DATABASE_URL"], protector, OWNER)
    parsed = parse_export(export.encode(), date_order="dmy")
    assert isinstance(parsed, Export)
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as connection:
        world.scope = world.ingest.create_whatsapp(
            "direct", "Dana Fictive", knowledge=True, transaction=connection
        )
        import_export(connection, protector, world.scope, parsed, digest="synthetic", owner="Robin")
    [(world.source,)] = db("SELECT id FROM ingest.messages WHERE NOT from_me")


def add_item(world: World, channel: str, summary: str = "Send the example draft") -> int:
    ref = world.item(summary)
    db("UPDATE crm.items SET channel = %s WHERE ref = %s", channel, ref)
    return ref


SCRIPT = (
    "open",
    "digest",
    "why {item}",
    "who dana fictive",
    "find example",
    "snooze {item} {later}",
    "done {item}",
    "done {item}",
    "snooze {item} {later}",
    "approve {first}",
    "approve {first}",
    "reject {second}",
    "done 999999",
    "approve 999999",
    "ignore dana fictive",
    "ignore dana fictive",
)


def run_script(
    world: World, sent: list[str], channel: str
) -> tuple[list[str], list[list[tuple[Any, ...]]]]:
    """Run every verb, and return the replies and the resulting state without identifiers."""
    # The two runs together send more commands than one rate window admits.
    db("UPDATE relay.command_rate SET attempts = '{}', told_at = NULL")
    # Numbers that cannot be mistaken for a count, so that they can be replaced by name.
    start = 7001 if channel == "signal" else 8001
    for table in ("crm.items", "knowledge.candidates"):
        db(f"ALTER TABLE {table} ALTER COLUMN ref RESTART WITH {start}")  # noqa: S608
        start += 100
    refs = {
        "item": add_item(world, channel),
        "first": world.candidate("Synthetic first subject"),
        "second": world.candidate("Synthetic second subject"),
        "later": LATER,
    }
    replies = []
    for command in SCRIPT:
        # Written after everything above, so that a typed number is never stale.
        time.sleep(0.01)
        sent.clear()
        world.say(command.format(**refs))
        [reply] = sent
        reply = re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "ID", reply)
        # `why` dates the source message, which the export places in the past.
        reply = re.sub(r"\d{1,2} [A-Z][a-z]{2} \d{4}, 82%", "DATE, 82%", reply)
        for name in ("item", "first", "second"):
            reply = reply.replace(str(refs[name]), name.upper())
        replies.append(reply)
    state = [
        db("SELECT status, resolution, snoozed_until FROM crm.items"),
        db("SELECT actor, event, from_status, to_status FROM crm.item_events ORDER BY id"),
        db("SELECT status FROM knowledge.candidates ORDER BY ref"),
        db("SELECT verb, outcome FROM relay.commands ORDER BY received_ts_ms"),
        db("SELECT ignored FROM crm.contact_prefs"),
    ]
    return replies, state


def test_whatsapp_commands_behave_like_signal_ones_and_are_marked(
    world: World, sent: list[str]
) -> None:
    signal_replies, signal_state = run_script(world, sent, "signal")
    as_whatsapp(world, FieldProtector(secrets.token_bytes(32)))
    replies, state = run_script(world, sent, "whatsapp")

    assert state == signal_state
    assert [reply.replace("[WA] ", "") for reply in replies] == signal_replies
    assert not any("[WA]" in reply for reply in signal_replies)
    by_command = list(zip(SCRIPT, replies, strict=True))
    marks = {
        "open": "ITEM [WA] Dana Fictive",
        "digest": "ITEM [WA] Dana Fictive: Send",
        "why {item}": "ask, [WA] Dana Fictive",
        "who dana fictive": "1 active item: [WA] ITEM",
        "find example": "ITEM [WA] Dana Fictive",
        "snooze {item} {later}": "ITEM [WA] Dana Fictive",
        "done {item}": "ITEM [WA] Dana Fictive",
        "approve {first}": "[WA] ",
        "reject {second}": "Rejected [WA] candidate SECOND.",
    }
    for command, mark in marks.items():
        assert any(mark in reply for name, reply in by_command if name == command), command
    assert [reply.removeprefix(TAG) for _, reply in by_command[7:11]] == [
        "[WA] Item ITEM is already done.",
        "[WA] Item ITEM is already done.",
        "Approved [WA] candidate FIRST.",
        "[WA] Candidate FIRST was already decided.",
    ]


def test_highlights_mark_whatsapp_items_and_candidates(world: World) -> None:
    as_whatsapp(world, FieldProtector(secrets.token_bytes(32)))
    item, candidate = add_item(world, "whatsapp"), world.candidate()
    with psycopg.connect(world.store._database_url, row_factory=dict_row) as connection:
        items = connection.execute("SELECT * FROM relay.open_items('-infinity', now())").fetchall()
        candidates = connection.execute("SELECT * FROM relay.pending_candidates(now())").fetchall()
    for row in [*items, *candidates]:
        row.pop("version")
    seen = Snapshot(
        tuple(Item(**row) for row in items), tuple(Candidate(**row) for row in candidates)
    )
    composer = Composer(Rules(ZoneInfo("UTC")), ORIGIN, 1700)
    now = datetime.now(UTC)
    for kind, line in (
        ("digest", f"{item}. [WA] Dana Fictive: Send the example draft"),
        ("candidates", f"{candidate}. [WA] Dana Fictive: Synthetic subject"),
    ):
        draft = composer.compose(kind, now, seen)  # type: ignore[arg-type]
        assert draft is not None and line in draft.text


def test_the_candidate_channel_is_told_only_under_consent(world: World) -> None:
    as_whatsapp(world, FieldProtector(secrets.token_bytes(32)))
    candidate = world.candidate()

    def told() -> object:
        with psycopg.connect(world.store._database_url) as connection:
            row = connection.execute(
                "SELECT knowledge.relay_candidate_channel(%s)", (candidate,)
            ).fetchone()
        assert row is not None
        return row[0]

    assert told() == "whatsapp"
    db("UPDATE ingest.conversations SET knowledge_enabled = false")
    assert told() is None


def test_every_web_view_marks_whatsapp_rows(world: World, tmp_path: Path) -> None:
    protector = FieldProtector(secrets.token_bytes(32))
    as_whatsapp(world, protector)
    item = add_item(world, "whatsapp")
    candidate = world.candidate("Example pending subject")
    world.candidate("Example saved subject")
    url = os.environ["DATABASE_URL"]
    password = secrets.token_hex(16)
    with psycopg.connect(url) as admin:
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(WEB_ROLE), sql.Literal(password)
            )
        )
        for grant in GRANTS:
            if "relance_web" in grant and "compose_deployment" not in grant:
                admin.execute(
                    grant.replace("relance_ingest, relance_web", WEB_ROLE)
                    .replace("relance_web", WEB_ROLE)
                    .encode()
                )
    try:
        web = make_conninfo(url, user=WEB_ROLE, password=password)
        store = IngestStore(web, protector, OWNER)
        sessions = Sessions(web, PasswordHasher().hash(secrets.token_urlsafe(32)))
        token = sessions.create()
        app = create_app(
            store,
            sessions,
            AsyncMock(list_conversations=AsyncMock(return_value=[])),
            [HOST],
            protector=protector,
            item_views=ItemViews(web),
            items=ItemStore(web),
            search=SearchStore(web, protector),
            contacts=Contacts(),
            knowledge_views=KnowledgeViews(),
            candidates=CandidateStore(web),
            labelling=Labelling(web, protector, LabelFile(tmp_path)),
        )
        client = TestClient(app, base_url=f"https://{HOST}", follow_redirects=False)
        client.cookies.set(SESSION, token)

        def page(path: str) -> str:
            response = client.get(path)
            assert response.status_code == 200, (path, response.text)
            return response.text

        def search(term: str, conversation: object = "") -> str:
            response = client.post(
                "/search",
                data={
                    "csrf": sessions.csrf(token),
                    "term": term,
                    "conversation": str(conversation),
                },
            )
            assert response.status_code == 200, response.text
            return response.text

        scope: UUID = world.scope
        [(contact,)] = db(
            "SELECT i.contact_id FROM ingest.messages m "
            "JOIN ingest.identities i ON i.id = m.author_identity_id WHERE m.id = %s",
            world.source,
        )
        title = "[WA] Dana Fictive</a>"
        summary = "[WA] Send the example draft"
        for path in ("/", "/label", "/items", f"/i/{item}", "/knowledge"):
            assert title in page(path), path
        assert summary in page("/items") and summary in page(f"/i/{item}")
        assert "[WA] Example pending subject" in page("/knowledge")
        for path in (
            f"/conversations/{scope}",
            f"/conversations/{scope}/messages/{world.source}",
            f"/label/{scope}",
            f"/label/{scope}/segment?start={world.source}&end={world.source}",
        ):
            assert "<h1>[WA] Dana Fictive</h1>" in page(path), path
        assert "<h1>Import into [WA] Dana Fictive</h1>" in page(f"/conversations/{scope}/import")
        assert "<div>[WA] Dana Fictive<small>" in page("/settings")

        saved = db("SELECT ref, revision FROM knowledge.candidates WHERE ref <> %s", candidate)
        [(ref, revision)] = saved
        decided = client.post(
            f"/knowledge/{scope}/{ref}/decision",
            data={"csrf": sessions.csrf(token), "action": "approve", "version": str(revision)},
        )
        assert decided.status_code == 303, decided.text
        notes = page("/notes")
        assert title in notes and "<h2>[WA] Example saved subject</h2>" in notes

        # A contact page lists web and command notes only, so none from the approved candidate.
        person = page(f"/contacts/{contact}")
        for marked in (title, f"<span>{summary}", '">[WA] Dana Fictive</option>'):
            assert marked in person, marked
        client.post(
            f"/contacts/{contact}/notes",
            data={
                "csrf": sessions.csrf(token),
                "conversation": str(scope),
                "subject": "Example web note",
                "body": "Synthetic",
            },
        )
        assert "<strong>[WA] Example web note</strong>" in page(f"/contacts/{contact}")

        found = search("example")
        assert summary in found and "<strong>[WA] Example web note</strong>" in found
        messages = search("Synthetic body", scope)
        assert "<p>[WA] Synthetic body text</p>" in messages
        assert ">[WA] Dana Fictive</option>" in messages

        db("UPDATE ingest.conversations SET enabled = false")
        assert "<div>[WA] Dana Fictive<small>Disabled" in page("/settings")
    finally:
        with psycopg.connect(url) as admin:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(WEB_ROLE)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(WEB_ROLE)))
