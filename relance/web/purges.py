"""Show what a purge would remove and where the name stays, then record the owner's decision.

The worker does the removing. Nothing here deletes a row.
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from time import monotonic
from uuid import UUID

from psycopg.errors import LockNotAvailable
from psycopg.rows import DictRow

from relance.db.fields import FieldProtector, InvalidProtectedField

from .contacts import Connection
from .merges import match_key, readable, when

KINDS = ("contact", "conversation")
SCAN_SECONDS = 4
SCAN_MESSAGES = 20_000
SCAN_BATCH = 200
SCAN_BODY_BYTES = 262_144
MAX_NAMES = 50

COUNTS = """
    WITH source AS (SELECT id FROM ingest.messages WHERE conversation_id = ANY(%(chats)s)
                       OR author_identity_id = ANY(%(identities)s))
    SELECT (SELECT count(*) FROM source) AS messages,
           (SELECT count(*) FROM crm.items item
             WHERE item.conversation_id = ANY(%(chats)s) OR item.identity_id = ANY(%(identities)s)
                OR EXISTS (SELECT 1 FROM crm.item_source_privacy link
                             JOIN source ON source.id = link.message_id
                            WHERE link.item_id = item.id)) AS items,
           (SELECT count(*) FROM knowledge.candidates candidate
             WHERE candidate.conversation_id = ANY(%(chats)s)
                OR candidate.identity_id = ANY(%(identities)s)
                OR EXISTS (SELECT 1 FROM knowledge.candidate_source_privacy link
                             JOIN source ON source.id = link.message_id
                            WHERE link.candidate_id = candidate.id)) AS candidates,
           (SELECT count(*) FROM knowledge.notes note
             WHERE note.origin <> 'candidate' AND (note.conversation_id = ANY(%(chats)s)
                OR note.contact_id = ANY(%(contacts)s))) AS notes
"""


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
    counts: DictRow
    whole: list[DictRow] = field(repr=False)  # conversations that go completely
    shared: list[DictRow] = field(repr=False)  # conversations that keep other people's messages
    people: list[str] = field(repr=False)  # names that go with a conversation
    terms: list[str] = field(repr=False)
    matches: list[DictRow] = field(repr=False)
    incomplete: bool


def fold(text: str) -> str:
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).casefold())


def name_terms(names: Iterable[str]) -> list[str]:
    """What to look for: each part of a name, since people rarely write all of it."""
    terms: dict[str, None] = {}
    for name in names:
        key = match_key(name)
        parts = [part.strip(".,'\"()") for part in key.split()]
        long = [part for part in parts if len(part) > 2]
        terms.update(dict.fromkeys(long or ([key] if key else [])))
    return list(terms)


def matcher(terms: list[str]) -> re.Pattern[str]:
    # Whole words, except in scripts that write names and other words without spaces.
    return re.compile(
        "|".join(
            rf"(?<!\w){re.escape(term)}(?!\w)" if ord(max(term)) < 0x0E00 else re.escape(term)
            for term in terms
        )
    )


class Purges:
    def __init__(self, protector: FieldProtector) -> None:
        self._protector = protector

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
            "SELECT id, title, type FROM ingest.conversations WHERE id = ANY(%(chats)s) "
            "ORDER BY title, id",
            parameters,
        ).fetchall()
        shared = connection.execute(
            "SELECT chat.title, count(*) AS messages FROM ingest.messages message "
            "JOIN ingest.conversations chat ON chat.id = message.conversation_id "
            "WHERE message.author_identity_id = ANY(%(identities)s) "
            "AND chat.id <> ALL(%(chats)s) GROUP BY chat.id ORDER BY chat.title, chat.id",
            parameters,
        ).fetchall()
        counts = connection.execute(COUNTS, parameters).fetchone()
        if counts is None:
            raise RuntimeError("Could not count what a purge removes")
        names = [
            row["display_name"]
            for row in connection.execute(
                # Only people nobody would miss elsewhere go with a conversation.
                """
                SELECT contact.id, contact.display_name FROM ingest.contacts contact
                 WHERE contact.id = ANY(%(contacts)s) OR (
                     EXISTS (
                         SELECT 1 FROM ingest.identities identity
                           JOIN ingest.messages message
                             ON message.author_identity_id = identity.id
                          WHERE identity.contact_id = contact.id
                            AND message.conversation_id = ANY(%(chats)s)
                     ) AND NOT EXISTS (
                         SELECT 1 FROM ingest.identities identity
                           JOIN ingest.messages message
                             ON message.author_identity_id = identity.id
                          WHERE identity.contact_id = contact.id
                            AND message.conversation_id <> ALL(%(chats)s)))
                 ORDER BY contact.id = %(target)s DESC, contact.display_name, contact.id
                 LIMIT %(limit)s
                """,
                {**parameters, "target": target, "limit": MAX_NAMES + 1},
            ).fetchall()
        ]
        sought = names[:MAX_NAMES]
        if kind == "conversation":
            title = whole[0]["title"]
            terms = name_terms(sought)
            # A group's title is a phrase, not a person, so its words say nothing alone.
            extra = name_terms([title]) if whole[0]["type"] == "direct" else [match_key(title)]
            terms = list(dict.fromkeys([*filter(None, extra), *terms]))
        else:
            title = names[0]
            terms = name_terms(sought)
        matches, incomplete = self._mentions(connection, terms, parameters)
        return PurgePage(
            kind,
            readable(title).strip() or "Unnamed",
            scope["seen"],
            counts,
            whole,
            shared,
            [readable(name) for name in sought] if kind == "conversation" else [],
            terms,
            matches,
            incomplete or len(names) > MAX_NAMES,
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
            "SELECT id, title FROM ingest.conversations WHERE enabled AND id <> ALL(%(chats)s) "
            "ORDER BY title, id",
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
                rows = connection.execute(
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
                ).fetchall()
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
                found.append({"id": chat["id"], "title": chat["title"], "messages": count})
        return found, incomplete

    def request(self, connection: Connection, kind: str, target: UUID, seen: str) -> None:
        try:
            row = connection.execute(
                "SELECT core.web_request_purge(%s, %s, %s) AS answer", (kind, target, seen)
            ).fetchone()
        except LockNotAvailable:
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
            "SELECT kind, requested_at, cleared_at IS NOT NULL AS cleared FROM core.purges "
            "ORDER BY requested_at, id"
        ).fetchall()
        return [{**row, "requested_at": when(row["requested_at"])} for row in rows]
