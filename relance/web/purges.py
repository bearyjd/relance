"""Show what a purge would remove and where the name stays, then record the owner's decision.

The worker does the removing. Nothing here deletes a row.
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, LiteralString
from uuid import UUID

from psycopg.errors import LockNotAvailable, QueryCanceled
from psycopg.rows import DictRow

from relance.db.fields import FieldProtector, InvalidProtectedField

from .contacts import Connection
from .merges import folded, match_key, readable, when

KINDS = ("contact", "conversation")
DETAIL_MS = "2500"
READ_MS = "5000"  # the limit of Sessions.authorized_read
SCAN_SECONDS = 4
SCAN_MESSAGES = 20_000
SCAN_BATCH = 200
SCAN_BODY_BYTES = 262_144
PEOPLE_PAGE = 100
MAX_NAMES = 50

# Rows are found from the messages through an index, never by testing each row in Relance.
COUNTS = """
    WITH source AS (SELECT id FROM ingest.messages WHERE conversation_id = ANY(%(chats)s)
                       OR author_identity_id = ANY(%(identities)s)),
    item AS (
        SELECT id FROM crm.items WHERE conversation_id = ANY(%(chats)s)
            OR identity_id = ANY(%(identities)s)
        UNION
        SELECT link.item_id FROM crm.item_source_privacy link
          JOIN ingest.messages message ON message.id = link.message_id
         WHERE message.conversation_id = ANY(%(chats)s)
            OR message.author_identity_id = ANY(%(identities)s)
        UNION
        SELECT link.item_id FROM crm.item_classification_sources link
          JOIN ingest.messages message ON message.id = link.message_id
         WHERE message.conversation_id = ANY(%(chats)s)
            OR message.author_identity_id = ANY(%(identities)s)),
    candidate AS (
        SELECT id FROM knowledge.candidates WHERE conversation_id = ANY(%(chats)s)
            OR identity_id = ANY(%(identities)s)
        UNION
        SELECT link.candidate_id FROM knowledge.candidate_source_privacy link
          JOIN ingest.messages message ON message.id = link.message_id
         WHERE message.conversation_id = ANY(%(chats)s)
            OR message.author_identity_id = ANY(%(identities)s))
    SELECT (SELECT count(*) FROM source) AS messages,
           (SELECT count(*) FROM item) AS items,
           (SELECT count(*) FROM candidate) AS candidates,
           (SELECT count(*) FROM knowledge.notes note
             WHERE note.origin <> 'candidate' AND (note.conversation_id = ANY(%(chats)s)
                OR note.contact_id = ANY(%(contacts)s))) AS notes
"""
SHARED = """
    SELECT chat.title, chat.channel, count(*) AS messages FROM ingest.messages message
      JOIN ingest.conversations chat ON chat.id = message.conversation_id
     WHERE message.author_identity_id = ANY(%(identities)s) AND chat.id <> ALL(%(chats)s)
     GROUP BY chat.id ORDER BY chat.title, chat.id
"""
# Only people nobody would miss elsewhere go with a conversation.
PEOPLE = """
    SELECT contact.display_name FROM ingest.contacts contact
     WHERE contact.id IN (
         SELECT identity.contact_id FROM ingest.identities identity
           JOIN ingest.messages message ON message.author_identity_id = identity.id
          WHERE message.conversation_id = ANY(%(chats)s)
     ) AND NOT EXISTS (
         SELECT 1 FROM ingest.identities identity
           JOIN ingest.messages message ON message.author_identity_id = identity.id
          WHERE identity.contact_id = contact.id AND message.conversation_id <> ALL(%(chats)s))
     ORDER BY contact.display_name, contact.id LIMIT %(limit)s
"""
# Parts of a name that are also common words. As a first name they are looked for all the same.
PARTICLES = frozenset({"al", "da", "de", "di", "do", "du", "el", "la", "le"})
APOSTROPHES = str.maketrans("\u2018\u2019\u02bc", "'''")


class PurgeUnavailable(LookupError):
    """The contact or conversation does not exist, or is being purged already."""


class PurgeChanged(RuntimeError):
    """The purge would now cover something other than what the owner saw."""


class PurgeBusy(RuntimeError):
    """Other work held the conversations for too long. Nothing was recorded."""


@dataclass(frozen=True)
class PurgePage:
    kind: str
    name: str = field(repr=False)
    seen: str
    counts: DictRow | None  # None when counting took too long
    whole: list[DictRow] = field(repr=False)  # conversations that go completely
    # Conversations that keep other people's messages, and names that go with a conversation.
    # None when listing them took too long.
    shared: list[DictRow] | None = field(repr=False)
    people: list[str] | None = field(repr=False)
    terms: list[str] = field(repr=False)
    skipped: list[str] = field(repr=False)  # parts of the names that were not looked for
    matches: list[DictRow] = field(repr=False)
    incomplete: bool


def fold(text: str) -> str:
    """Text as names are compared: without case, invisible characters or spacing."""
    text = text.casefold() if text.isascii() else folded(text)
    return " ".join(text.split()).translate(APOSTROPHES)


def name_terms(names: Iterable[str]) -> tuple[list[str], list[str]]:
    """What to look for, and what not: each part of a name, as people rarely write all of it."""
    terms: dict[str, None] = {}
    skipped: dict[str, None] = {}
    for name in names:
        key = fold(name) if match_key(name) else ""
        if not any(character.isalpha() for character in key):
            terms.update({key: None} if key else {})  # a phone number or an emoji
            continue
        spaced = (c if c in ".'" or unicodedata.category(c)[0] in "LMN" else " " for c in key)
        parts = [part for part in (p.strip(".'") for p in "".join(spaced).split()) if part]
        used = [
            part
            for place, part in enumerate(parts)
            if len(part) > 1 and (place == 0 or part not in PARTICLES)
        ]
        # Initials, or a name whose parts are one character each, only mean something together.
        terms.update(dict.fromkeys(used or [key, "".join(parts)]))
        skipped.update(dict.fromkeys(part for part in parts if part not in used))
    return list(terms), [part for part in skipped if part not in terms]


def matcher(terms: list[str]) -> re.Pattern[str]:
    # Whole words, except in scripts that write names and other words without spaces. Those
    # start at U+0E00 here, and may also touch a name in another script.
    letter = r"[^\W_\u0e00-\U0010ffff]"
    return re.compile(
        "|".join(
            rf"(?<!{letter}){re.escape(term)}(?!{letter})"
            if ord(max(term)) < 0x0E00
            else re.escape(term)
            for term in terms
        )
    )


def attempt(
    connection: Connection, query: LiteralString, values: dict[str, Any]
) -> list[DictRow] | None:
    """Read something the page can do without. None when it takes longer than DETAIL_MS."""
    try:
        with connection.transaction():
            connection.execute("SELECT set_config('statement_timeout', %s, true)", (DETAIL_MS,))
            rows = connection.execute(query, values).fetchall()
            connection.execute("SELECT set_config('statement_timeout', %s, true)", (READ_MS,))
            return rows
    except QueryCanceled:  # the savepoint also restores the timeout
        return None


class Purges:
    def __init__(self, protector: FieldProtector) -> None:
        self._protector = protector

    def contacts(self, connection: Connection, page: int) -> tuple[list[DictRow], bool]:
        """One page of everyone who can be purged, and whether more follow."""
        rows = connection.execute(
            "SELECT id, display_name, whatsapp FROM core.web_purge_contacts(%s, %s)",
            ((page - 1) * PEOPLE_PAGE, PEOPLE_PAGE + 1),
        ).fetchall()
        people = [
            {
                "id": row["id"],
                "name": readable(row["display_name"]).strip() or "Unnamed",
                "channel": "whatsapp" if row["whatsapp"] else "signal",
            }
            for row in rows[:PEOPLE_PAGE]
        ]
        return people, len(rows) > PEOPLE_PAGE

    def page(self, connection: Connection, kind: str, target: UUID) -> PurgePage:
        scope = connection.execute(
            "SELECT contact_ids, identity_ids, conversation_ids, seen "
            "FROM core.web_purge_scope(%s, %s)",
            (kind, target),
        ).fetchone()
        if scope is None:
            raise PurgeUnavailable
        parameters = {
            "contacts": scope["contact_ids"],
            "identities": scope["identity_ids"],
            "chats": scope["conversation_ids"],
        }
        whole = connection.execute(
            "SELECT id, title, type, channel FROM ingest.conversations WHERE id = ANY(%(chats)s) "
            "ORDER BY title, id",
            parameters,
        ).fetchall()
        counts = attempt(connection, COUNTS, parameters)
        shared = attempt(connection, SHARED, parameters) if kind == "contact" else []
        titles = [chat["title"] for chat in whole if chat["type"] == "direct"]
        people: list[str] | None = []
        if kind == "conversation":
            title = whole[0]["title"]
            found = attempt(connection, PEOPLE, {**parameters, "limit": MAX_NAMES + 1})
            people = None if found is None else [row["display_name"] for row in found]
            names = [*titles, *(people or [])[:MAX_NAMES]]
        else:
            owned = connection.execute(
                "SELECT display_name FROM ingest.contacts WHERE id = ANY(%(contacts)s) "
                "ORDER BY id = %(target)s DESC, display_name, id",
                {**parameters, "target": target},
            ).fetchall()
            title = owned[0]["display_name"]
            names = [*(row["display_name"] for row in owned), *titles]
        terms, skipped = name_terms(names)
        # A group's title is a phrase, not a person, so its words say nothing alone.
        if kind == "conversation" and not titles and match_key(title):
            terms = list(dict.fromkeys([fold(title), *terms]))
        matches, incomplete = self._mentions(connection, terms, parameters)
        return PurgePage(
            kind,
            readable(title).strip() or "Unnamed",
            scope["seen"],
            counts[0] if counts else None,
            whole,
            shared,
            None if people is None else [readable(name) for name in people[:MAX_NAMES]],
            terms,
            skipped,
            matches,
            incomplete or people is None or len(people) > MAX_NAMES,
        )

    def _mentions(
        self, connection: Connection, terms: list[str], scope: dict[str, list[UUID]]
    ) -> tuple[list[DictRow], bool]:
        """Count the messages that stay and hold one of the terms, by conversation."""
        if not terms:
            return [], False
        pattern = matcher(terms)
        deadline = monotonic() + SCAN_SECONDS
        chats = connection.execute(
            "SELECT id, title, channel FROM ingest.conversations "
            "WHERE enabled AND id <> ALL(%(chats)s) ORDER BY title, id",
            scope,
        ).fetchall()
        found: list[DictRow] = []
        scanned, incomplete = 0, False
        for chat in chats:
            count = 0
            before: tuple[int, UUID] | None = None
            while True:
                if monotonic() >= deadline or scanned >= SCAN_MESSAGES:
                    incomplete = True
                    break
                # Consent is read with each batch. The page shows no text, only a count.
                rows = attempt(
                    connection,
                    """
                    SELECT message.id, message.sent_ts_ms, message.key_version,
                           CASE WHEN octet_length(message.body_enc) <= %(bytes)s
                                THEN message.body_enc END AS body
                      FROM ingest.messages message
                      JOIN ingest.conversations chat ON chat.id = message.conversation_id
                     WHERE chat.id = %(chat)s AND chat.enabled AND message.body_enc IS NOT NULL
                       AND (message.author_identity_id IS NULL
                            OR message.author_identity_id <> ALL(%(identities)s))
                       AND (%(stamp)s::bigint IS NULL
                            OR (message.sent_ts_ms, message.id) < (%(stamp)s, %(last)s))
                     ORDER BY message.sent_ts_ms DESC, message.id DESC LIMIT %(batch)s
                    """,
                    {
                        "bytes": SCAN_BODY_BYTES,
                        "chat": chat["id"],
                        "identities": scope["identities"],
                        "stamp": before[0] if before else None,
                        "last": before[1] if before else None,
                        "batch": SCAN_BATCH,
                    },
                )
                if rows is None:
                    incomplete = True
                    break
                for row in rows:
                    try:
                        if row["body"] is None:
                            raise InvalidProtectedField
                        body = self._protector.reveal(
                            "message", row["id"], row["body"], key_version=row["key_version"]
                        )
                    except InvalidProtectedField:
                        incomplete = True
                        continue
                    count += pattern.search(fold(body)) is not None
                scanned += len(rows)
                if len(rows) < SCAN_BATCH:
                    break
                before = (rows[-1]["sent_ts_ms"], rows[-1]["id"])
            if count:
                found.append({**chat, "messages": count})
        return found, incomplete

    def record(self, connection: Connection, kind: str, target: UUID, seen: str) -> None:
        try:
            # For the whole request, as it keeps each conversation it has locked while it waits for
            # the next. Signal ingest gives up on one after 5 s and loses the message.
            connection.execute("SET LOCAL statement_timeout = '4s'")
            row = connection.execute(
                "SELECT core.web_request_purge(%s, %s, %s) AS answer", (kind, target, seen)
            ).fetchone()
        except (LockNotAvailable, QueryCanceled):
            raise PurgeBusy from None
        answer = None if row is None else row["answer"]
        if answer == "gone":
            raise PurgeUnavailable
        if answer == "changed":
            raise PurgeChanged
        if answer != "accepted":
            raise RuntimeError("The purge was not recorded")

    def running(self, connection: Connection) -> list[DictRow]:
        rows = connection.execute(
            "SELECT kind, requested_at, cleared_at IS NOT NULL AS cleared, "
            "failures > 0 AS failing FROM core.purges ORDER BY requested_at, id"
        ).fetchall()
        return [{**row, "requested_at": when(row["requested_at"])} for row in rows]
