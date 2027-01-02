"""The owner's people: a list, a page each, and what the owner keeps about them."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import LiteralString
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.rows import DictRow

from relance.crm.items import source_revisions
from relance.crm.people import Person, Profile, day, due_on, latest, week_of
from relance.db import audit
from relance.extraction.schedule import ZONE
from relance.ingest.store import IngestStore

Connection = psycopg.Connection[DictRow]

RECENT_DAYS = 90
# How long "later" on a person's page puts them off.
LATER = timedelta(days=7)
# Silence after which the next message starts a new exchange.
QUIET = timedelta(days=1)
LATEST = 5
# An item whose sources were deleted for everyone, or cannot be found, is not shown.
ITEM_VISIBLE = """NOT item.source_redacted AND NOT EXISTS (
    SELECT 1 FROM crm.item_source_privacy link
    LEFT JOIN ingest.messages source ON source.id = link.message_id
     AND source.conversation_id = conversation.id
    WHERE link.item_id = item.id AND (source.id IS NULL OR source.erased_reason = 'remote')
)"""


def utc_now() -> datetime:
    return datetime.now(UTC)


class ContactUnavailable(LookupError):
    """The contact has no visible enabled conversation."""


@dataclass(frozen=True)
class Facts:
    """Computed from their direct chats. Messages deleted for everyone do not count."""

    last_theirs: datetime | None = None
    last_mine: datetime | None = None
    recent: int = 0  # messages either way in the last RECENT_DAYS
    theirs_started: int = 0  # exchanges in the last year, by who wrote first
    mine_started: int = 0
    due: date | None = None


@dataclass(frozen=True)
class ContactPage:
    contact: DictRow = field(repr=False)
    conversations: list[DictRow] = field(repr=False)
    notes: list[DictRow] = field(repr=False)
    items: list[DictRow] = field(default_factory=list, repr=False)
    # The conversations they wrote in: only those take a VIP setting or a note.
    authored: list[DictRow] = field(default_factory=list, repr=False)
    profile: Profile = field(default_factory=Profile)
    # Profiles of contacts merged into this one that are not the one shown.
    merged: list[Profile] = field(default_factory=list, repr=False)
    facts: Facts = field(default_factory=Facts)
    messages: list[DictRow] = field(default_factory=list, repr=False)
    # Who they are to the lists: waiting, due, when last talked with.
    person: Person | None = None
    # Their latest message as the page was drawn: "we talked" and "later" answer no further.
    seen: datetime | None = None
    # A link that opens their Signal chat and sends nothing.
    signal: str = field(default="", repr=False)


@dataclass
class _Follow:
    """What was answered or put off outside the chats, for one person."""

    settled: bool = False
    later_on: date | None = None
    ignored: bool = False
    since: datetime | None = None
    last_theirs: datetime | None = None


def _follow(connection: Connection, only: UUID | None = None) -> dict[UUID, _Follow]:
    return {
        row["contact_id"]: _Follow(
            row["settled"],
            row["later_on"],
            row["ignored"],
            row["waiting_since"],
            row["theirs_sent"],
        )
        for row in connection.execute(
            "SELECT contact_id, settled, later_on, ignored, waiting_since, theirs_sent "
            "FROM crm.follow_people() WHERE %(only)s::uuid IS NULL OR contact_id = %(only)s",
            {"only": only},
        ).fetchall()
    }


def _talked(connection: Connection) -> dict[UUID, datetime]:
    return {
        row["contact_id"]: row["talked_at"]
        for row in connection.execute(
            "SELECT contact_id, talked_at FROM crm.follow_ups WHERE talked_at IS NOT NULL"
        ).fetchall()
    }


def _snoozed(connection: Connection, today: date) -> dict[UUID, tuple[datetime, date | None]]:
    return {
        row["contact_id"]: (row["upto"], row["until"])
        for row in connection.execute("SELECT * FROM crm.follow_snoozed(%s)", (today,)).fetchall()
    }


def _person(
    contact: UUID,
    name: str,
    vip: bool,
    profile: Profile,
    seen: "_Traffic",
    follow: _Follow,
    talked: datetime | None,
    snoozed: tuple[datetime, date | None] | None,
    open_items: int,
    today: date,
) -> Person:
    # A talk counts as the owner's latest word for when they are next due.
    due = due_on(profile, seen.theirs, latest(seen.mine, talked), today, follow.later_on)
    until, kept = None, False
    if snoozed is not None:
        upto, day_back = snoozed
        kept = follow.since is not None and follow.since <= upto
        if day_back is not None:
            if follow.last_theirs is not None and follow.last_theirs <= upto:
                until = day_back
    return Person(
        contact,
        name,
        vip,
        profile,
        seen.theirs,
        seen.mine,
        open_items,
        due,
        follow.settled,
        follow.since,
        talked,
        until,
        follow.ignored,
        kept,
    )


def _profiles(connection: Connection) -> dict[UUID, Profile]:
    rows = connection.execute(
        "SELECT contact_id, tier, company, role, met, tags, notes, cadence_days, next_on, "
        "circle, they_help, i_help FROM crm.contact_profiles"
    ).fetchall()
    return {row.pop("contact_id"): Profile(**{**row, "tags": tuple(row["tags"])}) for row in rows}


def _merged(connection: Connection, owners: set[UUID]) -> Callable[[UUID], list[UUID]]:
    """Return the contacts merged into one and left without identities, latest merge first."""
    sources: dict[UUID, list[UUID]] = {}
    for row in connection.execute(
        "SELECT source_contact_id, target_contact_id FROM ingest.merge_log "
        "WHERE undone_at IS NULL ORDER BY id DESC"
    ).fetchall():
        if row["source_contact_id"] not in owners:
            sources.setdefault(row["target_contact_id"], []).append(row["source_contact_id"])

    def found(contact: UUID) -> list[UUID]:
        seen = [contact]
        for current in seen:  # grows while it is read
            seen += [source for source in sources.get(current, []) if source not in seen]
        return seen[1:]

    return found


def _shown(
    contact: UUID, profiles: dict[UUID, Profile], merged: list[UUID]
) -> tuple[Profile, list[Profile]]:
    """Their own profile, else the latest merged one; and the other filled ones."""
    kept = [profiles[source] for source in merged if source in profiles]
    kept = [profile for profile in kept if profile.filled]
    own = profiles.get(contact)
    if own is None:
        own = kept.pop(0) if kept else Profile()
    return own, [profile for profile in kept if profile != own]


@dataclass
class _Traffic:
    theirs: datetime | None = None
    mine: datetime | None = None
    recent: int = 0


def _traffic(
    connection: Connection,
    direct: dict[UUID, set[UUID]],
    identities: dict[UUID, set[UUID]],
    now: datetime,
) -> dict[UUID, _Traffic]:
    """Each person's direct chats: when each side last wrote, and how much lately."""
    chats = sorted({chat for owned in direct.values() for chat in owned})
    rows: dict[UUID, list[DictRow]] = {}
    for row in connection.execute(
        """
        -- A sender sets the time, so none counts as later than when it was stored.
        SELECT conversation_id, author_identity_id, from_me,
               max(least(sent_at, stored_at, now())) AS last,
               count(*) FILTER (WHERE sent_at >= %s) AS recent
          FROM ingest.messages
         WHERE conversation_id = ANY(%s) AND erased_reason IS DISTINCT FROM 'remote'
         GROUP BY conversation_id, author_identity_id, from_me
        """,
        (now - timedelta(days=RECENT_DAYS), chats),
    ).fetchall():
        rows.setdefault(row["conversation_id"], []).append(row)
    found = {}
    for contact, owned in direct.items():
        traffic = found[contact] = _Traffic()
        for row in (row for chat in owned for row in rows.get(chat, [])):
            if row["from_me"]:
                traffic.mine = max(traffic.mine or row["last"], row["last"])
            elif row["author_identity_id"] in identities.get(contact, ()):
                traffic.theirs = max(traffic.theirs or row["last"], row["last"])
            else:
                continue
            traffic.recent += row["recent"]
    return found


class Contacts:
    def __init__(
        self, store: IngestStore | None = None, *, clock: Callable[[], datetime] = utc_now
    ) -> None:
        self._store = store  # reads and opens message text
        self._clock = clock

    def today(self) -> date:
        return day(self._clock())

    def render_index[T](self, connection: Connection, draw: Callable[[list[Person]], T]) -> T:
        """Everyone with a message in an enabled conversation, or a filled profile."""
        # Held to the end of the transaction: no purge or disabling happens while this is drawn.
        direct_ids = {
            row["id"]
            for row in connection.execute(
                "SELECT id, type FROM ingest.conversations WHERE enabled ORDER BY id FOR SHARE"
            ).fetchall()
            if row["type"] == "direct"
        }
        visible: set[UUID] = set()
        direct: dict[UUID, set[UUID]] = {}
        for row in connection.execute(
            "SELECT contact_id, conversation_id FROM ingest.web_person_chats(NULL)"
        ).fetchall():
            visible.add(row["contact_id"])
            if row["conversation_id"] in direct_ids:
                direct.setdefault(row["contact_id"], set()).add(row["conversation_id"])
        identities: dict[UUID, set[UUID]] = {}
        for row in connection.execute("SELECT id, contact_id FROM ingest.identities").fetchall():
            identities.setdefault(row["contact_id"], set()).add(row["id"])
        profiles = _profiles(connection)
        merged = _merged(connection, set(identities))
        everyone = visible | set(profiles) | set(identities)
        shown = {contact: _shown(contact, profiles, merged(contact))[0] for contact in everyone}
        # A record merged away is reached through the one it was merged into.
        absorbed = {source for contact in everyone for source in merged(contact)}
        listed = [
            contact
            for contact in everyone - absorbed
            if contact in visible or shown[contact].filled
        ]
        items = {
            row["contact_id"]: row["open"]
            for row in connection.execute(
                sql.SQL(
                    """
                SELECT identity.contact_id, count(*) AS open
                  FROM crm.items item
                  JOIN ingest.identities identity ON identity.id = item.identity_id
                  JOIN ingest.conversations conversation ON conversation.id = item.conversation_id
                 WHERE conversation.enabled AND item.status IN ('open', 'snoozed')
                   AND {}
                 GROUP BY identity.contact_id
                    """
                ).format(sql.SQL(ITEM_VISIBLE))
            ).fetchall()
        }
        now = self._clock()
        traffic = _traffic(connection, direct, identities, now)
        # Who needs no reply or was put off.
        follow = _follow(connection)
        talked = _talked(connection)
        snoozed = _snoozed(connection, self.today())
        people = []
        for row in connection.execute(
            "SELECT contact.id, contact.display_name, COALESCE(pref.vip, false) AS vip "
            "FROM ingest.contacts contact "
            "LEFT JOIN crm.contact_prefs pref ON pref.contact_id = contact.id "
            # A purge empties the name before it removes the rest.
            "WHERE contact.id = ANY(%s) AND contact.display_name <> ''",
            (listed,),
        ).fetchall():
            contact, profile = row["id"], shown[row["id"]]
            people.append(
                _person(
                    contact,
                    row["display_name"],
                    row["vip"],
                    profile,
                    traffic.get(contact, _Traffic()),
                    follow.get(contact, _Follow()),
                    latest(*(talked.get(each) for each in (contact, *merged(contact)))),
                    snoozed.get(contact),
                    items.get(contact, 0),
                    day(now),
                )
            )
        return draw(people)

    def render[T](
        self, connection: Connection, contact: UUID, draw: Callable[[ContactPage], T]
    ) -> T:
        connection.execute("SELECT ingest.web_lock_contacts(%s)", ([contact],))
        authored = {
            row["conversation_id"]: row["authored"]
            for row in connection.execute(
                "SELECT conversation_id, authored FROM ingest.web_person_chats(%s)", (contact,)
            ).fetchall()
        }
        scope = connection.execute(
            "SELECT id, title, channel, type, knowledge_enabled FROM ingest.conversations "
            "WHERE enabled AND id = ANY(%s) ORDER BY type, id LIMIT 50 FOR SHARE",
            (list(authored),),
        ).fetchall()
        person = connection.execute(
            "SELECT contact.id, contact.display_name, COALESCE(pref.vip, false) AS vip "
            "FROM ingest.contacts contact "
            "LEFT JOIN crm.contact_prefs pref ON pref.contact_id = contact.id "
            "WHERE contact.id = %s AND contact.display_name <> ''",
            (contact,),
        ).fetchone()
        if person is None:
            raise ContactUnavailable
        owned = {
            row["id"]
            for row in connection.execute(
                "SELECT id FROM ingest.identities WHERE contact_id = %s", (contact,)
            ).fetchall()
        }
        owners = {
            row["contact_id"]
            for row in connection.execute(
                "SELECT DISTINCT contact_id FROM ingest.identities"
            ).fetchall()
        }
        profiles = _profiles(connection)
        family = _merged(connection, owners)(contact)
        profile, merged = _shown(contact, profiles, family)
        if not scope and not profile.filled and contact not in profiles:
            raise ContactUnavailable
        ids = [row["id"] for row in scope]
        notes = connection.execute(
            """
            SELECT note.subject, note.body, note.conversation_id FROM knowledge.notes note
             WHERE NOT note.source_redacted AND (
                   (note.contact_id = %(contact)s AND note.origin IN ('web', 'command')
                    AND (note.conversation_id IS NULL OR note.conversation_id = ANY(%(scope)s)))
                OR (note.origin = 'candidate' AND note.conversation_id = ANY(%(consented)s)
                    AND EXISTS (SELECT 1 FROM knowledge.candidates candidate
                                 WHERE candidate.id = note.candidate_id
                                   AND candidate.identity_id = ANY(%(identities)s))
                    AND EXISTS (SELECT 1 FROM knowledge.candidate_source_privacy history
                                 WHERE history.candidate_id = note.candidate_id)
                    AND NOT EXISTS (
                        SELECT 1 FROM knowledge.candidate_source_privacy history
                          LEFT JOIN ingest.messages source ON source.id = history.message_id
                           AND source.conversation_id = note.conversation_id
                         WHERE history.candidate_id = note.candidate_id
                           AND (source.id IS NULL OR (source.body_enc IS NULL
                                AND source.erased_reason IS DISTINCT FROM 'retention')))))
             ORDER BY note.created_at DESC, note.id LIMIT 50
            """,
            {
                "contact": contact,
                "scope": ids,
                "consented": [row["id"] for row in scope if row["knowledge_enabled"]],
                "identities": list(owned),
            },
        ).fetchall()
        items = connection.execute(
            sql.SQL(
                """
            SELECT item.id, item.ref, item.kind, item.channel, item.summary, item.status,
                   item.updated_at, item.maybe_done, conversation.title,
                   conversation.id AS conversation_id
              FROM crm.items item
              JOIN ingest.identities identity ON identity.id = item.identity_id
              JOIN ingest.conversations conversation ON conversation.id = item.conversation_id
             WHERE identity.contact_id = %s AND conversation.id = ANY(%s)
               AND conversation.enabled AND {}
             ORDER BY item.status IN ('open', 'snoozed') DESC, item.updated_at DESC, item.ref
             LIMIT 50
                """
            ).format(sql.SQL(ITEM_VISIBLE)),
            (contact, ids),
        ).fetchall()
        revisions = source_revisions(connection, [row["id"] for row in items])
        for item in items:
            item["source_revision"] = revisions.get(item.pop("id"), "")
        channels = {row["id"]: row["channel"] for row in scope}
        for note in notes:
            note["channel"] = channels.get(note.pop("conversation_id", None))
        direct = [row for row in scope if row["type"] == "direct"]
        now = self._clock()
        chats = {row["id"] for row in direct}
        seen = _traffic(connection, {contact: chats}, {contact: owned}, now)[contact]
        started = self._started(connection, list(chats), owned, now)
        talked = _talked(connection)
        # Read before the messages, so one that arrives meanwhile is never counted as seen.
        follow = _follow(connection, contact).get(contact, _Follow())
        current = _person(
            contact,
            person["display_name"],
            person["vip"],
            profile,
            seen,
            follow,
            latest(*(talked.get(each) for each in (contact, *family))),
            _snoozed(connection, day(now)).get(contact),
            sum(item["status"] in ("open", "snoozed") for item in items),
            day(now),
        )
        facts = Facts(
            seen.theirs,
            seen.mine,
            seen.recent,
            started.get(False, 0),
            started.get(True, 0),
            current.due,
        )
        by_title = sorted(scope, key=lambda row: row["title"])
        return draw(
            ContactPage(
                person,
                by_title,
                notes,
                items,
                [row for row in by_title if authored.get(row["id"])],
                profile,
                merged,
                facts,
                self._latest(connection, direct),
                current,
                follow.last_theirs,
                self._signal_link(connection, contact, direct),
            )
        )

    def _signal_link(self, connection: Connection, contact: UUID, direct: list[DictRow]) -> str:
        """Signal's own link to a chat by phone number. Opening it sends nothing.

        Only a number Signal gave for them is used, and only if they have an enabled direct chat.
        """
        if self._store is None or not any(row["channel"] == "signal" for row in direct):
            return ""
        found = connection.execute(
            "SELECT * FROM ingest.web_signal_number(%s)", (contact,)
        ).fetchone()
        if found is None:
            return ""
        number = self._store.number(
            found["identity_id"], found["number_enc"], key_version=found["key_version"]
        )
        return "" if number is None else f"https://signal.me/#p/{number}"

    def now(self) -> datetime:
        return self._clock()

    def reconnect(self, connection: Connection) -> UUID | None:
        """This week's person to get back in touch with, picking one if none is picked yet.

        Run in a transaction of its own: it locks the contact it picks.
        """
        found = connection.execute(
            "SELECT crm.reconnect(%s, %s) AS contact_id",
            (week_of(self.today()), self._clock()),
        ).fetchone()
        return None if found is None or found["contact_id"] is None else found["contact_id"]

    def dismiss_reconnect(self, connection: Connection, contact: UUID) -> None:
        connection.execute(
            "SELECT crm.web_dismiss_reconnect(%s, %s)", (week_of(self.today()), contact)
        )

    def suggest(self, connection: Connection, contact: UUID) -> str:
        """Queue a suggested message for Note to Self, and say what came of it."""
        row = connection.execute("SELECT is_on FROM core.model_switch").fetchone()
        if row is None or not row["is_on"]:
            return "off"
        row = connection.execute(
            "SELECT crm.web_request_suggestion(%s) AS code", (contact,)
        ).fetchone()
        if row is None or row["code"] == "unknown":
            raise ContactUnavailable
        return str(row["code"])

    def set_circle(self, connection: Connection, contact: UUID, circle: str) -> None:
        self._done(connection, "SELECT crm.web_set_circle(%s, %s) AS done", (contact, circle))

    def talked(self, connection: Connection, contact: UUID, seen: datetime | None) -> None:
        self._done(
            connection,
            "SELECT crm.web_talked(%s, %s, %s) AS done",
            (contact, self._clock(), seen),
        )

    def later(self, connection: Connection, contact: UUID, seen: datetime | None) -> None:
        self._done(
            connection,
            "SELECT crm.web_later(%s, %s, %s) AS done",
            (contact, self.today() + LATER, seen),
        )

    @staticmethod
    def _done(connection: Connection, query: LiteralString, values: tuple[object, ...]) -> None:
        row = connection.execute(query, values).fetchone()
        if row is None or not row["done"]:
            raise ContactUnavailable

    def _started(
        self, connection: Connection, chats: list[UUID], owned: set[UUID], now: datetime
    ) -> dict[bool, int]:
        """Who wrote first after a quiet day, over the last year. Keyed by `from_me`."""
        rows = connection.execute(
            """
            SELECT from_me, count(*) AS exchanges FROM (
                SELECT from_me, sent_at, lag(sent_at) OVER (
                           PARTITION BY conversation_id ORDER BY sent_ts_ms, id) AS before
                  FROM ingest.messages
                 WHERE conversation_id = ANY(%s) AND erased_reason IS DISTINCT FROM 'remote'
                   AND (from_me OR author_identity_id = ANY(%s))
            ) ordered
             WHERE sent_at >= %s AND (before IS NULL OR sent_at - before >= %s)
             GROUP BY from_me
            """,
            (chats, list(owned), now - timedelta(days=365), QUIET),
        ).fetchall()
        return {row["from_me"]: row["exchanges"] for row in rows}

    def _latest(self, connection: Connection, direct: list[DictRow]) -> list[DictRow]:
        """The newest messages of their direct chats, read as the conversation page reads them."""
        if self._store is None:
            return []
        found = []
        for chat in direct:
            for message in self._store.messages(chat["id"], LATEST, transaction=connection) or []:
                message["sent_at"] = message["sent_at"].astimezone(ZONE)
                found.append({**message, "channel": chat["channel"]})
        found.sort(key=lambda message: message["sent_at"])
        return found[-LATEST:]

    def contact_for_number(self, connection: Connection, ref: int) -> UUID:
        """Whose page the short link in a follow-up list opens."""
        found = connection.execute(
            "SELECT contact_id FROM crm.follow_ups WHERE ref = %s", (ref,)
        ).fetchone()
        if found is None:
            raise ContactUnavailable
        return UUID(str(found["contact_id"]))

    def save_profile(self, connection: Connection, contact: UUID, profile: Profile) -> None:
        saved = connection.execute(
            "SELECT crm.web_save_profile(%s, %s::integer, %s, %s, %s, %s::text[], %s, "
            "%s::integer, %s::date) AS saved",
            (
                contact,
                profile.tier,
                profile.company,
                profile.role,
                profile.met,
                list(profile.tags),
                profile.notes,
                profile.cadence_days,
                profile.next_on,
            ),
        ).fetchone()
        if saved is None or not saved["saved"]:
            raise ContactUnavailable
        self._done(
            connection,
            "SELECT crm.web_save_help(%s, %s, %s) AS done",
            (contact, profile.they_help, profile.i_help),
        )

    def contact_for_item(self, connection: Connection, ref: int) -> UUID:
        if not 1 <= ref <= 2**63 - 1:
            raise ContactUnavailable
        current = connection.execute(
            "SELECT identity.contact_id FROM crm.items item "
            "JOIN ingest.identities identity ON identity.id = item.identity_id "
            "WHERE item.ref = %s",
            (ref,),
        ).fetchone()
        if current is None:
            raise ContactUnavailable
        contact = UUID(str(current["contact_id"]))
        connection.execute("SELECT ingest.web_lock_contacts(%s)", ([contact],))
        visible = connection.execute(
            """
            SELECT 1 FROM crm.items item
              JOIN ingest.identities identity ON identity.id = item.identity_id
              JOIN ingest.conversations conversation ON conversation.id = item.conversation_id
             WHERE item.ref = %s AND identity.contact_id = %s AND conversation.enabled
               AND NOT item.source_redacted AND NOT EXISTS (
                   SELECT 1 FROM crm.item_source_privacy link
                   LEFT JOIN ingest.messages source ON source.id = link.message_id
                    AND source.conversation_id = conversation.id
                   WHERE link.item_id = item.id
                     AND (source.id IS NULL OR source.erased_reason = 'remote')
               )
             FOR SHARE OF conversation
            """,
            (ref, contact),
        ).fetchone()
        if visible is None:
            raise ContactUnavailable
        return contact

    def set_vip(self, connection: Connection, contact: UUID, vip: bool) -> None:
        updated = connection.execute(
            "SELECT crm.web_set_vip(%s, %s) AS updated", (contact, vip)
        ).fetchone()
        if updated is None or not updated["updated"]:
            raise ContactUnavailable
        audit.append(connection, "contact.vip_set", contact, vip=vip)

    def note(
        self, connection: Connection, contact: UUID, scope: UUID, subject: str, body: str
    ) -> None:
        subject, body = subject.strip(), body.strip()
        if not 1 <= len(subject) <= 200 or not 1 <= len(body) <= 4000 or "\x00" in subject + body:
            raise ValueError("Invalid contact note")
        recorded = connection.execute(
            "SELECT knowledge.web_add_contact_note(%s, %s, %s, %s) AS recorded",
            (contact, scope, subject, body),
        ).fetchone()
        if recorded is None or not recorded["recorded"]:
            raise ContactUnavailable
