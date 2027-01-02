"""Run one parsed command for the owner and answer it in one line.

The database functions hold the consent, revision and source checks. This module picks what a
command refers to, plans item transitions with the shared state machine, and words the answer.
"""

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from uuid import UUID

import psycopg
from psycopg.rows import DictRow, dict_row

from relance.channels import channel_tag
from relance.crm.items import Action, InvalidTransition, ItemState, plan_transition
from relance.crm.people import DEFAULT_CADENCE, TIERS, week_of

from . import follow_ups
from .commands import Command, Quoted, Verb
from .highlights import plain
from .highlights import web_origin as web_origin
from .service import MAX_MESSAGE, TAG, ZONE, Message, utc_now
from .store import Kind, Ref, connect

Connection = psycopg.Connection[DictRow]

OLDEST = 5  # Items a digest always lists, before those due today.
LISTED = 10
MAX_NAME = 60
MAX_SUMMARY = 120
MAX_TITLE = 80
MIN_TERM = 2
LATER_DAYS = 30
REFUSALS = {
    "not_found": "There is no candidate {ref} to review.",
    "deleted": "A source of candidate {ref} was deleted, so it can no longer be changed.",
    "expired": "Candidate {ref} is past its 30-day review window.",
    "sources": "The sources of candidate {ref} changed, so it cannot be approved.",
    "rejected_match": "Text matching candidate {ref} was rejected. Undo that on the web first.",
    "state": "Candidate {ref} was already decided.",
}


class Refused(Exception):
    """The command changed nothing. The text is safe to show the owner."""


def clean(text: str, limit: int) -> str:
    """Flatten someone else's text to one short line, by the same link rule as highlights."""
    return plain(text, limit)


def resolve(command: Command, kind: Kind, refs: tuple[Ref, ...]) -> Ref:
    """Return what a command means, with the version its quoted message showed."""
    if command.quoted == Quoted.NOTHING:
        if command.ref is None:
            raise Refused(f"Which {kind}? Add its number.")
        return Ref(kind, command.ref)
    if command.quoted == Quoted.UNKNOWN:
        raise Refused("I cannot tell which message you quoted. Send the command without quoting.")
    if command.ref is None:
        if len(refs) != 1 or refs[0].kind != kind:
            raise Refused(f"That message does not refer to exactly one {kind}. Add its number.")
        return refs[0]
    named = [ref for ref in refs if ref == Ref(kind, command.ref)]
    if not named:
        raise Refused(f"That message does not mention {kind} {command.ref}.")
    return named[0]


def seen(
    command: Command, kind: Kind, refs: tuple[Ref, ...]
) -> tuple[int, datetime | None, str | None]:
    """Return the number to change, with exactly one way to tell whether it is stale.

    A quoted message showed one version. A typed number stands for the state at the moment the
    owner wrote it.
    """
    chosen = resolve(command, kind, refs)
    if command.quoted == Quoted.NOTHING:
        if command.written is None:
            raise ValueError("A typed command needs the time it was written")
        return chosen.number, command.written, None
    if chosen.version is None:
        raise Refused(
            f"That message does not say which version of {kind} {chosen.number} it showed. "
            "Send the command without quoting."
        )
    return chosen.number, None, chosen.version


def label(row: DictRow) -> str:
    """Number, name and summary of an item, never message text."""
    summary = "source deleted" if row["hidden"] else clean(row["summary"], MAX_SUMMARY)
    return f"{row['ref']} {person(row)}: {summary}"


def person(row: DictRow) -> str:
    return channel_tag(row["channel"]) + clean(row["who"], MAX_NAME)


def day(moment: datetime) -> str:
    local = moment.astimezone(ZONE)
    return f"{local.day} {local:%b %Y}"


def shown_item(row: DictRow) -> Ref:
    return Ref("item", row["ref"], row["version"])


def one_line(head: str, rows: Sequence[DictRow], show: Callable[[DictRow], str]) -> Message:
    """List as many items as fit. Only those shown can be meant by a quote-reply."""
    text, shown = head, 0
    for row in rows:
        part = f"{' ' if shown == 0 else '; '}{show(row)}"
        if len(TAG) + len(text) + len(part) + len("; and 9999999 more") > MAX_MESSAGE:
            break
        text, shown = text + part, shown + 1
    if shown < len(rows):
        text += f"; and {len(rows) - shown} more"
    return Message("ack", text, tuple(shown_item(row) for row in rows[:shown]))


class CommandRunner:
    """The relay's dispatcher. Each command is one transaction."""

    def __init__(
        self,
        database_url: str,
        origin: str,
        *,
        drafts: bool = False,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._database_url = database_url
        self._origin = web_origin(origin)
        self._drafts = drafts
        self._clock = clock

    async def __call__(self, command: Command, refs: tuple[Ref, ...]) -> Message:
        return await asyncio.to_thread(self.run, command, refs)

    def run(self, command: Command, refs: tuple[Ref, ...]) -> Message:
        if command.verb == Verb.DRAFT and not self._drafts:
            return Message("ack", "Drafts are unavailable.")
        if command.verb == Verb.WRITE and not self._drafts:
            return Message("ack", "Suggestions are unavailable: they are switched off.")
        try:
            with connect(self._database_url, row_factory=dict_row) as connection:
                connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
                reply = self._run(connection, command, refs)
                connection.execute("SELECT core.relay_audit_command(%s)", (command.verb.value,))
                return reply
        except Refused as refusal:  # Raised inside the block, so the transaction rolled back.
            return Message("ack", str(refusal))

    def _run(self, connection: Connection, command: Command, refs: tuple[Ref, ...]) -> Message:
        match command.verb:
            case Verb.DONE:
                return self._change_item(connection, command, refs, Action.DONE)
            case Verb.SNOOZE:
                return self._change_item(connection, command, refs, Action.SNOOZE)
            case Verb.DRAFT:
                return self._draft(connection, command, refs)
            case Verb.WHY:
                return self._why(connection, resolve(command, "item", refs).number)
            case Verb.APPROVE | Verb.REJECT:
                return self._decide(connection, command, refs)
            case Verb.OPEN:
                return self._open(connection)
            case Verb.DIGEST:
                return self._digest(connection)
            case Verb.PEOPLE:
                return self._people(connection)
            case Verb.SKIP:
                return self._skip(connection, command)
            case Verb.TALKED:
                return self._talked(connection, command)
            case Verb.KEY | Verb.IMPORTANT | Verb.CASUAL:
                return self._tier(connection, command)
            case Verb.WRITE:
                return self._write(connection, command)
        if command.text is None:
            raise ValueError("The command needs text")
        match command.verb:
            case Verb.NOTE:
                return self._note(connection, command.text)
            case Verb.WHO:
                return self._who(connection, command.text)
            case Verb.FIND:
                return self._find(connection, command.text)
            case Verb.IGNORE:
                return self._ignore(connection, command.text)
        raise ValueError("Unknown command")

    @staticmethod
    def _items(
        connection: Connection, *, ref: int | None = None, term: str | None = None
    ) -> list[DictRow]:
        return connection.execute(
            "SELECT * FROM crm.relay_items(%s, %s) ORDER BY created_at, ref", (ref, term)
        ).fetchall()

    def _lock_item(
        self, connection: Connection, command: Command, refs: tuple[Ref, ...]
    ) -> tuple[int, ItemState]:
        """Hold the item as the owner saw it, or refuse if it or a message behind it changed."""
        ref, written, version = seen(command, "item", refs)
        row = connection.execute(
            "SELECT * FROM crm.relay_lock_item(%s, %s, %s)", (ref, written, version)
        ).fetchone()
        if row is None:
            raise Refused(f"There is no item {ref}.")
        if row.pop("changed"):
            raise Refused(self._item_tag(connection, ref) + changed("Item", ref, command))
        return ref, ItemState(**row)

    def _change_item(
        self, connection: Connection, command: Command, refs: tuple[Ref, ...], action: Action
    ) -> Message:
        ref, state = self._lock_item(connection, command, refs)
        now = self._clock()
        if action == Action.SNOOZE and (command.until is None or command.until <= now):
            raise Refused("That time has already passed.")
        try:
            planned = plan_transition(state, action, now, until=command.until)
        except InvalidTransition:
            tag = self._item_tag(connection, ref)
            raise Refused(f"{tag}Item {ref} is already {state.status}.") from None
        connection.execute(
            "SELECT crm.relay_save_item(%s, %s)", (ref, planned.snoozed_until)
        ).fetchone()
        [shown] = self._items(connection, ref=ref)
        until = planned.snoozed_until
        head = "Done:" if until is None else f"Snoozed until {day(until)}, {until:%H:%M} UTC:"
        return one_line(head, [shown], label)

    def _draft(self, connection: Connection, command: Command, refs: tuple[Ref, ...]) -> Message:
        """Ask the worker for a suggested reply. It arrives later, as a message of its own."""
        ref, state = self._lock_item(connection, command, refs)
        if state.status not in {"open", "snoozed"}:
            raise Refused(f"{self._item_tag(connection, ref)}Item {ref} is already {state.status}.")
        row = connection.execute("SELECT relay.request_draft(%s) AS requested", (ref,)).fetchone()
        if row is None or not row["requested"]:
            tag = self._item_tag(connection, ref)
            raise Refused(f"{tag}The messages behind item {ref} have no text left to answer.")
        return one_line("Writing a draft for:", self._items(connection, ref=ref), label)

    def _item_tag(self, connection: Connection, ref: int) -> str:
        rows = self._items(connection, ref=ref)
        return channel_tag(rows[0]["channel"]) if rows else ""

    def _why(self, connection: Connection, ref: int) -> Message:
        rows = self._items(connection, ref=ref)
        if not rows:
            raise Refused(f"There is no item {ref}.")
        [row] = rows
        if row["hidden"]:
            when, link = f"noted {day(row['created_at'])}", "its source was deleted"
        elif row["source_id"] is None:
            when, link = f"noted {day(row['created_at'])}", self._link("/items")
        else:
            when = day(row["said_at"])
            link = self._link(
                f"/conversations/{row['conversation_id']}/messages/{row['source_id']}"
            )
        kind = row["kind"].replace("_", " ")
        confidence = f"{row['confidence']:.0%} confident"
        return Message(
            "ack",
            f"Item {ref}: {kind}, {person(row)}, {when}, {confidence}, {link}",
            (shown_item(row),),
        )

    def _decide(self, connection: Connection, command: Command, refs: tuple[Ref, ...]) -> Message:
        ref, written, version = seen(command, "candidate", refs)
        row = connection.execute(
            "SELECT * FROM knowledge.relay_decide_candidate(%s, %s, %s, %s)",
            (ref, command.verb.value, written, version),
        ).fetchone()
        if row is None:
            raise RuntimeError("The candidate decision returned no result")
        found = connection.execute(
            "SELECT knowledge.relay_candidate_channel(%s) AS channel", (ref,)
        ).fetchone()
        tag = channel_tag(None if found is None else found["channel"])
        if row["code"] == "changed":
            raise Refused(tag + changed("Candidate", ref, command))
        if row["code"] is not None:
            raise Refused(tag + REFUSALS[row["code"]].format(ref=ref))
        done = "Approved" if command.verb == Verb.APPROVE else "Rejected"
        return Message(
            "ack", f"{done} {tag}candidate {ref}.", (Ref("candidate", ref, row["version"]),)
        )

    def _open(self, connection: Connection) -> Message:
        rows = self._items(connection)
        waiting = [row for row in rows if row["status"] == "open"]
        snoozed = len(rows) - len(waiting)
        head = f"{len(waiting)} open, {snoozed} snoozed" + (":" if waiting else ".")
        return one_line(head, waiting, lambda row: f"{row['ref']} {person(row)}")

    def _digest(self, connection: Connection) -> Message:
        rows = [
            row for row in self._items(connection) if row["status"] == "open" and not row["ignored"]
        ]
        today = self._clock().astimezone(ZONE).date()
        chosen = [
            row
            for index, row in enumerate(rows)
            if index < OLDEST
            or (row["due_at"] is not None and row["due_at"].astimezone(ZONE).date() <= today)
        ]
        if not chosen:
            return Message("ack", "Nothing is open.")

        def show(row: DictRow) -> str:
            due = "" if row["due_at"] is None else f" (due {day(row['due_at'])})"
            return label(row) + due

        return one_line(f"Digest, {len(rows)} open:", chosen, show)

    def _people(self, connection: Connection) -> Message:
        people = follow_ups.read(connection, self._clock())
        text = follow_ups.render(people, self._origin, MAX_MESSAGE - len(TAG))
        return Message("ack", text or "No one is waiting on you, and no one is due.")

    def _skip(self, connection: Connection, command: Command) -> Message:
        if command.written is None:
            raise ValueError("A typed command needs the time it was written")
        today = self._clock().astimezone(ZONE).date()
        picked = connection.execute(
            "SELECT * FROM crm.relay_dismiss_reconnect(%s, %s)", (week_of(today), command.ref)
        ).fetchone()
        if picked is not None:
            text = f"Left out of reconnect: {clean(picked['name'], MAX_NAME)}."
            if picked["waiting"]:
                text += f" They have written; if no reply is needed, send skip {command.ref} again."
            return Message("ack", text)
        row = connection.execute(
            "SELECT * FROM crm.relay_skip(%s, %s)", (command.ref, command.written)
        ).fetchone()
        if row is None or row["code"] == "unknown":
            raise Refused(f"There is no person {command.ref} to skip. Send people for the list.")
        name = clean(row["name"], MAX_NAME)
        if row["code"] == "not_waiting":
            return self._put_off(connection, command, row["contact_id"], name)
        if row["code"] == "newer":
            raise Refused(f"{name} wrote after you sent that. Check it, then send skip again.")
        return Message("ack", f"No reply needed for {name} until they write again.")

    def _put_off(
        self, connection: Connection, command: Command, contact: UUID, name: str
    ) -> Message:
        """Leave someone who is due for one cadence, or 30 days if only a date made them due."""
        listed = connection.execute(
            "SELECT * FROM crm.follow_people() WHERE contact_id = %s", (contact,)
        ).fetchone()
        today = self._clock().astimezone(ZONE).date()
        person = None if listed is None else follow_ups.person_from(listed, today)
        if person is None or person.due is None or person.due > today:
            raise Refused(f"{name} is not waiting on a reply or due.")
        until = today + timedelta(days=person.profile.every or LATER_DAYS)
        saved = connection.execute(
            "SELECT crm.relay_put_off(%s, %s) AS saved", (command.ref, until)
        ).fetchone()
        if saved is None or not saved["saved"]:
            raise Refused(f"There is no person {command.ref} to skip. Send people for the list.")
        return Message(
            "ack",
            f"Put off. {name} will be on the reach out list again on {until.day} {until:%b %Y}.",
        )

    def _talked(self, connection: Connection, command: Command) -> Message:
        if command.written is None:
            raise ValueError("A typed command needs the time it was written")
        row = connection.execute(
            "SELECT * FROM crm.relay_talked(%s, %s)", (command.ref, command.written)
        ).fetchone()
        if row is None:
            raise Refused(f"There is no person {command.ref}. Send people for the list.")
        text = f"Noted: you talked with {clean(row['name'], MAX_NAME)}."
        listed = connection.execute(
            "SELECT * FROM crm.follow_people() WHERE contact_id = %s", (row["contact_id"],)
        ).fetchone()
        today = self._clock().astimezone(ZONE).date()
        due = None if listed is None else follow_ups.person_from(listed, today).due
        if due is not None:
            text += f" Reach out again on {due.day} {due:%b %Y}."
        return Message("ack", text)

    def _tier(self, connection: Connection, command: Command) -> Message:
        tier = next(key for key, name in TIERS.items() if name.lower() == command.verb.value)
        row = connection.execute(
            "SELECT * FROM crm.relay_set_tier(%s, %s)", (command.ref, tier)
        ).fetchone()
        if row is None:
            raise Refused(f"There is no person {command.ref}. Send people for the list.")
        every = row["cadence_days"] or DEFAULT_CADENCE[tier]
        return Message(
            "ack",
            f"{clean(row['name'], MAX_NAME)} is now {TIERS[tier]}. "
            f"Reach out every {every} day{'' if every == 1 else 's'}.",
        )

    def _write(self, connection: Connection, command: Command) -> Message:
        """Ask the worker for a message to one person. It arrives later, to Note to Self only."""
        row = connection.execute(
            "SELECT * FROM relay.relay_request_suggestion(%s)", (command.ref,)
        ).fetchone()
        if row is None or row["code"] == "unknown":
            raise Refused(f"There is no person {command.ref}. Send people for the list.")
        if row["code"] == "off":
            raise Refused("Suggestions are unavailable: they are switched off.")
        name = clean(row["name"], MAX_NAME)
        if row["code"] == "no_chat":
            raise Refused(
                f"No suggestion for {name}: there are no messages in a direct chat with them "
                "that is switched on."
            )
        if row["code"] == "pending":
            return Message("ack", f"Already writing a suggestion for {name}.")
        return Message("ack", f"Writing a suggested message for {name}.")

    def _find(self, connection: Connection, text: str) -> Message:
        term = " ".join(text.split())
        if len(term) < MIN_TERM:
            raise Refused(f"Search needs at least {MIN_TERM} characters.")
        rows = self._items(connection, term=term)
        found = connection.execute(
            "SELECT knowledge.relay_count_notes(%s) AS notes", (term,)
        ).fetchone()
        notes = 0 if found is None else found["notes"]
        head = f"Found {count(len(rows), 'item')} and {count(notes, 'note')}, see "
        head += self._link("/search") + (":" if rows else "")
        return one_line(head, rows, label)

    def _note(self, connection: Connection, text: str) -> Message:
        memo = text.strip()
        title = " ".join(memo.split())
        if len(title) > MAX_TITLE:
            title = title[: MAX_TITLE - 1].rstrip() + "…"
        connection.execute("SELECT knowledge.relay_add_note(%s, %s)", (title, memo)).fetchone()
        return Message("ack", "Noted.")

    @staticmethod
    def _contacts(connection: Connection, name: str) -> tuple[list[DictRow], list[DictRow]]:
        """Return every match, and those where the whole name matches."""
        rows = connection.execute(
            "SELECT * FROM ingest.relay_contacts(%s)", (name.strip(),)
        ).fetchall()
        return rows, [row for row in rows if row["exact"]]

    def _who(self, connection: Connection, name: str) -> Message:
        rows, exact = self._contacts(connection, name)
        rows = exact or rows
        if not rows:
            raise Refused("No contact matches that name.")
        if len(rows) > 1:
            raise Refused(self._several(rows))
        [contact] = rows
        items = [row for row in self._items(connection) if row["contact_id"] == contact["id"]]
        ignored = ", ignored" if contact["ignored"] else ""
        head = f"{clean(contact['display_name'], MAX_NAME)}{ignored}, "
        head += self._link(f"/contacts/{contact['id']}")
        head += f" {count(len(items), 'active item')}" + (":" if items else ".")
        return one_line(head, items, lambda row: channel_tag(row["channel"]) + str(row["ref"]))

    def _ignore(self, connection: Connection, name: str) -> Message:
        """Leave one contact out of digests, or put them back. Nothing else changes."""
        rows, exact = self._contacts(connection, name)
        if not rows:
            raise Refused("No contact has that name.")
        if len(exact) != 1:
            raise Refused(self._several(exact or rows))
        [contact] = exact
        row = connection.execute(
            "SELECT crm.relay_toggle_ignored(%s) AS ignored", (contact["id"],)
        ).fetchone()
        if row is None or row["ignored"] is None:
            raise Refused("No contact has that name.")
        shown = clean(contact["display_name"], MAX_NAME)
        if row["ignored"]:
            return Message("ack", f"Ignoring {shown} in digests. Send it again to undo.")
        return Message("ack", f"No longer ignoring {shown}.")

    def _several(self, rows: list[DictRow]) -> str:
        names = ", ".join(clean(row["display_name"], MAX_NAME) for row in rows[:LISTED])
        return f"Use one contact's full name. Matches: {names}. See {self._link('/contacts')}"

    def _link(self, path: str) -> str:
        return self._origin + path


def changed(kind: str, ref: int, command: Command) -> str:
    if command.quoted != Quoted.NOTHING:
        return (
            f"{kind} {ref} changed after that message. Check it, then send the command "
            "without quoting."
        )
    return f"{kind} {ref} changed after you wrote that. Check it, then send the command again."


def count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")
