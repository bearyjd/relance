"""Default-deny storage for bridged rooms, under the same locks as Signal ingest."""

from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import DictRow

from relance.db.fields import FieldProtector

from .matrix_events import Edit, Event, Message, Redaction
from .store import EPOCH, IngestStore, append_event, deleted_for_everyone

# The first event written takes the lock every ingest writer needs, until commit. Signal ingest
# gives up after 5 s and does not get its message again, so a catch-up must not hold it for long.
BATCH = 50


@dataclass(frozen=True)
class Room:
    conversation: UUID
    enabled: bool
    since_ms: int  # nothing written before the conversation was last enabled is stored


def author_value(protector: FieldProtector, sender: str) -> str:
    """A bridge user ID holds a phone number, so only a keyed digest of it is stored."""
    return protector.digest("bridge_user", sender)


def _room(row: DictRow) -> Room:
    enabled_at = row["enabled_at"]
    since = 0 if enabled_at is None else (enabled_at - EPOCH) // timedelta(milliseconds=1)
    return Room(row["id"], row["enabled"], since)


class MatrixStore(IngestStore):
    def __init__(
        self,
        database_url: str,
        protector: FieldProtector,
        owner: UUID,
        own: Set[str],
        bots: Set[str],
    ) -> None:
        super().__init__(database_url, protector, owner)
        self.own = frozenset(own)
        self.bots = frozenset(bots)

    def cursor(self) -> str | None:
        with self._connect() as connection:
            row = connection.execute("SELECT since FROM ingest.bridge_cursor").fetchone()
            return None if row is None else row["since"]

    def save_cursor(self, since: str) -> None:
        # Counting the reads tells a purge which events can no longer be read again.
        with self._connect() as connection:
            connection.execute(
                "UPDATE ingest.bridge_cursor SET since = %s, reads = reads + 1", (since,)
            )

    def rooms(self) -> dict[str, Room]:
        """The rooms the owner configured, including disabled ones, which still take deletes."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, external_id, enabled, enabled_at FROM ingest.conversations "
                "WHERE channel = 'whatsapp' AND starts_with(external_id, '!')"
            ).fetchall()
        return {row["external_id"]: _room(row) for row in rows}

    def new_senders(self, room_id: str, events: Sequence[Event]) -> list[str]:
        """Who would be stored for the first time, so that only their names are looked up."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, enabled, enabled_at FROM ingest.conversations "
                "WHERE channel = 'whatsapp' AND external_id = %s AND enabled",
                (room_id,),
            ).fetchone()
            if row is None:
                return []
            since = _room(row).since_ms
            senders = {
                event.sender
                for event in events
                if isinstance(event, Message)
                and event.stamp >= since
                and event.sender not in self.own
            }
            return sorted(
                sender
                for sender in senders
                if connection.execute(
                    "SELECT 1 FROM ingest.identities "
                    "WHERE channel = 'whatsapp' AND kind = 'wa_jid' AND value = %s",
                    (author_value(self._protector, sender),),
                ).fetchone()
                is None
            )

    def apply(self, room_id: str, events: Sequence[Event], names: Mapping[str, str]) -> None:
        """Apply one room's events in order, a batch per transaction. Replaying changes nothing."""
        for start in range(0, len(events), BATCH):
            self._apply_batch(room_id, events[start : start + BATCH], names)

    def _apply_batch(self, room_id: str, events: Sequence[Event], names: Mapping[str, str]) -> None:
        with self._connect() as connection:
            # Held to commit: consent cannot be withdrawn while these are written. It is read
            # again for every batch, so disabling a room stops a long catch-up.
            row = connection.execute(
                "SELECT id, enabled, enabled_at FROM ingest.conversations "
                "WHERE channel = 'whatsapp' AND external_id = %s FOR UPDATE",
                (room_id,),
            ).fetchone()
            if row is None or not room_id.startswith("!"):
                return
            room = _room(row)
            for event in events:
                if isinstance(event, Redaction):
                    self._redact(connection, room, event)
                elif room.enabled and event.stamp >= room.since_ms:
                    if self._linked(connection, room.conversation, event.event_id) is not None:
                        continue
                    if isinstance(event, Edit):
                        self._apply_edit(connection, room.conversation, event)
                    else:
                        self._add(connection, room.conversation, event, names)

    @staticmethod
    def _linked(
        connection: psycopg.Connection[DictRow], conversation: UUID, event_id: str
    ) -> DictRow | None:
        return connection.execute(
            "SELECT message_id FROM ingest.bridge_events "
            "WHERE conversation_id = %s AND event_id = %s",
            (conversation, event_id),
        ).fetchone()

    @staticmethod
    def _link(
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        event_id: str,
        message: UUID | None,
    ) -> None:
        connection.execute(
            "INSERT INTO ingest.bridge_events (conversation_id, event_id, message_id, reads) "
            "SELECT %s, %s, %s, reads FROM ingest.bridge_cursor ON CONFLICT DO NOTHING",
            (conversation, event_id, message),
        )

    def _message(
        self, connection: psycopg.Connection[DictRow], conversation: UUID, event_id: str
    ) -> DictRow | None:
        linked = self._linked(connection, conversation, event_id)
        if linked is None or linked["message_id"] is None:
            return None
        return connection.execute(
            "SELECT m.id, m.from_me, m.author_key, m.sent_ts_ms, m.kind, m.erased_at, "
            "m.erased_reason, i.value "
            "FROM ingest.messages m LEFT JOIN ingest.identities i ON i.id = m.author_identity_id "
            "WHERE m.id = %s",
            (linked["message_id"],),
        ).fetchone()

    def _redact(
        self, connection: psycopg.Connection[DictRow], room: Room, event: Redaction
    ) -> None:
        # Redacting an edit erases the whole message: no earlier text is kept to go back to.
        message = self._message(connection, room.conversation, event.target)
        if message is not None and not deleted_for_everyone(message):
            self._erase(
                connection,
                room.conversation,
                message["id"],
                message["author_key"],
                message["sent_ts_ms"],
            )
        if room.enabled:
            self._link(connection, room.conversation, event.target, None)

    def _apply_edit(
        self, connection: psycopg.Connection[DictRow], conversation: UUID, event: Edit
    ) -> None:
        message = self._message(connection, conversation, event.target)
        if message is None or message["erased_at"] is not None or message["kind"] != event.kind:
            return
        if message["from_me"]:
            written_by_sender = event.sender in self.own
        else:
            written_by_sender = message["value"] == author_value(self._protector, event.sender)
        if written_by_sender and self._replace_body(
            connection, conversation, message["id"], event.stamp, event.body
        ):
            self._link(connection, conversation, event.event_id, message["id"])

    def _identity(
        self, connection: psycopg.Connection[DictRow], sender: str, name: str | None
    ) -> UUID:
        value = author_value(self._protector, sender)
        row = connection.execute(
            "UPDATE ingest.identities SET last_seen = now() "
            "WHERE channel = 'whatsapp' AND kind = 'wa_jid' AND value = %s RETURNING id",
            (value,),
        ).fetchone()
        if row is not None:
            return UUID(str(row["id"]))
        contact, identity = uuid4(), uuid4()
        label = (name or "").encode("utf-8", "replace").decode("utf-8")[:200].replace("\x00", "")
        connection.execute(
            "INSERT INTO ingest.contacts (id, display_name) VALUES (%s, %s)",
            (contact, label or "WhatsApp contact"),
        )
        connection.execute(
            "INSERT INTO ingest.identities (id, contact_id, channel, kind, value) "
            "VALUES (%s, %s, 'whatsapp', 'wa_jid', %s)",
            (identity, contact, value),
        )
        return identity

    def _add(
        self,
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        event: Message,
        names: Mapping[str, str],
    ) -> None:
        from_me = event.sender in self.own
        identity = (
            None if from_me else self._identity(connection, event.sender, names.get(event.sender))
        )
        author_key = "me" if identity is None else str(identity)
        quoted = (
            None
            if event.reply_to is None
            else self._message(connection, conversation, event.reply_to)
        )
        if quoted is not None and deleted_for_everyone(quoted):
            quoted = None
        message = uuid4()
        # Two events can share an author and a millisecond. The ordinal keeps both.
        connection.execute(
            "INSERT INTO ingest.messages (id, conversation_id, channel, from_me, "
            "author_identity_id, author_key, sent_ts_ms, sent_at, dedupe_ordinal, kind, "
            "body_enc, key_version, quote_author_key, quote_ts_ms, quote_lost, mentions_me, "
            "writer_revision) "
            "SELECT %s, %s, 'whatsapp', %s, %s, %s, %s, %s, "
            "COALESCE(max(dedupe_ordinal) + 1, 0), %s, %s, %s, %s, %s, %s, %s, 4 "
            "FROM ingest.messages "
            "WHERE conversation_id = %s AND author_key = %s AND sent_ts_ms = %s",
            (
                message,
                conversation,
                from_me,
                identity,
                author_key,
                event.stamp,
                EPOCH + timedelta(milliseconds=event.stamp),
                event.kind,
                self._protector.protect("message", message, event.body),
                self._protector.key_version,
                None if quoted is None else quoted["author_key"],
                None if quoted is None else quoted["sent_ts_ms"],
                quoted is None and event.reply_to is not None,
                event.mentions_me,
                conversation,
                author_key,
                event.stamp,
            ),
        )
        self._link(connection, conversation, event.event_id, message)
        append_event(connection, "message.created", conversation, message)
