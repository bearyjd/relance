"""Suggest that a WhatsApp contact and a Signal contact are one person. Only the owner merges.

Names are chosen by senders, so a matching name is a hint and never evidence. Each side also
carries marks a sender cannot choose (our own reference and the time we first saw them), so two
people using one name stay apart on screen. Nothing changes until the owner confirms one pair.
"""

import unicodedata
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from uuid import UUID

from psycopg.rows import DictRow

from relance.channels import channel_tag
from relance.ingest.identity import ContactBook, ContactConflict, lock_contacts

from .contacts import Connection

SHOWN = 50
# What ingest calls a sender who gave no name. It says nothing about who they are.
UNNAMED = "signal contact"
# Characters that draw nothing but are not format or control characters.
BLANK = (
    (0x034F, 0x034F),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x2800, 0x2800),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFFA0, 0xFFA0),
    (0xE0000, 0xE0FFF),
)


def _hidden(character: str) -> bool:
    if unicodedata.category(character) in {"Cc", "Cf", "Cn", "Co", "Cs"}:
        return True
    return any(low <= ord(character) <= high for low, high in BLANK)


# Chooses how an emoji is drawn. Common in real names, and it cannot hide or reorder text.
PRESENTATION = "\ufe0e\ufe0f"


def readable(name: str) -> str:
    """The name with every invisible or reordering character spelled out."""
    return "".join(f"[U+{ord(c):04X}]" if _hidden(c) and c not in PRESENTATION else c for c in name)


def folded(text: str) -> str:
    """Text without case, compatibility forms, invisible characters or extra spacing."""
    plain = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).casefold())
    kept = "".join(" " if c.isspace() else c for c in plain if c.isspace() or not _hidden(c))
    return " ".join(kept.split())


def match_key(name: str) -> str:
    """What two names must share. Empty when the name cannot support a suggestion."""
    key = folded(name)
    return "" if key == UNNAMED else key


def when(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


@dataclass(frozen=True)
class Mark:
    """What tells identities apart when their names do not."""

    ref: str  # from our own random identity id
    first_seen: datetime  # our clock, not the time a sender put on a message
    conversations: list[tuple[UUID, str, int]] = field(repr=False)  # id, title, messages

    @property
    def seen(self) -> str:
        return when(self.first_seen)


@dataclass(frozen=True)
class Side:
    contact: UUID
    name: str = field(repr=False)  # readable
    key: str = field(repr=False)
    identities: frozenset[UUID]
    mark: Mark
    hidden: bool  # the name holds characters that do not show


@dataclass(frozen=True)
class Suggestion:
    whatsapp: Side  # merged into the Signal contact
    signal: Side
    namesakes: int  # Signal contacts using this name, this one included
    order: int  # this one's place among them, by when we first saw each


@dataclass(frozen=True)
class MergePage:
    suggestions: list[Suggestion] = field(repr=False)
    waiting: int  # suggestions beyond the ones shown
    kept_apart: set[UUID]  # WhatsApp contacts with notes or VIP status
    merges: list[DictRow] = field(repr=False)


def _identities(connection: Connection) -> list[DictRow]:
    """Every identity, once for each enabled conversation it has written in."""
    # Held to the end of the transaction, so consent cannot be withdrawn halfway.
    scope = [
        row["id"]
        for row in connection.execute(
            "SELECT id FROM ingest.conversations WHERE enabled ORDER BY id FOR SHARE"
        ).fetchall()
    ]
    return connection.execute(
        """
        SELECT identity.id, identity.contact_id, identity.channel, identity.first_seen,
               contact.display_name, conversation.id AS conversation_id, conversation.title,
               seen.messages
          FROM ingest.identities identity
          JOIN ingest.contacts contact ON contact.id = identity.contact_id
          LEFT JOIN (
              SELECT author_identity_id, conversation_id, count(*) AS messages
                FROM ingest.messages WHERE conversation_id = ANY(%s)
               GROUP BY author_identity_id, conversation_id
          ) seen ON seen.author_identity_id = identity.id
          LEFT JOIN ingest.conversations conversation ON conversation.id = seen.conversation_id
        """,
        (scope,),
    ).fetchall()


def _mark(rows: list[DictRow]) -> Mark:
    """Marks for one person's identities, named after the earliest of them."""
    first = min(rows, key=lambda row: (row["first_seen"], row["id"]))
    titles: dict[UUID, str] = {}
    counts: dict[UUID, int] = {}
    for row in rows:
        scope = row["conversation_id"]
        if scope is not None:
            # An identity writes only in conversations of its own channel.
            titles[scope] = channel_tag(row["channel"]) + readable(row["title"])
            counts[scope] = counts.get(scope, 0) + row["messages"]
    return Mark(
        first["id"].hex[-8:],
        first["first_seen"],
        [
            (scope, titles[scope], counts[scope])
            for scope in sorted(titles, key=lambda s: (titles[s], s))
        ],
    )


def _contact_mark(rows: list[DictRow]) -> Mark:
    """A contact's mark: every conversation, but the reference and date of its Signal identities
    if it has any, so that an import merged into it cannot change which namesake it looks like."""
    own = [row for row in rows if row["channel"] == "signal"] or rows
    return replace(_mark(own), conversations=_mark(rows).conversations)


def _sides(rows: list[DictRow]) -> tuple[list[Side], list[Side]]:
    """Contacts visible in an enabled conversation: those on Signal, and those on WhatsApp only."""
    contacts: dict[UUID, list[DictRow]] = {}
    for row in rows:
        contacts.setdefault(row["contact_id"], []).append(row)
    signal: list[Side] = []
    whatsapp: list[Side] = []
    for contact, owned in contacts.items():
        visible = [row for row in owned if row["conversation_id"] is not None]
        if not visible:
            continue
        name = visible[0]["display_name"]
        on_signal = any(row["channel"] == "signal" for row in visible)
        side = Side(
            contact,
            readable(name),
            match_key(name),
            frozenset(row["id"] for row in owned),
            _contact_mark(owned),
            readable(name) != name,
        )
        if on_signal:
            signal.append(side)
        elif all(row["channel"] == "whatsapp" for row in owned):
            whatsapp.append(side)
    return signal, whatsapp


def _suggestions(connection: Connection, rows: list[DictRow]) -> list[Suggestion]:
    signal, whatsapp = _sides(rows)
    named: dict[str, list[Side]] = {}
    for side in signal:
        if side.key:
            named.setdefault(side.key, []).append(side)
    dismissed = {
        frozenset((row["first_identity_id"], row["second_identity_id"]))
        for row in connection.execute(
            "SELECT first_identity_id, second_identity_id FROM ingest.merge_dismissals"
        ).fetchall()
    }
    found = []
    for other in whatsapp:
        matches = sorted(
            named.get(other.key, []), key=lambda side: (side.mark.first_seen, side.contact)
        )
        for order, side in enumerate(matches, 1):
            if any(
                frozenset((mine, theirs)) in dismissed
                for mine in side.identities
                for theirs in other.identities
            ):
                continue
            found.append(Suggestion(other, side, len(matches), order))
    # Oldest first: names that arrive later cannot push earlier suggestions off the page.
    return sorted(
        found,
        key=lambda pair: (
            max(pair.signal.mark.first_seen, pair.whatsapp.mark.first_seen),
            pair.signal.mark.first_seen,
            pair.signal.contact,
            pair.whatsapp.contact,
        ),
    )


class Merges:
    def __init__(self, book: ContactBook) -> None:
        self._book = book

    def page(self, connection: Connection) -> MergePage:
        rows = _identities(connection)
        found = _suggestions(connection, rows)
        shown = found[:SHOWN]
        kept = connection.execute(
            "SELECT contact_id FROM knowledge.notes WHERE contact_id = ANY(%(ids)s) "
            "UNION SELECT contact_id FROM crm.contact_prefs "
            "WHERE contact_id = ANY(%(ids)s) AND vip",
            {"ids": [pair.whatsapp.contact for pair in shown]},
        ).fetchall()
        merges = connection.execute(
            """
            SELECT log.id, log.merged_at, log.moved_identity_ids,
                   source.display_name AS source_name,
                   target.display_name AS target_name, target.id AS target_id
              FROM ingest.merge_log log
              JOIN ingest.contacts source ON source.id = log.source_contact_id
              JOIN ingest.contacts target ON target.id = log.target_contact_id
             WHERE log.undone_at IS NULL AND EXISTS (
                SELECT 1 FROM ingest.identities identity
                JOIN ingest.messages message ON message.author_identity_id = identity.id
                JOIN ingest.conversations conversation
                  ON conversation.id = message.conversation_id
                 WHERE identity.id = ANY(log.moved_identity_ids) AND conversation.enabled
             )
             ORDER BY log.id DESC
            """
        ).fetchall()
        for merge in merges:
            merge["source_name"] = readable(merge["source_name"])
            merge["target_name"] = readable(merge["target_name"])
            merge["merged"] = when(merge["merged_at"])
            moved = set(merge["moved_identity_ids"])
            source = [row for row in rows if row["id"] in moved]
            target = [
                row
                for row in rows
                if row["contact_id"] == merge["target_id"] and row["id"] not in moved
            ]
            merge["source"] = _mark(source) if source else None
            merge["target"] = _contact_mark(target) if target else None
        return MergePage(
            shown, len(found) - len(shown), {row["contact_id"] for row in kept}, merges
        )

    def _offered(self, connection: Connection, whatsapp: UUID, signal: UUID) -> Suggestion:
        """Lock the pair, then require that it is still suggested."""
        lock_contacts(connection, whatsapp, signal)
        for pair in _suggestions(connection, _identities(connection)):
            if (pair.whatsapp.contact, pair.signal.contact) == (whatsapp, signal):
                return pair
        raise ContactConflict("That suggestion is no longer available")

    def confirm(self, connection: Connection, whatsapp: UUID, signal: UUID) -> None:
        self._offered(connection, whatsapp, signal)
        self._book.merge(whatsapp, signal, transaction=connection)

    def dismiss(self, connection: Connection, whatsapp: UUID, signal: UUID) -> None:
        pair = self._offered(connection, whatsapp, signal)
        for mine in pair.signal.identities:
            for theirs in pair.whatsapp.identities:
                connection.execute(
                    "INSERT INTO ingest.merge_dismissals (first_identity_id, second_identity_id) "
                    "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    sorted((mine, theirs)),
                )

    def undo(self, connection: Connection, merge_id: int) -> None:
        self._book.undo(merge_id, transaction=connection)
