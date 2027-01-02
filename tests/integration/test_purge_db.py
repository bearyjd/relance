"""P5-01 and P5-02: purges leave no canary anywhere, survive crashes and spare other people.

Tables and columns come from the catalogue. A new column must hold a canary before the purge or
be listed in WITHOUT_TRACES with a reason, so adding a table without purge support fails here.
"""

import asyncio
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, get_args
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url

from relance.db.fields import Field, FieldProtector, InvalidProtectedField
from relance.db.limits import LIMITS
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.extraction.dispatch import simulated
from relance.extraction.leases import Leases
from relance.extraction.materialize import ProposalWriter, Written
from relance.extraction.queue import ExtractionQueue, IngestEvent
from relance.extraction.reader import IngestReader, IngestReadError
from relance.ingest.app import create_app as ingest_app
from relance.ingest.identity import ContactBook
from relance.ingest.matrix import BridgeUnavailable, MatrixReader, sync_once
from relance.ingest.matrix_events import Edit, Message, Redaction
from relance.ingest.matrix_store import MatrixStore, author_value
from relance.ingest.store import IngestStore
from relance.ingest.versions import StaleSources
from relance.ingest.whatsapp_export import Export, parse_export
from relance.ingest.whatsapp_import import import_export
from relance.knowledge.vault import VaultSink
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.contacts import Contacts
from relance.web.label_file import LabelFile
from relance.web.labelling import FIELDS, Labelling
from relance.web.purges import Purges
from relance.worker import Worker, build_jobs
from scripts.matrix_simulator import API, ORIGIN, Homeserver

OWNER = UUID("00000000-0000-4000-8000-000000000001")
HOST = "relance.example.test"
ROLES = ("web", "worker", "vault")
CANARY = "zebracanary"
START = 1_760_000_000_000
MATRIX_OWNER, MATRIX_BOT = "@owner:example.test", "@whatsappbot:example.test"
MATRIX_DANA = "@whatsapp_12025550101:example.test"
TOKEN = "synthetic-purge-token"  # noqa: S105 - fixture value

# Columns that cannot hold anything about a person. Everything else must be seeded.
WITHOUT_TRACES: dict[str, str | set[str]] = {
    "core.settings": "deployment settings, written once by the migration",
    # A day the owner chose. It goes with the rest of the row.
    "crm.contact_profiles": {"next_on", "circle"},
    "crm.follow_ups": {"later_on"},
    # The day a put-off reply returns. It goes with the identity.
    "crm.answered": {"snoozed_until"},
    # The week's Monday and a flag, beside the contact.
    "crm.reconnects": {"week", "dismissed"},
    "ingest.auto_enable": "the switch for new chats: a flag and a time",
    "ingest.purged_chats": "a digest of a purged chat's Signal ID, which keeps it from returning",
    "core.web_sessions": "the owner's own logins",
    "core.llm_calls": "counts and model names, no column refers to a message",
    "core.audit_log": "IDs and counts that outlive a purge by design; `left` checks the rest of it",
    "core.purges": "the purge itself; checked to be empty at the end",
    "core.login_attempts": "times of the owner's own sign-ins",
    "relay.command_rate": "times of the owner's own commands",
    "relay.commands": "verbs and outcomes of the owner's commands",
    "relay.outbound": "message types and times",
    "public.alembic_version": "the schema version",
    "core.extraction_cursor": "counters",
    "core.model_calls": "counters",
    "core.model_switch": "a flag: whether a model is on",
    "ingest.bridge_cursor": "a position in the homeserver's stream, for all rooms together",
    "ingest.identities": {"channel", "kind"},
    "ingest.conversations": {"channel", "type"},
    "ingest.messages": {"channel", "kind", "erased_reason"},
    "ingest.attachments": {"content_type"},
    "ingest.reactions": {"emoji"},
    # The owner's own name in their export, and nothing in this product fills in contact_id.
    "ingest.import_runs": {"date_order", "owner_name", "file_sha256"},
    "ingest.events": {"type"},
    "crm.items": {"kind", "channel", "status", "resolution", "dismiss_reason"},
    "crm.item_events": {"actor", "event", "from_status", "to_status"},
    "crm.corrections": {"action"},
    "core.extraction_pending": {"lease_scope_xid"},
    "knowledge.candidates": {"kind", "status"},
    "knowledge.candidate_events": {"actor", "event", "from_status", "to_status"},
    "knowledge.candidate_offers": {"quote_digest"},
    "knowledge.notes": {"origin"},
    "knowledge.sink_deliveries": {"sink", "op", "status", "last_error", "target_ref"},
    # Numbers behind `done 12`. Checked by value in the tests.
    "relay.outbound_refs": {"ref_type", "version"},
    "relay.highlights": {"kind", "key"},
    "relay.drafts": {"scope_xid", "version"},
    "relay.suggestions": {"scope_xid", "version"},
}


@dataclass
class World:
    admin: str
    urls: dict[str, str]
    root: Path
    protector: FieldProtector
    sent: int = START
    traces: set[str] = field(default_factory=lambda: {CANARY})
    refs: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.ingest = IngestStore(self.admin, self.protector, OWNER)
        self.dana, self.robin = str(uuid4()), str(uuid4())
        self.sessions = Sessions(self.urls["web"], PasswordHasher().hash(secrets.token_urlsafe(32)))
        self.token = self.sessions.create()
        self.client = TestClient(
            create_app(
                IngestStore(self.urls["web"], self.protector, OWNER),
                self.sessions,
                AsyncMock(),
                [HOST],
                protector=self.protector,
                contacts=Contacts(),
                purges=Purges(self.protector),
            ),
            base_url=f"https://{HOST}",
            follow_redirects=False,
        )
        self.client.cookies.set(SESSION, self.token)

    # ---------------------------------------------------------------- database

    def rows(self, query: str, *values: object) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.admin) as connection:
            cursor = connection.execute(query, values)
            return cursor.fetchall() if cursor.description else []

    def value(self, query: str, *values: object) -> Any:
        return self.rows(query, *values)[0][0]

    def tables(self) -> dict[str, list[dict[str, Any]]]:
        """Every row of every table, with encrypted columns opened."""
        found: dict[str, list[dict[str, Any]]] = {}
        with psycopg.connect(self.admin, row_factory=dict_row) as connection:
            names = connection.execute(
                "SELECT n.nspname AS space, c.relname AS name FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.relkind IN ('r', 'p', 'm') AND n.nspname <> 'information_schema' "
                "AND n.nspname NOT LIKE 'pg_%' ORDER BY 1, 2"
            ).fetchall()
            for entry in names:
                rows = connection.execute(
                    sql.SQL("SELECT * FROM {}").format(sql.Identifier(*entry.values()))
                ).fetchall()
                found[f"{entry['space']}.{entry['name']}"] = [
                    {key: self.opened(row, value) for key, value in row.items()} for row in rows
                ]
        return found

    def opened(self, row: dict[str, Any], value: object) -> object:
        if not isinstance(value, bytes):
            return value
        for key in [entry for entry in row.values() if isinstance(entry, UUID)]:
            for name in get_args(Field):
                try:
                    return self.protector.reveal(name, key, value, key_version=row["key_version"])
                except InvalidProtectedField:
                    continue
        raise AssertionError("An encrypted column cannot be checked for canaries")

    def holding(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [row for row in rows if any(trace in text(row) for trace in self.traces)]

    def unseeded(self) -> list[str]:
        """Columns that could hold something personal and are neither seeded nor excused."""
        columns: dict[str, set[str]] = {}
        for table, column in self.rows(
            "SELECT table_schema || '.' || table_name, column_name FROM information_schema.columns "
            "WHERE table_schema <> 'information_schema' AND table_schema NOT LIKE 'pg\\_%%' "
            "AND data_type NOT IN ('boolean', 'integer', 'bigint', 'smallint', 'real', "
            "'double precision', 'timestamp with time zone') "
            "AND (table_schema, table_name) IN (SELECT table_schema, table_name "
            "FROM information_schema.tables WHERE table_type = 'BASE TABLE')"
        ):
            columns.setdefault(table, set()).add(column)
        missing = []
        contents = self.tables()
        for table, names in columns.items():
            excuse = WITHOUT_TRACES.get(table, set())
            if isinstance(excuse, str):
                continue
            missing += [
                f"{table}.{name}"
                for name in sorted(names - set(excuse))
                if not any(
                    trace in text(row[name]) for row in contents[table] for trace in self.traces
                )
            ]
        # A table of numbers alone still has to be excused by name.
        return missing + [
            f"{table}" for table in contents if table not in WITHOUT_TRACES and table not in columns
        ]

    def left(self) -> list[str]:
        tables = self.tables()
        # An entry names a conversation or contact by its ID, and may hold no other trace.
        tables["core.audit_log"] = [
            {key: value for key, value in row.items() if key != "object_id"}
            for row in tables["core.audit_log"]
        ]
        found = [name for name, rows in tables.items() if self.holding(rows)]
        found += [
            str(path.relative_to(self.root))
            for path in self.root.rglob("*")
            if any(
                trace in f"{path.name}\n{path.read_text() if path.is_file() else ''}"
                for trace in self.traces
            )
        ]
        return found

    # ---------------------------------------------------------------- fixtures

    def say(
        self, sender: str, body: str, *, group: str | None = "team", mine: bool = False, **more: Any
    ) -> UUID | None:
        self.sent += 1
        payload: dict[str, Any] = {"timestamp": self.sent, "message": body, **more}
        if group is not None:
            payload["groupInfo"] = {"groupId": group, "type": "DELIVER"}
        if mine:
            payload["destinationUuid"] = sender
            return self.ingest.ingest(
                {"syncMessage": {"sentMessage": payload}, "sourceUuid": str(OWNER)}
            )
        name = f"Dana {CANARY}" if sender == self.dana else "Robin Example"
        number = "+12025550101" if sender == self.dana else "+12025550102"
        return self.ingest.ingest(
            {
                "sourceUuid": sender,
                "sourceName": name,
                "sourceNumber": number,
                "dataMessage": payload,
            }
        )

    def identity(self, value: str) -> tuple[UUID, UUID]:
        return self.rows("SELECT id, contact_id FROM ingest.identities WHERE value = %s", value)[0]

    def derive(
        self,
        scope: UUID,
        sources: list[UUID],
        words: str,
        *,
        identity: UUID | None = None,
        context: tuple[UUID, ...] = (),
    ) -> dict[str, Any]:
        """An item with feedback, and an approved candidate, as extraction would leave them."""
        made: dict[str, Any] = {}
        with psycopg.connect(self.admin) as connection:
            made["item"], made["item_ref"] = connection.execute(  # type: ignore[misc]
                "INSERT INTO crm.items (kind, channel, conversation_id, identity_id, summary, "
                "due_hint, confidence) VALUES ('ask', 'signal', %s, %s, %s, %s, 0.9) "
                "RETURNING id, ref",
                (scope, identity, words, words),
            ).fetchone()
            made["candidate"], made["candidate_ref"] = connection.execute(  # type: ignore[misc]
                "INSERT INTO knowledge.candidates (kind, conversation_id, identity_id, subject, "
                "body, original_subject, original_body, confidence) "
                "VALUES ('decision', %s, %s, %s, %s, %s, %s, 0.9) RETURNING id, ref",
                (scope, identity, words, words, words, words),
            ).fetchone()
            made["correction"] = uuid4()
            blobs = [
                self.protector.protect(name, made["correction"], words)
                for name in ("correction_input", "correction_wrong", "correction_right")
            ]
            connection.execute(
                "INSERT INTO crm.corrections (id, action, item_id, conversation_id, identity_id, "
                "source_message_ids, input_enc, wrong_enc, right_enc) "
                "VALUES (%s, 'wrong', %s, %s, %s, %s, %s, %s, %s)",
                (made["correction"], made["item"], scope, identity, sources, *blobs),
            )
            connection.execute(
                "INSERT INTO crm.item_events (item_id, actor, event) VALUES (%s, 'pipeline', 'x')",
                (made["item"],),
            )
            connection.execute(
                "INSERT INTO knowledge.candidate_events (candidate_id, actor, event) "
                "VALUES (%s, 'pipeline', 'extract')",
                (made["candidate"],),
            )
            for table, owner, version in (
                (
                    "crm.item_classification_sources",
                    "item",
                    ("edited_at", "quote_author_key", "quote_ts_ms"),
                ),
                (
                    "crm.correction_sources",
                    "correction",
                    ("edited_at", "quote_author_key", "quote_ts_ms"),
                ),
                (
                    "knowledge.candidate_dependencies",
                    "candidate",
                    ("source_edited_at", "source_quote_author_key", "source_quote_ts_ms"),
                ),
                (
                    "knowledge.candidate_sources",
                    "candidate",
                    ("source_edited_at", "source_quote_author_key", "source_quote_ts_ms"),
                ),
            ):
                flag = owner == "candidate"
                used = sources if table.endswith("candidate_sources") else [*sources, *context]
                connection.execute(
                    sql.SQL(
                        "INSERT INTO {} ({}, message_id, {}{}) SELECT %s, id, edited_at, "
                        "quote_author_key, quote_ts_ms{} FROM ingest.messages WHERE id = ANY(%s)"
                    ).format(
                        sql.Identifier(*table.split(".")),
                        sql.Identifier(f"{owner}_id"),
                        sql.SQL(", ").join(map(sql.Identifier, version)),
                        sql.SQL(", source_version_set" if flag else ""),
                        sql.SQL(", true" if flag else ""),
                    ),
                    (made[owner], used),
                )
            for message in sources:
                connection.execute(
                    "INSERT INTO crm.item_sources VALUES (%s, %s)", (made["item"], message)
                )
            for message in (*sources, *context):
                connection.execute(
                    "INSERT INTO crm.item_dependencies VALUES (%s, %s)", (made["item"], message)
                )
        self.cover(made, sources)
        return made

    def cover(self, made: dict[str, Any], messages: list[UUID]) -> None:
        """Record a pass over these messages, which may have added nothing to either."""
        for table, owner in (
            ("crm.item_extracted_sources", "item"),
            ("knowledge.candidate_extracted_sources", "candidate"),
        ):
            for message in messages:
                self.rows(f"INSERT INTO {table} VALUES (%s, %s)", made[owner], message)  # noqa: S608

    def bridged(
        self, room: str, kind: Any, title: str, *events: Message | Edit | Redaction, **names: str
    ) -> UUID:
        """Enable a bridged room if it is new, and store what the bridge reads from it."""
        with psycopg.connect(self.admin, row_factory=dict_row) as connection:
            scope = self.ingest.enable_bridged(
                room, kind, title, knowledge=True, transaction=connection
            )
        self.follow(room, *events, **names)
        return scope

    def follow(self, room: str, *events: Message | Edit | Redaction, **names: str) -> None:
        store = self.bridge()
        store.apply(
            room, events, {f"@whatsapp_{key}:example.test": name for key, name in names.items()}
        )
        store.save_cursor("s0")

    def bridge(self) -> MatrixStore:
        return MatrixStore(self.admin, self.protector, OWNER, {MATRIX_OWNER}, {MATRIX_BOT})

    def approve(self, scope: UUID, made: dict[str, Any]) -> UUID:
        status, note, code, _ = self.rows(
            "SELECT * FROM knowledge.decide_candidate(%s, %s, 'approve', 1, NULL, NULL)",
            scope,
            made["candidate_ref"],
        )[0]
        assert (status, code) == ("approved", None)
        return UUID(str(note))

    def announce(self, made: dict[str, Any]) -> None:
        """What the relay keeps after telling the owner about both."""
        outbound = self.value("INSERT INTO relay.outbound (type) VALUES ('digest') RETURNING id")
        for kind, ref in (("item", made["item_ref"]), ("candidate", made["candidate_ref"])):
            self.rows(
                "INSERT INTO relay.outbound_refs VALUES (%s, %s, %s, 'v')", outbound, kind, ref
            )
        for kind, key in (
            ("alert", str(made["item_ref"])),
            ("stale", f"{made['item_ref']}@2026-02-03T00:00:00+00:00"),
            ("candidates", str(made["candidate_ref"])),
        ):
            self.rows(
                "INSERT INTO relay.highlights VALUES (%s, %s, %s, now())", kind, key, outbound
            )

    def populate(self) -> None:
        """Dana writes in a direct chat, a group and WhatsApp. Robin shares only the group."""
        self.direct = self.ingest.enable(self.dana, "direct", f"Dana {CANARY}", knowledge=True)
        self.team = self.ingest.enable("team", "group", "Example team", knowledge=True)
        self.other = self.ingest.enable(self.robin, "direct", "Robin Example", knowledge=True)
        attachment = [{"contentType": "application/pdf", "filename": f"{CANARY}.pdf", "size": 1}]
        first = self.say(self.dana, f"Plan {CANARY}", group=None, attachments=attachment)
        mine = self.say(self.dana, f"My answer {CANARY}", group=None, mine=True)
        shared = self.say(self.dana, f"In the group {CANARY}")
        quoted = self.sent
        plain = self.say(self.robin, "An unrelated question")
        plain_at = self.sent
        reply = self.say(
            self.robin, "A reply", quote={"id": quoted, "authorUuid": self.dana, "text": "x"}
        )
        self.mention = self.say(self.robin, f"Did you see DANA and {CANARY[:5]}?", group=None)
        assert first and mine and shared and plain and reply and self.mention
        # Edit times of messages that never arrived: IDs and times a purge has to forget.
        for group in (None, "team"):
            data: dict[str, Any] = {"timestamp": self.sent + 500_001, "message": "Unheard edit"}
            if group is not None:
                data["groupInfo"] = {"groupId": group, "type": "DELIVER"}
            edit = {"targetSentTimestamp": self.sent + 500_000, "dataMessage": data}
            self.ingest.ingest({"sourceUuid": self.dana, "editMessage": edit})
        for sender, target, at in (
            (self.robin, self.dana, quoted),
            (self.dana, self.robin, plain_at),
        ):
            assert self.say(
                sender,
                "",
                reaction={
                    "emoji": "\U0001f44d",
                    "targetAuthorUuid": target,
                    "targetSentTimestamp": at,
                    "isRemove": False,
                },
            )
        # Reactions lost with the text they belonged to leave a trace of who reacted where.
        dana, robin = self.identity(self.dana)[0], self.identity(self.robin)[0]
        for message, person in ((first, dana), (plain, robin)):
            self.rows(
                "INSERT INTO ingest.reactions (message_id, author_key, emoji, reacted_at) "
                "VALUES (%s, %s, 'x', now())",
                message,
                str(person),
            )
            self.rows(
                "DELETE FROM ingest.reactions WHERE message_id = %s AND author_key = %s",
                message,
                str(person),
            )
        # A deletion whose message never came.
        for sender in (self.dana, self.robin):
            self.say(sender, "", remoteDelete={"targetTimestamp": self.sent})
            self.say(sender, "", group=None, remoteDelete={"targetTimestamp": self.sent})
        self.reply, self.plain, self.shared = reply, plain, shared
        self.dana_identity, self.dana_contact = self.identity(self.dana)
        self.robin_identity, self.robin_contact = self.identity(self.robin)

        with psycopg.connect(self.admin, row_factory=dict_row) as connection:
            self.whatsapp = self.ingest.create_whatsapp(
                "direct", f"WhatsApp {CANARY}", knowledge=True, transaction=connection
            )
            export = parse_export(
                f"20/12/2025, 09:14 - Dana {CANARY}: From WhatsApp {CANARY}\n".encode(),
                date_order="dmy",
            )
            assert isinstance(export, Export)
            import_export(
                connection, self.protector, self.whatsapp, export, digest="0" * 64, owner=None
            )
        self.imported, self.imported_contact = self.identity(f"{self.whatsapp}:Dana {CANARY}")
        with psycopg.connect(self.admin) as connection:
            connection.execute(
                "INSERT INTO ingest.merge_dismissals VALUES (%s, %s), (%s, %s), (%s, %s)",
                (
                    # Both columns hold one of hers.
                    *sorted((self.dana_identity, self.imported)),
                    *sorted((self.imported, self.robin_identity)),
                    *sorted((self.dana_identity, self.robin_identity)),
                ),
            )
            connection.execute(
                "INSERT INTO crm.contact_prefs VALUES (%s, true), (%s, true), (%s, true)",
                (self.dana_contact, self.imported_contact, self.robin_contact),
            )
            for contact, words in (
                (self.dana_contact, CANARY),
                (self.imported_contact, CANARY),
                (self.robin_contact, "Robin profile"),
            ):
                connection.execute(
                    "INSERT INTO crm.contact_profiles (contact_id, tier, company, role, met, "
                    "tags, notes, cadence_days, next_on, circle, they_help, i_help) "
                    "VALUES (%s, 1, %s, %s, %s, %s::text[], %s, 30, '2026-04-01', 'work', "
                    "%s, %s)",
                    (contact, words, words, words, [words], words, words, words),
                )
                connection.execute(
                    "INSERT INTO crm.follow_ups (contact_id, skipped_upto, talked_at) "
                    "VALUES (%s, now(), now())",
                    (contact,),
                )
                connection.execute(
                    "INSERT INTO crm.answered (identity_id, upto, snoozed_upto, snoozed_until) "
                    "SELECT id, now(), now(), current_date FROM ingest.identities "
                    "WHERE contact_id = %s",
                    (contact,),
                )
            for week, contact in enumerate(
                (self.dana_contact, self.imported_contact, self.robin_contact)
            ):
                connection.execute(
                    "INSERT INTO crm.reconnects (week, contact_id) "
                    "VALUES (date '2026-03-02' + %s * 7, %s)",
                    (week, contact),
                )
            connection.execute(
                "INSERT INTO ingest.events (type, contact_id) VALUES ('x', %s)",
                (self.dana_contact,),
            )
            for contact, scope, words in (
                (self.dana_contact, self.team, CANARY),
                (self.imported_contact, self.whatsapp, CANARY),
                (self.robin_contact, self.team, "Robin likes tea"),
            ):
                assert connection.execute(
                    "SELECT knowledge.web_add_contact_note(%s, %s, %s, %s)",
                    (contact, scope, words, words),
                ).fetchone() == (True,)
        ContactBook(self.admin).merge(self.imported_contact, self.dana_contact)
        # A bridged room is named by an ID that says nothing about who is in it.
        room, stamp = f"!{CANARY}:example.test", time.time_ns() // 1_000_000 + 60_000
        self.room = self.bridged(
            room,
            "direct",
            f"Bridged {CANARY}",
            Message(f"${CANARY}1", MATRIX_DANA, stamp, "text", f"Bridged {CANARY}"),
            Message(f"${CANARY}2", MATRIX_OWNER, stamp + 1, "text", f"Bridged answer {CANARY}"),
            Edit(f"${CANARY}3", MATRIX_DANA, stamp + 2, f"${CANARY}1", "text", f"New {CANARY}"),
            Redaction(f"${CANARY}4"),
            **{"12025550101": f"Dana {CANARY}"},
        )
        digest = author_value(self.protector, MATRIX_DANA)
        self.bridge_identity, bridge_contact = self.identity(digest)
        ContactBook(self.admin).merge(bridge_contact, self.dana_contact)

        self.gone = [
            self.derive(self.direct, [first, mine], CANARY, identity=self.dana_identity),
            self.derive(self.team, [shared], CANARY, identity=self.dana_identity),
            # Cites Robin alone, but Dana's message was in the request.
            self.derive(self.team, [plain], f"Context {CANARY}", context=(shared,)),
            # Robin's message, about Dana.
            self.derive(self.team, [plain], f"About {CANARY}", identity=self.dana_identity),
        ]
        self.kept = [
            self.derive(self.team, [plain], "Robin asked something", identity=self.robin_identity),
            self.derive(self.team, [reply], "Robin replied", identity=self.robin_identity),
        ]
        # A later pass over her message added nothing to what Robin asked.
        self.cover(self.kept[0], [shared])
        # Feedback from before sources were recorded names its messages only in a list.
        self.rows(
            "DELETE FROM crm.correction_sources WHERE correction_id = %s",
            self.gone[1]["correction"],
        )
        self.rows(
            "UPDATE crm.corrections SET identity_id = NULL, item_id = NULL WHERE id = %s",
            self.gone[1]["correction"],
        )
        for made, scope, reply_text in (
            (self.gone[0], self.direct, f"Draft {CANARY}"),
            (self.gone[1], self.team, f"Group draft {CANARY}"),
            (self.kept[0], self.team, "A draft for Robin"),
        ):
            self.rows(
                "INSERT INTO relay.drafts (item_id, item_ref, conversation_id, scope_xid, "
                "version, expires_at, done, body) VALUES (%s, %s, %s, '1', 'v', now(), true, %s)",
                made["item"],
                made["item_ref"],
                scope,
                reply_text,
            )
        for person, scope, identity, source, reply_text in (
            (self.dana_contact, self.direct, self.dana_identity, first, f"Suggestion {CANARY}"),
            (self.robin_contact, self.team, self.robin_identity, plain, "A note for Robin"),
        ):
            self.rows(
                "INSERT INTO relay.suggestions (contact_id, conversation_id, identities, "
                "sources, reply_owed, quiet_days, scope_xid, version, expires_at, done, body) "
                "VALUES (%s, %s, %s, %s, false, 0, '1', 'v', now(), true, %s)",
                person,
                scope,
                [identity],
                [source],
                reply_text,
            )
        for made in (*self.gone, *self.kept):
            self.announce(made)
        self.rows("INSERT INTO relay.highlights VALUES ('digest', '2026-02-03', NULL, now())")
        for scope, made in zip([self.direct, self.team, self.team], self.gone[:3], strict=True):
            self.approve(scope, made)
        self.kept_note = self.approve(self.team, self.kept[0])
        self.collect()
        self.rows(
            "UPDATE core.extraction_pending SET lease_id = conversation_id, lease_until = now(), "
            "lease_scope_xid = '1'"
        )
        self.traces |= {
            self.dana,
            "+12025550101",
            digest,
            *map(
                str,
                (
                    self.direct,
                    self.whatsapp,
                    self.room,
                    self.bridge_identity,
                    bridge_contact,
                    self.dana_identity,
                    self.imported,
                    self.dana_contact,
                    self.imported_contact,
                    first,
                    mine,
                    shared,
                ),
            ),
            *(
                str(made[name])
                for made in self.gone
                for name in ("item", "candidate", "correction")
            ),
        }
        self.traces |= {
            str(row)
            for (row,) in self.rows(
                "SELECT id FROM ingest.attachments UNION SELECT id FROM ingest.import_runs "
                "UNION SELECT id FROM ingest.messages WHERE conversation_id = %s "
                "UNION SELECT id FROM relay.drafts WHERE body LIKE %s "
                "UNION SELECT id FROM relay.suggestions WHERE body LIKE %s",
                self.room,
                f"%{CANARY}%",
                f"%{CANARY}%",
            )
        }
        self.traces |= {
            str(note)
            for (note,) in self.rows(
                "SELECT id FROM knowledge.notes WHERE subject LIKE %s", f"%{CANARY}%"
            )
        }

    # ---------------------------------------------------------------- services

    def deliver(self, after: float = 0) -> int:
        return VaultSink(self.urls["vault"], self.root).deliver(
            now=datetime.now(UTC) + timedelta(seconds=after)
        )

    def collect(self, *, broken: bool = False) -> None:
        """Run the deployed purge and collection jobs, as the worker's role, until idle."""

        async def run() -> None:
            transport = httpx2.ASGITransport(app=ingest_app(self.ingest, TOKEN))
            reader = IngestReader(
                "http://ingest", "wrong" if broken else TOKEN, transport=transport
            )
            jobs = build_jobs(self.urls["worker"], reader, crm=False, knowledge=False, keep_days=90)
            try:
                for name in ("advance_purges", "collect"):
                    job = next(job for job in jobs if job.name == name)
                    while await job.run(datetime.now(UTC)) >= job.batch:
                        pass
            finally:
                await reader.aclose()

        asyncio.run(run())

    def step(self, limit: int = 1) -> bool:
        return ExtractionQueue(self.urls["worker"]).advance_purge(limit=limit)

    def finish(self) -> None:
        """Let the worker and the vault run as they would, and expect the purge to end."""
        self.collect()
        self.deliver()
        self.collect()
        assert self.rows("SELECT * FROM core.purges") == []

    def page(self, kind: str, target: UUID) -> str:
        response = self.client.get(f"/purge/{kind}/{target}")
        assert response.status_code == 200, response.text
        return response.text

    def purge(self, kind: str, target: UUID, **values: str) -> int:
        seen = re.search(r'name="seen" value="(\w+)"', self.page(kind, target))
        assert seen is not None
        return self.submit(kind, target, **{"seen": seen[1], "confirm": "purge", **values})

    def submit(self, kind: str, target: UUID, **values: str) -> int:
        values.setdefault("csrf", self.sessions.csrf(self.token))
        return self.client.post(f"/purge/{kind}/{target}", data=values).status_code


def text(value: object) -> str:
    return json.dumps(value, default=str)


def grant(connection: psycopg.Connection[Any], logins: dict[str, str]) -> None:
    for statement in GRANTS:
        if "compose_deployment" in statement:
            continue
        targets = re.split(r" (?:TO|FROM) ", statement)[-1]
        for role in targets.split(", "):
            if role in logins:
                connection.execute(f"{statement.removesuffix(targets)}{logins[role]}".encode())


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    """One seeded database. Each test works on its own copy."""
    admin_url = os.environ["DATABASE_URL"]
    suffix = uuid4().hex[:12]
    name, password = f"relance_purge_{suffix}", secrets.token_hex(16)
    logins = {f"relance_{role}": f"purge_{role}_{suffix}" for role in ROLES}
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        for login in logins.values():
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(login), sql.Literal(password)
                )
            )
        url = make_url(admin_url).set(database=name)
        try:
            database = url.render_as_string(hide_password=False)
            migrate(database)
            with psycopg.connect(database) as connection:
                grant(connection, logins)
            urls = {
                role: url.set(username=logins[f"relance_{role}"], password=password)
                for role in ROLES
            }
            current = World(
                database,
                {role: entry.render_as_string(hide_password=False) for role, entry in urls.items()},
                tmp_path_factory.mktemp("unused"),
                FieldProtector(secrets.token_bytes(32)),
            )
            current.populate()
            yield current
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
            for login in logins.values():
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(login)))


@pytest.fixture
def world(seeded: World, tmp_path: Path) -> Iterator[World]:
    source = make_url(seeded.admin).database
    name = f"{source}_copy"
    root = tmp_path / "vault"
    root.mkdir()

    def moved(url: str) -> str:
        return make_url(url).set(database=name).render_as_string(hide_password=False)

    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(str(source))
            )
        )
        try:
            urls = {role: moved(url) for role, url in seeded.urls.items()}
            current = World(moved(seeded.admin), urls, root, seeded.protector, seeded.sent)
            for key, value in vars(seeded).items():
                if key not in {"admin", "urls", "root", "ingest", "sessions", "token", "client"}:
                    setattr(current, key, set(value) if key == "traces" else value)
            yield current
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def unrelated(world: World) -> dict[str, list[str]]:
    # Checked by value instead: the relay's numbers, and the digest of Robin's quote.
    skipped = {"core.extraction_cursor", "core.web_sessions", "core.purges"}
    skipped |= {"relay.outbound_refs", "relay.highlights", "knowledge.candidate_offers"}
    return {
        table: sorted(text(row) for row in rows if not world.holding([row]))
        for table, rows in world.tables().items()
        if table not in skipped
    }


def test_purging_a_contact_leaves_no_trace_and_spares_everyone_else(world: World) -> None:
    assert world.unseeded() == []
    assert world.deliver() > 0
    assert len(list(world.root.rglob("*.md"))) == 7
    before = unrelated(world)

    assert world.purge("contact", world.dana_contact) == 303
    world.collect()
    # The database is clean, and the purge waits for the vault to confirm its part.
    assert world.rows("SELECT cleared_at IS NOT NULL FROM core.purges") == [(True,)]
    assert "Waiting for the vault" in world.client.get("/settings").text
    assert world.left() != []
    world.finish()

    assert world.left() == []
    assert "Purges in progress" not in world.client.get("/settings").text
    # Relay numbers of purged rows are gone, and those of the others stay.
    items, candidates = (
        [made[f"{kind}_ref"] for made in world.kept] for kind in ("item", "candidate")
    )
    assert world.rows("SELECT ref_type, ref FROM relay.outbound_refs ORDER BY 1 DESC, 2") == [
        *(("item", ref) for ref in items),
        *(("candidate", ref) for ref in candidates),
    ]
    assert {
        key for (key,) in world.rows("SELECT kind || split_part(key, '@', 1) FROM relay.highlights")
    } == {
        "digest2026-02-03",
        *(f"{kind}{ref}" for kind in ("alert", "stale") for ref in items),
        *(f"candidates{ref}" for ref in candidates),
    }
    after = {table: [text(row) for row in rows] for table, rows in world.tables().items()}
    for table, rows in before.items():
        assert [row for row in rows if row not in after[table]] == [], table
    assert (
        world.value(
            "SELECT quote_digest = knowledge.quote_digest(NULL, NULL) "
            "FROM knowledge.candidate_offers WHERE message_id = %s",
            world.reply,
        )
        is True
    )
    # Robin's reply stays without its quote, and what came from it can still be approved.
    assert world.rows(
        "SELECT quote_author_key, quote_ts_ms, quote_lost, body_enc IS NOT NULL "
        "FROM ingest.messages WHERE id = %s",
        world.reply,
    ) == [(None, None, True, True)]
    # Her message left the records of Robin's item and candidate, and only hers did.
    for table in ("crm.item_extracted_sources", "knowledge.candidate_extracted_sources"):
        assert sorted(world.rows(f"SELECT message_id FROM {table}")) == sorted(  # noqa: S608
            [(world.plain,), (world.reply,)]
        )
    assert world.rows("SELECT body FROM relay.drafts") == [("A draft for Robin",)]
    assert world.rows("SELECT body FROM relay.suggestions") == [("A note for Robin",)]
    world.approve(world.team, world.kept[1])
    assert sorted(path.name.rsplit("-", 5)[0] for path in world.root.rglob("*.md")) == [
        "robin-asked-something",
        "robin-likes-tea",
    ]


@pytest.mark.parametrize("kind", ["contact", "conversation"])
def test_the_audit_log_keeps_the_purge_and_every_earlier_entry_by_id_alone(
    world: World, kind: str
) -> None:
    known = {
        "contact": {key for (key,) in world.rows("SELECT id FROM ingest.contacts")},
        "conversation": {key for (key,) in world.rows("SELECT id FROM ingest.conversations")},
    }
    target = world.dana_contact if kind == "contact" else world.direct
    entries = "SELECT * FROM core.audit_log ORDER BY id"
    before = world.rows(entries)
    assert world.purge(kind, target) == 303
    world.finish()
    after = world.rows(entries)
    assert after[:-1] == before
    # Dana has two more contacts merged into hers, and three direct chats.
    counts = (
        {"contacts": 3, "conversations": 3}
        if kind == "contact"
        else {"contacts": 0, "conversations": 1}
    )
    assert after[-1][2:] == ("owner", f"{kind}.purge_requested", kind, target, counts)
    for _, _, _, _, object_type, object_id, _ in after:
        assert object_id is None or object_id in known[object_type]


def test_purging_a_conversation_leaves_no_trace_of_it(world: World) -> None:
    """The direct chat goes. Dana stays, because she also writes in the group."""
    world.deliver()
    # Someone who only ever reacted in the group has left a name too.
    lee = str(uuid4())
    world.ingest.ingest(
        {
            "sourceUuid": lee,
            "sourceName": "Lee Reactor",
            "dataMessage": {
                "timestamp": world.sent + 1,
                "groupInfo": {"groupId": "team", "type": "DELIVER"},
                "reaction": {
                    "emoji": "\U0001f44d",
                    "targetAuthorUuid": world.robin,
                    "targetSentTimestamp": world.value(
                        "SELECT sent_ts_ms FROM ingest.messages WHERE id = %s", world.plain
                    ),
                    "isRemove": False,
                },
            },
        }
    )
    assert world.identity(lee)
    kept = world.value(
        "SELECT count(*) FROM ingest.messages WHERE conversation_id = %s", world.team
    )
    assert world.purge("conversation", world.direct) == 303
    world.finish()
    world.traces = {
        str(world.direct),
        f"Plan {CANARY}",
        f"My answer {CANARY}",
        f"{CANARY}.pdf",
        str(world.gone[0]["item"]),
        str(world.gone[0]["candidate"]),
    }
    assert world.left() == []
    assert (
        world.value("SELECT count(*) FROM ingest.messages WHERE conversation_id = %s", world.team)
        == kept
    )
    assert world.identity(world.dana) == (world.dana_identity, world.dana_contact)

    # With the group and WhatsApp gone as well, nothing of her is left, and Robin still is.
    for scope in (world.team, world.whatsapp, world.room):
        assert world.purge("conversation", scope) == 303
    world.finish()
    world.traces = {
        CANARY,
        world.dana,
        str(world.dana_identity),
        str(world.dana_contact),
        str(world.imported),
        str(world.imported_contact),
        str(world.bridge_identity),
        str(world.team),
        str(world.room),
    }
    world.traces |= {str(world.whatsapp), "+12025550101", lee, "Lee Reactor"}
    # The message in Robin's own chat only mentions a name, which reading R4 allows.
    assert world.left() == []
    assert world.identity(world.robin) == (world.robin_identity, world.robin_contact)
    assert world.rows("SELECT id FROM ingest.conversations") == [(world.other,)]
    assert world.rows("SELECT * FROM ingest.merge_log") == []


def react(world: World, sender: str, name: str, author: str, target: UUID, group: str) -> None:
    """React to one of the author's messages in a group. The sender has written nothing."""
    world.sent += 1
    reaction = {
        "emoji": "\U0001f44d",
        "targetAuthorUuid": author,
        "targetSentTimestamp": world.value(
            "SELECT sent_ts_ms FROM ingest.messages WHERE id = %s", target
        ),
        "isRemove": False,
    }
    assert world.ingest.ingest(
        {
            "sourceUuid": sender,
            "sourceName": name,
            "dataMessage": {
                "timestamp": world.sent,
                "groupInfo": {"groupId": group, "type": "DELIVER"},
                "reaction": reaction,
            },
        }
    )


def leaving(page: str) -> list[str]:
    """The contacts that a confirmation page says will go with the conversation."""
    listed = re.search(r"Contacts who appear only here, unless.*?</ul>", page, re.DOTALL)
    return re.findall(r'<bdi class="name">(.*?)</bdi>', listed[0]) if listed else []


@pytest.mark.parametrize("then", ["contact", "conversation"])
@pytest.mark.parametrize("enabled", [True, False])
def test_a_group_purge_keeps_someone_only_the_owner_writes_to_directly(
    world: World, then: str, enabled: bool
) -> None:
    kim = str(uuid4())
    chat = world.ingest.enable(kim, "direct", "Kim Example")
    mine = world.say(kim, "My words to Kim", group=None, mine=True)
    assert mine and world.say(kim, "Kim in the group")
    identity, contact = world.identity(kim)
    world.rows("INSERT INTO crm.contact_prefs VALUES (%s, true)", contact)
    if not enabled:
        assert world.ingest.disable(chat)
    world.rows("UPDATE ingest.contacts SET display_name = 'Kim Contact' WHERE id = %s", contact)
    assert leaving(world.page("conversation", world.team)) == []
    assert leaving(world.page("conversation", chat)) == []

    assert world.purge("conversation", world.team) == 303
    world.finish()
    assert world.identity(kim) == (identity, contact)
    assert world.rows("SELECT vip FROM crm.contact_prefs WHERE contact_id = %s", contact) == [
        (True,)
    ]
    assert world.rows("SELECT id FROM ingest.messages WHERE conversation_id = %s", chat) == [
        (mine,)
    ]

    # The chat is still Kim's, so either purge takes both.
    assert leaving(world.page("conversation", chat)) == ["Kim Contact"]
    assert world.purge(then, contact if then == "contact" else chat) == 303
    world.finish()
    world.traces = {kim, "Kim Example", "Kim Contact", *map(str, (identity, contact, chat, mine))}
    assert world.left() == []


@pytest.mark.parametrize("lost", ["deleted", "expired", "purged"])
def test_someone_whose_reaction_was_lost_goes_with_the_conversation(
    world: World, lost: str
) -> None:
    """Lee reacted in the purged group only. Max also did in another, and stays until it goes."""
    lee, max_ = str(uuid4()), str(uuid4())
    second = world.ingest.enable("second", "group", "Second group")
    author = str(uuid4()) if lost == "purged" else world.robin
    here = world.say(author, "Soon gone")
    here_at = world.sent
    there = world.say(author, "Soon gone too", group="second")
    there_at = world.sent
    assert here and there
    react(world, lee, "Lee Reactor", author, here, "team")
    react(world, max_, "Max Reactor", author, here, "team")
    react(world, max_, "Max Reactor", author, there, "second")
    assert "Lee Reactor" in leaving(world.page("conversation", world.team))
    assert "Max Reactor" not in leaving(world.page("conversation", world.team))
    if lost == "deleted":
        world.say(world.robin, "", remoteDelete={"targetTimestamp": here_at})
        world.say(world.robin, "", group="second", remoteDelete={"targetTimestamp": there_at})
    elif lost == "purged":
        assert world.purge("contact", world.identity(author)[1]) == 303
        world.finish()
    else:
        while world.value("SELECT ingest.expire_bodies(now() + interval '100 days', 90, 100)"):
            pass
    people = [str(entry) for person in (lee, max_) for entry in world.identity(person)]
    assert world.rows("SELECT 1 FROM ingest.reactions WHERE author_key = ANY(%s)", people) == []

    assert "Lee Reactor" in leaving(world.page("conversation", world.team))
    assert "Max Reactor" not in leaving(world.page("conversation", world.team))
    assert world.purge("conversation", world.team) == 303
    world.finish()
    world.traces = {lee, *people[:2]}
    assert world.left() == []
    assert [str(entry) for entry in world.identity(max_)] == people[2:]

    assert leaving(world.page("conversation", second)) == ["Max Reactor"]
    assert world.purge("conversation", second) == 303
    world.finish()
    world.traces |= {max_, "Lee Reactor", "Max Reactor", str(second), *people}
    assert world.left() == []
    assert world.identity(world.robin) == (world.robin_identity, world.robin_contact)


def test_a_disabled_conversation_can_be_purged(world: World) -> None:
    assert world.ingest.disable(world.direct)
    settings = world.client.get("/settings").text
    assert "Disabled Signal conversations" in settings
    assert f"/purge/conversation/{world.direct}" in settings
    assert world.purge("conversation", world.direct) == 303
    world.finish()
    assert world.rows("SELECT 1 FROM ingest.conversations WHERE id = %s", world.direct) == []


def test_an_interrupted_purge_completes_after_a_restart(world: World) -> None:
    """Commit a few steps, kill a worker inside the next one, then start a new worker."""
    world.deliver()
    assert world.purge("contact", world.dana_contact) == 303
    assert world.step() and world.step()
    remaining = world.value(
        "SELECT count(*) FROM ingest.messages WHERE author_identity_id = %s", world.dana_identity
    ) + world.value(
        "SELECT count(*) FROM ingest.messages WHERE conversation_id = ANY(%s)",
        [world.direct, world.whatsapp, world.room],
    )
    assert remaining > 0
    before = {name: text(rows) for name, rows in world.tables().items()}
    script = (
        "import os; from relance.extraction.queue import ExtractionQueue; "
        "ExtractionQueue(os.environ['URL']).advance_purge(limit=1)"
    )
    with psycopg.connect(world.admin) as blocker:
        blocker.execute("SELECT 1 FROM ingest.events FOR UPDATE")
        process = subprocess.Popen(
            [sys.executable, "-c", script], env={**os.environ, "URL": world.urls["worker"]}
        )
        try:
            for _ in range(200):
                if world.value(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                    "current_database() AND wait_event_type = 'Lock'"
                ):
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("The step never reached the locked rows")
        finally:
            process.send_signal(signal.SIGKILL)
        assert process.wait() == -signal.SIGKILL
    for _ in range(200):
        if not world.value(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = "
            "current_database() AND query LIKE '%%advance_purge%%' "
            "AND pid <> pg_backend_pid()"
        ):
            break
        time.sleep(0.05)
    assert {name: text(rows) for name, rows in world.tables().items()} == before
    world.finish()
    assert world.left() == []


def test_every_boundary_between_steps_is_a_safe_place_to_stop(world: World) -> None:
    """One message at a time, each step from a new connection, with the vault in between."""
    assert world.purge("contact", world.dana_contact) == 303
    steps = 0
    while world.step():
        steps += 1
        # Later steps still know what is left: no derived row outlives its last source.
        assert (
            world.rows(
                "SELECT 1 FROM crm.item_source_privacy link WHERE NOT EXISTS "
                "(SELECT 1 FROM ingest.messages WHERE id = link.message_id)"
            )
            == []
        )
        world.deliver()
        assert steps < 50
    assert steps > 5
    world.finish()
    assert world.left() == []


def test_a_table_added_without_purge_support_is_reported(world: World) -> None:
    world.rows("CREATE TABLE crm.later (conversation_id uuid, remark text)")
    world.rows("ALTER TABLE crm.items ADD COLUMN remark text")
    world.rows("CREATE TABLE crm.tally (total bigint)")
    assert world.unseeded() == [
        "crm.items.remark",
        "crm.later.conversation_id",
        "crm.later.remark",
        "crm.tally",
    ]
    # Seeding it alone does not help while the purge leaves it alone.
    world.rows("INSERT INTO crm.later VALUES (%s, %s)", world.direct, CANARY)
    world.rows("CREATE TABLE crm.sealed (id uuid, key_version integer, secret_enc bytea)")
    sealed = uuid4()
    world.rows(
        "INSERT INTO crm.sealed VALUES (%s, 1, %s)",
        sealed,
        world.protector.protect("message", sealed, CANARY),
    )
    assert world.purge("contact", world.dana_contact) == 303
    world.finish()
    assert world.left() == ["crm.later", "crm.sealed"]


def test_messages_that_arrive_during_a_purge_are_new_and_never_stall_it(world: World) -> None:
    def talk() -> list[UUID | None]:
        kept = []
        for number in range(40):
            kept.append(world.say(world.dana, f"Later {number}"))
            world.say(world.dana, "", group=None)
            world.say(world.robin, f"Robin {number}")
        return kept

    with ThreadPoolExecutor(max_workers=2) as pool:
        talking = pool.submit(talk)
        time.sleep(0.1)
        assert world.purge("contact", world.dana_contact) == 303
        # Before any step ran, she is already someone new.
        first = world.say(world.dana, "First again")
        assert world.identity(world.dana)[0] != world.dana_identity
        while world.step(3):
            pass
        sent = talking.result()
    # Whatever was stored after the request belongs to a new identity in the group only.
    after = world.identity(world.dana)
    assert after[0] != world.dana_identity and after[1] != world.dana_contact
    left = world.rows(
        "SELECT id, conversation_id FROM ingest.messages WHERE author_identity_id = %s", after[0]
    )
    assert left and {scope for _, scope in left} == {world.team}
    assert first in {message for message, _ in left} <= {first, *sent}
    assert (
        world.value(
            "SELECT count(*) FROM ingest.messages WHERE author_identity_id = %s",
            world.robin_identity,
        )
        >= 40
    )
    world.finish()
    world.traces = {
        str(world.dana_identity),
        str(world.dana_contact),
        str(world.direct),
        str(world.shared),
    }
    assert world.left() == []


def test_a_page_of_events_read_before_the_purge_is_not_recorded_after_it(world: World) -> None:
    queue = ExtractionQueue(world.urls["worker"])
    late = world.say(world.dana, f"Late {CANARY}")
    after, purges = queue.position()
    page = [
        IngestEvent(
            row["seq"], row["type"], row["conversation_id"], row["message_id"], row["created_at"]
        )
        for row in world.ingest.events(after, 100)
    ]
    assert page[-1].message_id == late
    assert world.purge("contact", world.dana_contact) == 303
    while world.step(100):
        pass
    assert not queue.consume(after, page, purges=purges)
    world.finish()
    assert world.left() == []


def test_a_purge_does_not_need_the_ingest_service(world: World) -> None:
    assert world.purge("contact", world.dana_contact) == 303
    with pytest.raises(IngestReadError):
        world.collect(broken=True)
    assert world.rows("SELECT cleared_at IS NOT NULL FROM core.purges") == [(True,)]


def test_an_open_decision_finishes_before_the_purge_starts(world: World) -> None:
    """Approval holds the conversation, so its note is seen and purged with the rest."""
    made = world.gone[3]
    with ThreadPoolExecutor(max_workers=1) as pool, psycopg.connect(world.admin) as decision:
        decision.execute(
            "SELECT * FROM knowledge.decide_candidate(%s, %s, 'approve', 1, NULL, NULL)",
            (world.team, made["candidate_ref"]),
        )
        asked = pool.submit(world.purge, "contact", world.dana_contact)
        time.sleep(0.3)
        assert not asked.done()
        decision.commit()
        assert asked.result() == 303
    world.finish()
    assert world.left() == []


def test_a_busy_database_refuses_the_request_and_records_nothing(world: World) -> None:
    with psycopg.connect(world.admin) as busy:
        busy.execute("SELECT 1 FROM ingest.conversations WHERE id = %s FOR UPDATE", (world.other,))
        assert world.purge("contact", world.dana_contact) == 503
    assert world.rows("SELECT 1 FROM core.purges") == []
    assert world.rows("SELECT 1 FROM core.audit_log WHERE action LIKE '%%purge%%'") == []
    assert world.identity(world.dana) == (world.dana_identity, world.dana_contact)


def test_a_purge_request_never_outlasts_what_signal_ingest_waits_for(world: World) -> None:
    """Two waits under the limit each must not add up while the first conversation is locked."""
    chats = [key for (key,) in world.rows("SELECT id FROM ingest.conversations ORDER BY id")]

    def hold(chat: UUID, seconds: float, ready: threading.Event) -> None:
        with psycopg.connect(world.admin) as other:
            other.execute("SELECT 1 FROM ingest.conversations WHERE id = %s FOR SHARE", (chat,))
            ready.set()
            time.sleep(seconds)

    with ThreadPoolExecutor(max_workers=3) as pool:
        for chat, seconds in ((chats[-2], 3.5), (chats[-1], 7)):
            ready = threading.Event()
            pool.submit(hold, chat, seconds, ready)
            assert ready.wait(5)
        asked = pool.submit(world.purge, "contact", world.dana_contact)
        time.sleep(0.5)
        with psycopg.connect(world.admin, **LIMITS) as ingest:
            ingest.execute("SELECT 1 FROM ingest.conversations WHERE id = %s FOR UPDATE", chats[:1])
        assert asked.result() == 503
    assert world.rows("SELECT 1 FROM core.purges") == []


def test_the_owner_sees_the_scope_and_must_confirm_exactly_that(world: World) -> None:
    page = world.page("contact", world.dana_contact)
    for shown in (f"Dana {CANARY}", f"WhatsApp {CANARY}", f"Bridged {CANARY}", "Example team"):
        assert shown in page
    assert "6 messages" in page and "4 items" in page
    assert f'[WA] <bdi class="name">WhatsApp {CANARY}</bdi>' in page
    assert '[WA] <bdi class="name">Example team' not in page
    # Robin wrote her name in his own chat. It has no link to her, so the page lists it (R4).
    assert "Robin Example" in page and "1 matching message" in page
    assert "Not every message could be checked" not in page
    assert "Did you see" not in page

    seen = re.search(r'name="seen" value="(\w+)"', page)
    assert seen is not None
    target = world.dana_contact
    assert world.submit("contact", target, seen=seen[1]) == 422
    assert world.submit("contact", target, seen=seen[1], confirm="yes") == 422
    assert world.submit("contact", target, seen=seen[1], confirm="purge", csrf="wrong") == 403
    assert world.submit("contact", target, seen="0" * 64, confirm="purge") == 409
    assert world.submit("contact", uuid4(), seen=seen[1], confirm="purge") == 404
    assert world.submit("everything", target, seen=seen[1], confirm="purge") == 404
    # The merge the page showed is undone meanwhile, so it now covers less.
    ContactBook(world.admin).undo(world.value("SELECT id FROM ingest.merge_log"))
    assert world.submit("contact", target, seen=seen[1], confirm="purge") == 409
    assert world.rows("SELECT 1 FROM core.purges") == []
    assert world.purge("contact", target) == 303
    assert world.client.get(f"/purge/contact/{target}").status_code == 404
    world.client.cookies.clear()
    assert world.client.get(f"/purge/contact/{target}").status_code == 303


@pytest.mark.parametrize("analyzed", [False, True])
def test_the_page_loads_for_a_large_purge_among_many_other_items(
    world: World, analyzed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    with psycopg.connect(world.admin) as connection:
        for scope, author, first, count in (
            (world.team, world.dana_identity, 1, 40_000),
            (world.other, world.robin_identity, 100_001, 3_000),
        ):
            connection.execute(
                "INSERT INTO ingest.messages (id, conversation_id, author_identity_id, "
                "author_key, sent_ts_ms, sent_at, channel, from_me, kind, writer_revision) "
                "SELECT gen_random_uuid(), %s, %s, %s, n, to_timestamp(n), 'signal', false, "
                "'text', 1 FROM generate_series(%s::bigint, %s::bigint) n",
                (scope, author, str(author), first, first + count - 1),
            )
        for made, linked in (
            (
                "INSERT INTO crm.items (kind, channel, summary, conversation_id, confidence) "
                "SELECT 'ask', 'signal', 'x', %(chat)s, 0.9 FROM generate_series(1, 2000) "
                "RETURNING id",
                "INSERT INTO crm.item_dependencies (item_id, message_id) ",
            ),
            (
                "INSERT INTO knowledge.candidates (kind, subject, body, original_subject, "
                "original_body, conversation_id, confidence) "
                "SELECT 'decision', 'x', 'x', 'x', 'x', %(chat)s, 0.9 "
                "FROM generate_series(1, 2000) RETURNING id",
                "INSERT INTO knowledge.candidate_dependencies (candidate_id, message_id) ",
            ),
        ):
            connection.execute(
                sql.SQL(
                    "WITH made AS ({}), "
                    "owner AS (SELECT id, row_number() OVER () AS place FROM made), "
                    "source AS (SELECT id, row_number() OVER () AS place FROM ingest.messages "
                    "WHERE conversation_id = %(chat)s) "
                    "{} SELECT owner.id, source.id FROM owner JOIN source "
                    "ON source.place BETWEEN owner.place AND owner.place + 9"
                ).format(sql.SQL(made), sql.SQL(linked)),
                {"chat": world.other},
            )
    if analyzed:
        with psycopg.connect(world.admin, autocommit=True) as connection:
            connection.execute("ANALYZE")
    for kind, target in (("contact", world.dana_contact), ("conversation", world.team)):
        page = world.page(kind, target)
        # The counts are there, not the note that replaces them after a timeout.
        assert re.search(r"<li>40\d\d\d messages, ", page) and "took too long" not in page
    monkeypatch.setattr("relance.web.purges.DETAIL_MS", "1")
    assert "Counting these took too long" in world.page("contact", world.dana_contact)
    assert world.submit("contact", world.dana_contact, confirm="purge", seen="0" * 64) == 409
    assert world.purge("contact", world.dana_contact) == 303


@pytest.mark.parametrize("authors", [1, 300])
@pytest.mark.parametrize("analyzed", [False, True])
def test_a_large_group_is_purged_among_many_other_reactions(
    world: World, authors: int, analyzed: bool
) -> None:
    """Every step keeps to the worker's time limit, whatever the planner knows."""
    with psycopg.connect(world.admin) as connection:
        big = world.ingest.enable("big", "group", "Big group", knowledge=True)
        # The first 1000 people write in the group. Some of them, or one, also react and are
        # noted elsewhere, and all of these must stay.
        connection.execute(
            "CREATE TEMP TABLE person AS SELECT n, gen_random_uuid() AS identity, "
            "gen_random_uuid() AS contact FROM generate_series(1, 1000) n"
        )
        connection.execute(
            "INSERT INTO ingest.contacts (id, display_name) "
            "SELECT contact, 'Member ' || n FROM person"
        )
        connection.execute(
            "INSERT INTO ingest.identities (id, contact_id, channel, kind, value) "
            "SELECT identity, contact, 'signal', 'aci', identity::text FROM person"
        )
        for scope, first, count, author in (
            (big, 1, 1000, "n"),
            (world.other, 10_001, 50_000, None),
        ):
            connection.execute(
                sql.SQL(
                    "INSERT INTO ingest.messages (conversation_id, author_identity_id, "
                    "author_key, sent_ts_ms, sent_at, channel, from_me, kind, writer_revision) "
                    "SELECT {}, author, author::text, n, to_timestamp(n), 'signal', false, "
                    "'text', 1 FROM (SELECT line AS n, {} AS author "
                    "FROM generate_series({}, {}) line {}) entry"
                ).format(
                    sql.Literal(scope),
                    sql.SQL("person.identity" if author else "{}::uuid").format(
                        sql.Literal(world.robin_identity)
                    ),
                    sql.Literal(first),
                    sql.Literal(first + count - 1),
                    sql.SQL("JOIN person ON person.n = line" if author else ""),
                )
            )
        connection.execute(
            "INSERT INTO ingest.reactions (message_id, author_key, emoji, reacted_at) "
            "SELECT source.id, person.identity::text, 'x', now() FROM (SELECT id, "
            "row_number() OVER () AS place FROM ingest.messages WHERE conversation_id = %s "
            "AND sent_ts_ms BETWEEN 10001 AND 60000) source "
            "JOIN person ON person.n = 1 + source.place %% %s",
            (world.other, authors),
        )
    if analyzed:
        with psycopg.connect(world.admin, autocommit=True) as connection:
            connection.execute("ANALYZE")
    assert world.purge("conversation", big) == 303
    assert world.purge("contact", world.dana_contact) == 303
    for _ in range(100):
        if not world.step(100):
            break
    assert world.value("SELECT count(*) FROM core.purges WHERE cleared_at IS NULL") == 0
    assert world.value("SELECT sum(failures) FROM core.purges") == 0
    members = "SELECT count(*) FROM ingest.contacts WHERE display_name LIKE 'Member %%'"
    assert world.value(members) == authors
    assert world.value("SELECT count(*) FROM ingest.reactions") == 50_000
    assert world.rows("SELECT 1 FROM ingest.conversations WHERE id = %s", big) == []
    assert world.rows("SELECT 1 FROM ingest.contacts WHERE id = %s", world.dana_contact) == []


def test_a_failing_purge_neither_blocks_the_others_nor_is_given_up(world: World) -> None:
    world.rows(
        "CREATE FUNCTION public.refuse() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN RAISE EXCEPTION 'synthetic'; END $$"
    )
    world.rows(
        "CREATE TRIGGER refuse BEFORE DELETE ON ingest.conversations FOR EACH ROW "
        "WHEN (OLD.type = 'group') EXECUTE FUNCTION public.refuse()"
    )
    assert world.purge("conversation", world.team) == 303
    assert world.purge("contact", world.dana_contact) == 303
    with pytest.raises(psycopg.errors.RaiseException):
        world.collect()
    # One run was enough for the later purge. The failed one waits and says so.
    assert world.rows(
        "SELECT kind, cleared_at IS NULL, failures, retry_at > now() FROM core.purges "
        "ORDER BY requested_at"
    ) == [("conversation", True, 1, True), ("contact", False, 0, False)]
    assert "The last step failed and will be tried again." in world.client.get("/settings").text
    # It is not tried before its time, then waits longer.
    world.collect()
    world.rows("UPDATE core.purges SET retry_at = now() WHERE cleared_at IS NULL")
    with pytest.raises(psycopg.errors.RaiseException):
        world.collect()
    assert world.rows(
        "SELECT failures, retry_at > now() + interval '8 seconds' FROM core.purges "
        "WHERE cleared_at IS NULL"
    ) == [(2, True)]
    world.rows("DROP TRIGGER refuse ON ingest.conversations")
    world.rows("UPDATE core.purges SET retry_at = now() WHERE cleared_at IS NULL")
    world.finish()
    assert world.left() == []


def test_a_purge_that_keeps_failing_slows_neither_collection_nor_other_purges(
    world: World,
) -> None:
    """The jobs run as the worker schedules them, with the waiting taken out."""
    world.rows(
        "CREATE FUNCTION public.refuse() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN RAISE EXCEPTION 'synthetic'; END $$"
    )
    world.rows(
        "CREATE TRIGGER refuse BEFORE DELETE ON ingest.conversations FOR EACH ROW "
        "WHEN (OLD.type = 'group') EXECUTE FUNCTION public.refuse()"
    )
    assert world.purge("conversation", world.team) == 303

    async def run() -> None:
        transport = httpx2.ASGITransport(app=ingest_app(world.ingest, TOKEN))
        reader = IngestReader("http://ingest", TOKEN, transport=transport)
        jobs = build_jobs(world.urls["worker"], reader, crm=False, knowledge=False, keep_days=90)
        collect, purge = jobs[:2]
        worker = Worker(jobs)
        failed = 0
        for turn in range(8):
            world.say(world.robin, f"Turn {turn}", group=None)
            assert await worker.step(collect) == collect.every
            assert worker.states["collect"].failures == 0
            assert ExtractionQueue(world.urls["worker"]).cursor() == world.value(
                "SELECT max(seq) FROM ingest.events"
            )
            if turn == 6:
                assert world.purge("contact", world.dana_contact) == 303
            waited = await worker.step(purge)
            assert waited <= 5
            failed += worker.states["advance_purges"].failures > 0
            if turn < 6:  # the worst case: it is due again at every run
                world.rows("UPDATE core.purges SET retry_at = now()")
        await reader.aclose()
        assert failed >= 6

    asyncio.run(run())
    assert world.rows("SELECT kind, cleared_at IS NULL FROM core.purges ORDER BY requested_at") == [
        ("conversation", True),
        ("contact", False),
    ]


def test_everyone_can_be_purged_from_the_web_pages(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also people who only reacted, and people whose conversations are all disabled."""
    lee = str(uuid4())
    world.ingest.ingest(
        {
            "sourceUuid": lee,
            "sourceName": "Lee Reactor",
            "dataMessage": {
                "timestamp": world.sent + 1,
                "groupInfo": {"groupId": "team", "type": "DELIVER"},
                "reaction": {
                    "emoji": "\U0001f44d",
                    "targetAuthorUuid": world.robin,
                    "targetSentTimestamp": world.value(
                        "SELECT sent_ts_ms FROM ingest.messages WHERE id = %s", world.plain
                    ),
                    "isRemove": False,
                },
            },
        }
    )
    lee_contact = world.identity(lee)[1]
    # Someone of whom only the owner's note is left, as a conversation purge can leave them.
    noted = world.value(
        "INSERT INTO ingest.contacts (display_name) VALUES ('Noted Example') RETURNING id"
    )
    for scope in (world.direct, world.team, world.whatsapp, world.room):
        assert world.ingest.disable(scope)
    # The owner's profile keeps her page, with nothing from the disabled conversations.
    kept = world.client.get(f"/contacts/{world.dana_contact}")
    assert kept.status_code == 200
    assert "/conversations/" not in kept.text and "My answer" not in kept.text
    assert world.client.get(f"/contacts/{lee_contact}").status_code == 404
    for start in ("/settings", "/contacts"):
        assert 'href="/purge/contact"' in world.client.get(start).text

    def offered() -> dict[str, str]:
        found, link = {}, "/purge/contact"
        while True:
            page = world.client.get(link).text
            for name, target in re.findall(
                r'class="name">([^<]+)</bdi></span><a href="/purge/contact/([0-9a-f-]+)"', page
            ):
                assert target not in found
                found[target] = name
            following = re.search(r'href="([^"]+)">Next page', page)
            if following is None:
                return found
            link = following[1]

    monkeypatch.setattr("relance.web.purges.PEOPLE_PAGE", 1)
    # The contact merged into Dana goes with her, so it has no entry of its own.
    assert offered() == {
        str(world.dana_contact): f"Dana {CANARY}",
        str(lee_contact): "Lee Reactor",
        str(noted): "Noted Example",
        str(world.robin_contact): "Robin Example",
    }
    for target in (world.dana_contact, lee_contact, noted):
        assert world.purge("contact", target) == 303
        assert str(target) not in offered()
    world.finish()
    world.traces |= {lee, "Lee Reactor", "Noted Example"}
    assert world.left() == []
    assert offered() == {str(world.robin_contact): "Robin Example"}
    # Robin's messages in the disabled group are not collateral.
    assert world.value(
        "SELECT count(*) FROM ingest.messages WHERE conversation_id = %s", world.team
    )


def test_a_nameless_contact_is_looked_for_by_the_title_of_its_chat(world: World) -> None:
    sender = str(uuid4())
    world.ingest.enable(sender, "direct", "Quillon Example")
    world.sent += 1
    world.ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": world.sent, "message": "Hello"}}
    )
    world.say(world.robin, "Quillon and Jo told me something", group=None)
    page = world.page("contact", world.identity(sender)[1])
    assert "<bdi>quillon</bdi>" in page and "1 matching message" in page


def test_a_purged_conversation_cannot_be_enabled_again_but_a_new_one_can(world: World) -> None:
    assert world.purge("conversation", world.whatsapp) == 303
    assert world.purge("conversation", world.direct) == 303
    csrf = world.sessions.csrf(world.token)
    again = world.client.post(
        f"/settings/{world.whatsapp}/enable", data={"csrf": csrf, "knowledge": "yes"}
    )
    assert again.status_code == 404
    new = world.ingest.enable(world.dana, "direct", "Synthetic new chat")
    assert new != world.direct
    fresh = world.say(world.dana, "A fresh start", group=None)
    world.finish()
    assert world.rows("SELECT id FROM ingest.messages WHERE conversation_id = %s", new) == [
        (fresh,)
    ]


def test_a_direct_whatsapp_chat_with_other_people_keeps_their_messages(world: World) -> None:
    with psycopg.connect(world.admin, row_factory=dict_row) as connection:
        export = parse_export(b"21/12/2025, 09:14 - Robin: Mine to keep\n", date_order="dmy")
        assert isinstance(export, Export)
        import_export(
            connection, world.protector, world.whatsapp, export, digest="1" * 64, owner=None
        )
    page = world.page("contact", world.dana_contact)
    assert re.search(rf"WhatsApp {CANARY}</bdi>: 1 message", page)
    assert world.purge("contact", world.dana_contact) == 303
    world.finish()
    assert (
        world.value(
            "SELECT count(*) FROM ingest.messages WHERE conversation_id = %s", world.whatsapp
        )
        == 1
    )


QUINN = "@whatsapp_quinn:example.test"
ROOM, GROUP = "!direct:example.test", "!group:example.test"


@pytest.mark.parametrize("traces", ["message", "reaction"])
def test_a_bridged_one_to_one_room_goes_whole_with_its_contact(world: World, traces: str) -> None:
    """The room's ID does not name her, and the owner wrote there too."""
    stamp = time.time_ns() // 1_000_000 + 60_000
    everyone = {"quinn": "Quinn Secretname", "robin": "Robin Bridged"}
    hers = Message("$q1", QUINN, stamp, "text", "Hello from Quinn")
    mine = Message("$q2", MATRIX_OWNER, stamp + 1, "text", "My words to Quinn", reply_to="$q1")
    group = world.bridged(
        GROUP,
        "group",
        "Bridged group",
        Message("$g1", QUINN, stamp, "text", "Quinn in the group"),
        Message("$g2", "@whatsapp_robin:example.test", stamp + 1, "text", "R", reply_to="$g1"),
        Message("$g3", MATRIX_OWNER, stamp + 2, "text", "Mine stays here"),
        Redaction("$unknown"),
        **everyone,
    )
    room = world.bridged(
        ROOM,
        "direct",
        "Quinn Secretname",
        *([hers, mine] if traces == "message" else [mine]),
        **everyone,
    )
    identity, contact = world.identity(author_value(world.protector, QUINN))
    answer = world.value(
        "SELECT id FROM ingest.messages WHERE conversation_id = %s AND from_me", room
    )
    if traces == "reaction":
        world.rows(
            "INSERT INTO ingest.reactions (message_id, author_key, emoji, reacted_at) "
            "VALUES (%s, %s, 'x', now())",
            answer,
            str(identity),
        )
    # Made from the owner's words alone, so only the conversation ties it to her.
    made = world.derive(room, [answer], "Told Quinn")
    world.approve(room, made)
    world.deliver()

    page = world.page("contact", contact)
    whole = page.split("Whole conversations")[1].split("</ul>")[0]
    assert "Quinn Secretname" in whole and "Bridged group" not in whole
    assert world.purge("contact", contact) == 303
    # The room is closed at once. Its bridge can still deliver, and nothing of that is kept.
    world.follow(ROOM, Message("$q3", QUINN, stamp + 5, "text", "Later"), Redaction("$q1"))
    world.finish()
    world.traces = {
        "Secretname",
        "Told Quinn",
        "told-quinn",
        author_value(world.protector, QUINN),
        ROOM,
        *map(str, (room, identity, contact, answer, made["item"], made["candidate"])),
        *(f"$q{number}" for number in (1, 2, 3)),
        "$g1",
    }
    assert world.left() == []
    assert world.rows(
        "SELECT entry.event_id, message.quote_lost FROM ingest.bridge_events entry "
        "LEFT JOIN ingest.messages message ON message.id = entry.message_id "
        "WHERE entry.conversation_id = %s ORDER BY entry.event_id",
        group,
    ) == [("$g2", True), ("$g3", False), ("$unknown", None)]
    # The group goes on. She is someone new there, and an edit of a purged message is ignored.
    world.follow(
        GROUP,
        Edit("$g4", QUINN, stamp + 6, "$g1", "text", "Edited"),
        Message("$g5", QUINN, stamp + 7, "text", "Again"),
        quinn="Quinn Again",
    )
    assert (
        world.value("SELECT count(*) FROM ingest.messages WHERE conversation_id = %s", group) == 3
    )
    assert world.identity(author_value(world.protector, QUINN))[0] != identity


def test_a_bridge_read_that_is_repeated_does_not_bring_back_a_purged_person(world: World) -> None:
    """One room fails, so the position is not saved and the others are read again."""
    server, broken = Homeserver(), "!broken:example.test"
    server.names = {QUINN: "Quinn Secretname", "@whatsapp_robin:example.test": "Robin Bridged"}
    group = world.bridged(GROUP, "group", "Bridged group")
    world.bridged(broken, "group", "Another group")
    stamp = time.time_ns() // 1_000_000 + 60_000
    robin = "@whatsapp_robin:example.test"
    hers = server.message(GROUP, QUINN, "SECRET old text", stamp)
    withdrawn = server.message(GROUP, QUINN, "SECRET withdrawn", stamp + 1)
    answer = {"m.relates_to": {"m.in_reply_to": {"event_id": hers}}}
    reply = server.message(GROUP, robin, "Robin stays", stamp + 2, **answer)
    edit = server.edit(GROUP, QUINN, hers, "SECRET edit", stamp + 3)
    server.redact(GROUP, withdrawn, stamp + 4, QUINN)
    # More than one response holds, so the adapter has to ask for this room's history.
    for number in range(101):
        server.message(broken, robin, f"Number {number}", stamp + number)
    failing = True

    def answers(request: httpx2.Request) -> httpx2.Response:
        if failing and request.url.path == f"{API}/rooms/{broken}/messages":
            return httpx2.Response(502)
        return server.handle(request)

    async def read() -> None:
        reader = MatrixReader(ORIGIN, TOKEN, transport=httpx2.MockTransport(answers))
        try:
            await sync_once(reader, world.bridge())
        finally:
            await reader.close()

    def linked() -> dict[str, bool]:
        return dict(
            world.rows(
                "SELECT event_id, message_id IS NOT NULL FROM ingest.bridge_events "
                "WHERE conversation_id = %s",
                group,
            )
        )

    world.rows("UPDATE ingest.bridge_cursor SET since = 's0'")
    with pytest.raises(BridgeUnavailable):
        asyncio.run(read())
    identity, contact = world.identity(author_value(world.protector, QUINN))
    assert linked() == {hers: True, withdrawn: True, reply: True, edit: True}
    world.traces = {
        "SECRET",
        "Secretname",
        author_value(world.protector, QUINN),
        *map(str, (identity, contact)),
    }
    assert world.purge("contact", contact) == 303
    with pytest.raises(BridgeUnavailable):
        asyncio.run(read())
    world.finish()
    # Only the random IDs of events that can still be read again are left.
    assert world.left() == []
    assert linked() == {hers: False, withdrawn: False, reply: True, edit: False}
    with pytest.raises(BridgeUnavailable):
        asyncio.run(read())
    world.finish()
    assert linked() == {hers: False, withdrawn: False, reply: True, edit: False}

    failing = False
    asyncio.run(read())
    world.finish()
    world.traces |= {hers + '"', withdrawn + '"', edit + '"'}
    assert world.left() == []
    assert linked() == {reply: True}
    assert [row["text"] for row in world.ingest.messages(group, 100) or []] == ["Robin stays"]
    # What she writes from now on is new.
    server.message(GROUP, QUINN, "A new message", stamp + 200)
    asyncio.run(read())
    assert world.identity(author_value(world.protector, QUINN))[0] != identity


def test_a_purge_keeps_no_event_id_once_the_bridge_has_caught_up(world: World) -> None:
    stamp = time.time_ns() // 1_000_000 + 60_000
    group = world.bridged(
        GROUP, "group", "Bridged group", Message("$q1", QUINN, stamp, "text", "Hi"), quinn="Quinn"
    )
    assert world.purge("contact", world.identity(author_value(world.protector, QUINN))[1]) == 303
    world.collect()
    assert world.rows("SELECT 1 FROM ingest.bridge_events WHERE conversation_id = %s", group) == []


def test_a_bridged_direct_room_with_other_people_keeps_their_messages(world: World) -> None:
    stamp = time.time_ns() // 1_000_000 + 60_000
    room = world.bridged(
        ROOM,
        "direct",
        "Shared room",
        Message("$q1", QUINN, stamp, "text", "From Quinn"),
        Message("$q2", "@whatsapp_robin:example.test", stamp + 1, "text", "From Robin"),
        quinn="Quinn Example",
        robin="Robin Bridged",
    )
    contact = world.identity(author_value(world.protector, QUINN))[1]
    assert re.search(r"Shared room</bdi>: 1 message", world.page("contact", contact))
    assert world.purge("contact", contact) == 303
    world.finish()
    assert world.rows(
        "SELECT chat.enabled, contact.display_name FROM ingest.messages message "
        "JOIN ingest.conversations chat ON chat.id = message.conversation_id "
        "JOIN ingest.identities identity ON identity.id = message.author_identity_id "
        "JOIN ingest.contacts contact ON contact.id = identity.contact_id "
        "WHERE chat.id = %s",
        room,
    ) == [(True, "Robin Bridged")]


@pytest.mark.parametrize("stepped", [False, True])
def test_a_running_extraction_leaves_nothing_of_a_purged_contact(
    world: World, stepped: bool
) -> None:
    """The model saw her message as context for Robin's. Its answer comes after the request."""
    world.rows("DELETE FROM core.extraction_pending")
    world.sent = time.time_ns() // 1_000_000
    world.say(world.dana, f"Could you send the {CANARY} survey?")
    world.collect()
    world.rows("DELETE FROM core.extraction_pending")
    world.say(world.robin, "Could you send the cardboard survey?", mentions=[{"uuid": str(OWNER)}])
    world.collect()
    world.rows("UPDATE core.extraction_pending SET last_activity_at = now() - interval '1 hour'")
    made: list[Written] = []

    async def run() -> None:
        transport = httpx2.ASGITransport(app=ingest_app(world.ingest, TOKEN))
        reader = IngestReader("http://ingest", TOKEN, transport=transport)
        extractor = simulated(world.admin, reader, world.protector, crm=True, knowledge=True)
        leases, writer = Leases(world.admin), ProposalWriter(world.admin)
        lease = leases.claim(world.team)
        assert lease is not None and len(lease.jobs) == 1
        read = await extractor._read(lease)
        await reader.aclose()
        assert read is not None
        window, output = read
        assert CANARY in json.dumps(window.prompt)
        assert output.items
        assert world.purge("contact", world.dana_contact) == 303
        if stepped:
            while world.step(100):
                pass
            with pytest.raises(StaleSources):
                writer.commit(lease, window, output.model_dump())
        else:
            made.append(writer.commit(lease, window, output.model_dump()))

    asyncio.run(run())
    assert stepped or made[0].items == 1
    world.finish()
    assert world.left() == []


def test_the_labelled_set_loses_its_copies(world: World, tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    labelling = Labelling(world.admin, world.protector, LabelFile(checkout))
    with psycopg.connect(world.admin, row_factory=dict_row) as connection:
        view = labelling.view(connection, world.team, world.shared, world.shared)
        values = dict.fromkeys(FIELDS, "") | {"digest": view.digest}
        labelling.save(connection, world.team, world.shared, world.shared, values)
    copy = checkout / "data" / "eval" / "labelled.jsonl"
    assert CANARY in copy.read_text()
    assert world.purge("contact", world.dana_contact) == 303
    world.finish()
    labelling.reconcile()
    assert copy.read_text() == ""


def test_roles_can_only_ask_for_or_advance_a_purge(world: World) -> None:
    refused = {
        "web": (
            "SELECT core.advance_purge(1)",
            "DELETE FROM ingest.messages",
            "INSERT INTO core.purges (kind, conversation_ids, contact_ids, identity_ids, "
            "member_ids) VALUES ('contact', '{}', '{}', '{}', '{}')",
            "SELECT contact_ids FROM core.purges",
            "SELECT core.postpone_purge()",
        ),
        "worker": (
            "SELECT core.web_request_purge('contact', gen_random_uuid(), '')",
            "SELECT * FROM core.web_purge_scope('contact', gen_random_uuid())",
            "SELECT * FROM core.web_purge_contacts(0, 1)",
            "SELECT id FROM core.purges",
            "DELETE FROM ingest.messages",
            "DELETE FROM crm.items",
        ),
        "vault": (
            "SELECT core.advance_purge(1)",
            "SELECT core.web_request_purge('contact', gen_random_uuid(), '')",
        ),
    }
    for role, statements in refused.items():
        for statement in statements:
            with (
                psycopg.connect(world.urls[role]) as connection,
                pytest.raises(psycopg.errors.InsufficientPrivilege),
            ):
                connection.execute(statement.encode())
