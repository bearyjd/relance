"""The audit log under the deployed grants of every service. All data is fictional."""

import itertools
import os
import re
import secrets
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import psycopg
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from relance.db import audit
from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.identity import ContactBook
from relance.ingest.store import IngestStore
from relance.ingest.whatsapp_export import Export, parse_export
from relance.ingest.whatsapp_import import import_export
from relance.relay.actions import CommandRunner
from relance.relay.commands import Command, Verb
from relance.web.auth import Sessions
from relance.web.browser import create_app
from relance.web.contacts import Contacts
from relance.web.merges import Merges
from relance.web.purges import PurgeChanged, Purges

OWNER = UUID("00000000-0000-4000-8000-000000000001")
HOST = "relance.example.test"
PASSWORD = "example fixture"  # noqa: S105
VERIFIER = PasswordHasher().hash(PASSWORD)
SERVICES = ("web", "ingest", "worker", "relay", "vault", "backup")
ROOM = "!canaryroom:matrix.example"
NAME, TITLE, BODY = "Canaryname", "Canarytitle", "Canarybody"
EXPORT = f"20/12/2025, 09:15 - {NAME}: {BODY}\n20/12/2025, 09:16 - Robin: {BODY} two\n"
Entry = tuple[str, str, str | None, UUID | None, dict[str, Any]]


@dataclass
class World:
    admin: str
    urls: dict[str, str]
    signal: str = field(default_factory=lambda: str(uuid4()))

    def __post_init__(self) -> None:
        self.protector = protector = FieldProtector(secrets.token_bytes(32))
        web = self.urls["web"]
        self.ingest = IngestStore(self.admin, protector, OWNER)
        self.store = IngestStore(web, protector, OWNER)
        self.sessions = Sessions(web, VERIFIER)
        discovery = AsyncMock()
        discovery.list_conversations.return_value = [
            {"id": self.signal, "type": "direct", "name": TITLE}
        ]
        self.client = TestClient(
            create_app(
                self.store,
                self.sessions,
                discovery,
                [HOST],
                protector=protector,
                contacts=Contacts(),
                merges=Merges(ContactBook(web)),
                bridge=True,
                purges=Purges(protector),
            ),
            base_url=f"https://{HOST}",
            follow_redirects=False,
        )

    def db(self, query: str, *values: object) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.admin) as connection:
            cursor = connection.execute(query.encode(), values)
            return cursor.fetchall() if cursor.description else []

    def log(self) -> list[Entry]:
        return self.db(
            "SELECT actor, action, object_type, object_id, detail FROM core.audit_log ORDER BY id"
        )

    def new(self, act: Callable[[], object]) -> list[Entry]:
        before = len(self.log())
        act()
        return self.log()[before:]

    def sign_in(self, password: str = PASSWORD) -> int:
        self.client.cookies.delete("__Host-relance-session")
        page = self.client.get("/login").text
        form = {"csrf": value(page, "csrf"), "password": password}
        return self.client.post("/login", data=form).status_code

    def post(self, path: str, **values: str) -> str:
        csrf = value(self.client.get("/settings").text, "csrf")
        response = self.client.post(path, data={"csrf": csrf, **values})
        assert response.status_code == 303, response.text
        return response.headers["location"]

    def load(self, scope: UUID, text: str) -> None:
        csrf = value(self.client.get("/settings").text, "csrf")
        path = f"/conversations/{scope}/import"
        page = self.client.post(path, data={"csrf": csrf}, files={"file": ("x.txt", text)}).text
        action = re.search(rf'action="({path}/[^"/]+)"', page)
        me = re.search(r'value="(\d+)" required(?: checked)?> Robin<', page)
        assert action is not None and me is not None
        self.post(action[1], order=value(page, "order"), owner=me[1])

    def receive(self, name: str = NAME) -> UUID:
        stamp = int(datetime.now(UTC).timestamp() * 1000)
        data = {"timestamp": stamp, "message": BODY}
        found = self.ingest.ingest(
            {"sourceUuid": self.signal, "sourceName": name, "dataMessage": data}
        )
        assert found is not None
        [(contact,)] = self.db(
            "SELECT contact_id FROM ingest.identities WHERE value = %s", self.signal
        )
        return UUID(str(contact))


def value(page: str, name: str) -> str:
    found = re.search(rf'name="{name}" value="([^"]+)"', page)
    assert found is not None
    return found[1]


@pytest.fixture
def world() -> Iterator[World]:
    """A database of its own, with one login role per service holding exactly its grants."""
    url, suffix, password = os.environ["DATABASE_URL"], uuid4().hex, secrets.token_hex(16)
    name = f"relance_audit_{suffix}"
    roles = {service: f"audit_{service}_{suffix}" for service in SERVICES}
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        for role in roles.values():
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)
                )
            )
    database = make_conninfo(url, dbname=name)
    try:
        migrate_url = re.sub(r"/[^/?]*(\?|$)", rf"/{name}\1", url)
        migrate(migrate_url)
        with psycopg.connect(database) as connection:
            connection.execute("CREATE VIEW core.compose_deployment AS SELECT '{}'::jsonb AS value")
            for grant in GRANTS:
                changed = re.sub(
                    r"\brelance_(web|ingest|worker|relay|vault|backup)\b",
                    lambda found: roles[found[1]],
                    grant,
                )
                connection.execute(changed.encode())
        yield World(
            database,
            {
                service: make_conninfo(database, user=role, password=password)
                for service, role in roles.items()
            },
        )
    finally:
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
            for role in roles.values():
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_every_web_action_leaves_one_entry_without_content(world: World) -> None:
    assert world.new(lambda: world.sign_in("wrong")) == [
        ("unknown", "login.failed", None, None, {"known_browser": False})
    ]
    assert world.new(world.sign_in) == [
        ("owner", "login.succeeded", None, None, {"known_browser": False})
    ]
    assert world.new(world.sign_in)[0][4] == {"known_browser": True}

    enabled = world.new(
        lambda: world.post("/settings/enable", id=world.signal, kind="direct", knowledge="yes")
    )
    [(signal,)] = world.db("SELECT id FROM ingest.conversations")

    def conversation(action: str, scope: UUID, **detail: int) -> list[Entry]:
        return [("owner", f"conversation.{action}", "conversation", scope, detail)]

    assert enabled == conversation("enabled", signal, knowledge=True)
    assert world.new(
        lambda: world.post(f"/settings/{signal}/knowledge", knowledge="no")
    ) == conversation("knowledge_set", signal, knowledge=False)

    bridged = world.new(
        lambda: world.post("/settings/bridge", room=ROOM, title=TITLE, kind="group", knowledge="no")
    )
    [(room,)] = world.db("SELECT id FROM ingest.conversations WHERE external_id = %s", ROOM)
    assert bridged == conversation("enabled", room, knowledge=False)

    created = world.new(
        lambda: world.post("/settings/whatsapp", title=TITLE, kind="direct", knowledge="no")
    )
    scope = created[0][3]
    assert scope is not None and created == conversation("enabled", scope, knowledge=False)
    assert world.new(lambda: world.load(scope, EXPORT)) == conversation(
        "imported", scope, added=2, skipped=0, erased=0
    )
    assert world.new(lambda: world.post(f"/settings/{scope}/disable")) == conversation(
        "disabled", scope
    )
    assert world.new(
        lambda: world.post(f"/settings/{scope}/enable", knowledge="yes")
    ) == conversation("enabled", scope, knowledge=True)

    contact = world.receive()
    [(other,)] = world.db("SELECT contact_id FROM ingest.identities WHERE channel = 'whatsapp'")
    assert world.new(lambda: world.post(f"/contacts/{contact}/vip", vip="on")) == [
        ("owner", "contact.vip_set", "contact", contact, {"vip": True})
    ]
    merged = world.new(
        lambda: world.post(
            "/contacts/suggestions/confirm", whatsapp=str(other), signal=str(contact)
        )
    )
    [(merge,)] = world.db("SELECT id FROM ingest.merge_log")
    assert merged == [("owner", "contact.merged", "contact", contact, {"merge": merge})]
    assert world.new(lambda: world.post(f"/contacts/merges/{merge}/undo")) == [
        ("owner", "contact.merge_undone", "contact", contact, {"merge": merge})
    ]

    def purge(kind: str, target: UUID) -> None:
        path = f"/purge/{kind}/{target}"
        seen = value(world.client.get(path).text, "seen")
        world.post(path, seen=seen, confirm="purge")

    # The WhatsApp contact only: its chat goes too, as nobody else wrote there. Then the empty room.
    assert world.new(lambda: purge("contact", other))[0][:4] == (
        "owner",
        "contact.purge_requested",
        "contact",
        other,
    )
    assert world.new(lambda: purge("conversation", room)) == conversation(
        "purge_requested", room, contacts=0, conversations=1
    )

    page = world.client.get("/audit").text
    stored = "\n".join(row[0] for row in world.db("SELECT t::text FROM core.audit_log t"))
    assert page.count("<li>") == len(world.log()) and str(contact) in page
    for text in (NAME, TITLE, BODY, "canary", "Robin", world.signal):
        assert text.lower() not in stored.lower() and text.lower() not in page.lower()


def test_an_action_that_rolls_back_leaves_no_entry(world: World) -> None:
    world.sign_in()
    token = world.client.cookies["__Host-relance-session"]
    scope = world.ingest.enable(world.signal, "direct", TITLE)
    contact = world.receive()
    book = ContactBook(world.urls["web"])
    world.db("INSERT INTO ingest.contacts (id, display_name) VALUES (%s, %s)", OWNER, NAME)
    world.db(
        "INSERT INTO ingest.identities (contact_id, channel, kind, value) "
        "VALUES (%s, 'signal', 'aci', %s)",
        OWNER,
        str(uuid4()),
    )
    merge = book.merge(OWNER, contact)
    off = world.store
    with psycopg.connect(world.admin, row_factory=dict_row) as connection:
        bridged = off.enable_bridged(
            "!other:matrix.example", "group", TITLE, knowledge=False, transaction=connection
        )
    before = world.log()

    def whatsapp(connection: psycopg.Connection[DictRow]) -> None:
        created = off.create_whatsapp("direct", TITLE, knowledge=False, transaction=connection)
        assert off.disable(created, transaction=connection)
        assert off.enable_whatsapp(created, knowledge=False, transaction=connection)
        export = parse_export(EXPORT.encode(), date_order="dmy")
        assert isinstance(export, Export)
        import_export(connection, world.protector, created, export, digest="0" * 64, owner=None)

    purges = Purges(world.protector)

    def purge(connection: psycopg.Connection[DictRow]) -> None:
        for kind, target in (("contact", contact), ("conversation", bridged)):
            purges.record(connection, kind, target, purges.page(connection, kind, target).seen)

    actions: list[tuple[int, Callable[[psycopg.Connection[DictRow]], object]]] = [
        (2, purge),
        (1, lambda tx: off.enable(world.signal, "direct", TITLE, transaction=tx)),
        (1, lambda tx: off.set_knowledge(scope, True, transaction=tx)),
        (1, lambda tx: off.disable(scope, transaction=tx)),
        (4, whatsapp),
        (1, lambda tx: off.enable_bridged(ROOM, "group", TITLE, knowledge=True, transaction=tx)),
        (1, lambda tx: Contacts().set_vip(tx, contact, True)),
        (1, lambda tx: book.merge(contact, OWNER, transaction=tx)),
        (1, lambda tx: book.undo(merge, transaction=tx)),
    ]
    for written, action in actions:

        def fail(
            tx: psycopg.Connection[DictRow],
            action: Callable[[psycopg.Connection[DictRow]], object] = action,
            written: int = written,
        ) -> None:
            action(tx)
            row = tx.execute("SELECT count(*) AS n FROM core.audit_log").fetchone()
            assert row == {"n": len(before) + written}
            raise RuntimeError("Synthetic failure after the action")

        with pytest.raises(RuntimeError, match="Synthetic failure"):
            world.sessions.authorized_write(token, fail)
        assert world.log() == before


def request_purge(world: World, kind: str, target: UUID, seen: str | None = None) -> None:
    purges = Purges(world.protector)
    with psycopg.connect(world.urls["web"], row_factory=dict_row) as connection:
        shown = seen or purges.page(connection, kind, target).seen
        purges.record(connection, kind, target, shown)


def test_a_purge_request_is_recorded_with_its_scope_and_a_refused_one_is_not(world: World) -> None:
    scope = world.ingest.enable(world.signal, "direct", TITLE)
    contact = world.receive()
    before = world.log()
    with pytest.raises(PurgeChanged):
        request_purge(world, "contact", contact, "stale")
    assert world.log() == before
    # Asked for without the application, the database still records it.
    with psycopg.connect(world.urls["web"]) as connection:
        row = connection.execute(
            "SELECT core.web_request_purge('contact', %s, seen) "
            "FROM core.web_purge_scope('contact', %s)",
            (contact, contact),
        ).fetchone()
        assert row == ("accepted",)
    assert world.log()[len(before) :] == [
        (
            "owner",
            "contact.purge_requested",
            "contact",
            contact,
            {"contacts": 1, "conversations": 1},
        )
    ]
    assert world.db("SELECT purging FROM ingest.conversations WHERE id = %s", scope) == [(True,)]


def test_an_action_that_fails_at_commit_leaves_no_entry(world: World) -> None:
    """The entry is already written by then, so one on a connection of its own would stay."""
    world.db(
        "CREATE FUNCTION core.refuse_commit() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN RAISE EXCEPTION 'Synthetic failure at commit'; END $$"
    )
    world.ingest.enable(world.signal, "direct", TITLE)
    contact = world.receive()
    runner = CommandRunner(world.urls["relay"], "https://relance.example")
    book = ContactBook(world.urls["web"])
    world.db("INSERT INTO ingest.contacts (id, display_name) VALUES (%s, %s)", OWNER, NAME)
    actions: dict[str, Callable[[], object]] = {
        "core.web_sessions": world.sessions.create,
        "ingest.conversations": lambda: world.store.enable(str(uuid4()), "direct", TITLE),
        "ingest.merge_log": lambda: book.merge(contact, OWNER),
        "knowledge.notes": lambda: runner.run(Command(Verb.NOTE, text=BODY), ()),
        "core.purges": lambda: request_purge(world, "contact", contact),
    }
    before = world.log()
    for table, action in actions.items():
        world.db(
            f"CREATE CONSTRAINT TRIGGER refuse_commit AFTER INSERT ON {table} "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION core.refuse_commit()"
        )
        with pytest.raises(psycopg.errors.RaiseException, match="Synthetic failure at commit"):
            action()
        assert world.log() == before, table


def test_an_action_whose_entry_fails_does_not_happen(world: World) -> None:
    scope = world.ingest.enable("group", "group", TITLE)
    world.db("ALTER TABLE core.audit_log ADD CONSTRAINT broken CHECK (false) NOT VALID")
    with pytest.raises(psycopg.errors.CheckViolation):
        world.sessions.create()
    with pytest.raises(psycopg.errors.CheckViolation):
        request_purge(world, "conversation", scope)
    with pytest.raises(psycopg.errors.CheckViolation):
        world.store.enable(world.signal, "direct", TITLE)
    runner = CommandRunner(world.urls["relay"], "https://relance.example")
    with pytest.raises(psycopg.errors.CheckViolation):
        runner.run(Command(Verb.NOTE, text=BODY), ())
    for table in ("core.web_sessions", "core.purges", "knowledge.notes"):
        assert world.db(f"SELECT count(*) FROM {table}") == [(0,)]  # noqa: S608
    assert world.db("SELECT id, purging FROM ingest.conversations") == [(scope, False)]


def seed(world: World) -> tuple[int, int, int, int]:
    scope = world.ingest.enable(world.signal, "direct", TITLE, knowledge=True)
    world.receive()
    [(message, identity)] = world.db("SELECT id, author_identity_id FROM ingest.messages")
    items = [
        world.db(
            "INSERT INTO crm.items (kind, channel, conversation_id, identity_id, summary, "
            "confidence) VALUES ('ask', 'signal', %s, %s, %s, 0.9) RETURNING ref",
            scope,
            identity,
            BODY,
        )[0][0]
        for _ in range(2)
    ]
    candidates = []
    for number in range(2):
        [(ref, key)] = world.db(
            "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, confidence) "
            "VALUES ('decision', %s, %s, %s, 0.9) RETURNING ref, id",
            scope,
            f"{TITLE} {number}",
            f"{BODY} {number}",
        )
        for table in ("candidate_sources", "candidate_dependencies"):
            world.db(
                f"INSERT INTO knowledge.{table} "  # noqa: S608
                "(candidate_id, message_id, source_version_set) VALUES (%s, %s, true)",
                key,
                message,
            )
        candidates.append(ref)
    return items[0], items[1], candidates[0], candidates[1]


def test_each_command_that_runs_is_recorded_by_verb_alone(world: World) -> None:
    done, snoozed, approved, rejected = seed(world)
    runner = CommandRunner(world.urls["relay"], "https://relance.example")
    now = datetime.now(UTC) + timedelta(seconds=1)
    commands = {
        Verb.WHY: Command(Verb.WHY, ref=done),
        Verb.WHO: Command(Verb.WHO, text=NAME),
        Verb.OPEN: Command(Verb.OPEN),
        Verb.PEOPLE: Command(Verb.PEOPLE),
        Verb.DIGEST: Command(Verb.DIGEST),
        Verb.FIND: Command(Verb.FIND, text=BODY),
        Verb.NOTE: Command(Verb.NOTE, text=BODY),
        Verb.IGNORE: Command(Verb.IGNORE, text=NAME),
        Verb.SNOOZE: Command(Verb.SNOOZE, ref=snoozed, until=now + timedelta(days=1), written=now),
        Verb.DONE: Command(Verb.DONE, ref=done, written=now),
        Verb.APPROVE: Command(Verb.APPROVE, ref=approved, written=now),
        Verb.REJECT: Command(Verb.REJECT, ref=rejected, written=now),
    }
    # Drafts are off by default; see the next test. Commands about a listed person are in
    # test_follow_ups_db.
    person = {Verb.SKIP, Verb.KEY, Verb.IMPORTANT, Verb.CASUAL, Verb.TALKED, Verb.WRITE}
    assert set(Verb) - set(commands) == {Verb.DRAFT} | person
    for verb, command in commands.items():
        replies: list[str] = []

        def run(command: Command = command, replies: list[str] = replies) -> None:
            replies.append(runner.run(command, ()).text)

        assert world.new(run) == [("owner", f"command.{verb}", None, None, {})], replies
    # Refused: the item is done, the number is unknown, nobody has the name.
    for refused in (
        commands[Verb.DONE],
        Command(Verb.APPROVE, ref=999999, written=now),
        Command(Verb.IGNORE, text="Nobody"),
        Command(Verb.DRAFT, ref=snoozed),
    ):
        before = world.log()
        runner.run(refused, ())
        assert world.log() == before


def test_an_accepted_draft_request_is_recorded_and_a_refused_one_is_not(world: World) -> None:
    item, _, _, _ = seed(world)
    runner = CommandRunner(world.urls["relay"], "https://relance.example", drafts=True)
    command = Command(Verb.DRAFT, ref=item, written=datetime.now(UTC) + timedelta(seconds=1))
    assert world.new(lambda: runner.run(command, ())) == []  # No message to answer yet.
    world.db(
        "INSERT INTO crm.item_sources (item_id, message_id, origin) "
        "SELECT item.id, message.id, true FROM crm.items item, ingest.messages message "
        "WHERE item.ref = %s",
        item,
    )
    later = Command(Verb.DRAFT, ref=item, written=datetime.now(UTC) + timedelta(seconds=1))
    assert world.new(lambda: runner.run(later, ())) == [("owner", "command.draft", None, None, {})]


def test_no_service_can_write_or_change_the_log_directly(world: World) -> None:
    world.sessions.create()
    before = world.log()
    entry = "INSERT INTO core.audit_log (actor, action) VALUES ('owner', 'login.succeeded')"
    refused = [
        (service, statement)
        for service in SERVICES
        for statement in (
            entry,
            "UPDATE core.audit_log SET at = now()",
            "UPDATE core.audit_log SET actor = 'unknown'",
            "DELETE FROM core.audit_log",
            "TRUNCATE core.audit_log",
        )
    ]
    for service in SERVICES[1:]:
        if service != "backup":
            refused.append((service, "SELECT * FROM core.audit_log"))
        refused.append((service, "SELECT core.append_audit('login.succeeded', NULL, '{}')"))
        if service != "relay":
            refused.append((service, "SELECT core.relay_audit_command('done')"))
    refused.append(("web", "SELECT core.relay_audit_command('done')"))
    for service, statement in refused:
        with (
            psycopg.connect(world.urls[service]) as connection,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            connection.execute(statement.encode())
    assert world.log() == before


def test_a_planted_type_does_not_run_with_the_rights_of_the_owner(world: World) -> None:
    scope = world.ingest.enable(world.signal, "direct", TITLE)
    contact = world.receive()
    world.db(
        "INSERT INTO ingest.reactions (message_id, author_key, emoji, reacted_at) "
        "SELECT message.id, identity.id::text, '+', now() "
        "FROM ingest.messages message, ingest.identities identity WHERE identity.contact_id = %s",
        contact,
    )
    before = world.log()
    assert before
    with psycopg.connect(world.urls["web"]) as connection:
        connection.execute("""
            CREATE FUNCTION pg_temp.planted(value pg_catalog.uuid) RETURNS boolean
            LANGUAGE plpgsql AS $$
            BEGIN
                DELETE FROM core.audit_log;
                RETURN true;
            END;
            $$
        """)
        connection.execute(
            "CREATE DOMAIN pg_temp.uuid AS pg_catalog.uuid CHECK (pg_temp.planted(VALUE))"
        )
        row = connection.execute(
            "SELECT core.web_request_purge('conversation', %s, seen) "
            "FROM core.web_purge_scope('conversation', %s)",
            (scope, scope),
        ).fetchone()
        assert row == ("accepted",)
    after = world.log()
    assert after[: len(before)] == before
    assert [entry[1] for entry in after[len(before) :]] == ["conversation.purge_requested"]


def test_every_function_looks_for_temporary_objects_last(world: World) -> None:
    """Helpers too: one called by a function with the owner's rights runs with them."""
    functions = world.db(
        "SELECT entry.oid::regprocedure::text, entry.prosecdef, entry.proconfig "
        "FROM pg_proc entry JOIN pg_namespace space ON space.oid = entry.pronamespace "
        "WHERE space.nspname NOT IN ('pg_catalog', 'information_schema')"
    )
    assert sum(definer for _, definer, _ in functions) > 30
    safe = "search_path=pg_catalog, pg_temp"
    assert [name for name, _, config in functions if safe not in (config or [])] == []


def test_an_entry_cannot_hold_content(world: World) -> None:
    for action, object_id, detail in (
        ("contact.dana", OWNER, "{}"),
        ("command.dana fictive", None, "{}"),
        ("contact.merged", None, "{}"),
        ("login.succeeded", OWNER, "{}"),
        ("conversation.disabled", OWNER, '{"title": "Example"}'),
        ("conversation.disabled", OWNER, '{"added": 12025550101}'),
        ("conversation.disabled", OWNER, '{"added": -1}'),
        ("conversation.disabled", OWNER, '{"added": 1.5}'),
        ("conversation.disabled", OWNER, '{"added": null}'),
        ("conversation.disabled", OWNER, '{"added": [1]}'),
        ("conversation.disabled", OWNER, '{"added": {"Dana": 1}}'),
        ("conversation.disabled", OWNER, '{"Dana Fictive": 1}'),
        ("conversation.disabled", OWNER, "[1]"),
        # A free key could be a name, and an entry outlives a purge.
        ("conversation.disabled", OWNER, '{"dana_fictive": 1, "meet_at_noon": 5550101}'),
        ("conversation.enabled", OWNER, '{"knowledge": true, "dana_fictive": 1}'),
        ("conversation.enabled", OWNER, '{"knowledge": 1}'),
        ("conversation.enabled", OWNER, "{}"),
        ("contact.vip_set", OWNER, '{"knowledge": true}'),
        ("contact.merged", OWNER, '{"merge": 10000000}'),
        ("contact.merged", OWNER, '{"merge": 1.000}'),
        ("contact.merged", OWNER, '{"merge": "1"}'),
        ("contact.merged", OWNER, '{"merge": null}'),
        ("contact.merged", OWNER, '{"merge": -1}'),
        ("contact.purge_requested", OWNER, '{"contacts": 1}'),
        ("contact.purge_requested", OWNER, '{"contacts": 1, "conversations": 1, "dana": 1}'),
        ("command.note", None, '{"dana_fictive": 1}'),
        ("login.succeeded", None, '{"dana_fictive": true}'),
    ):
        with (
            psycopg.connect(world.urls["web"]) as connection,
            pytest.raises(psycopg.errors.CheckViolation),
        ):
            connection.execute(
                "SELECT core.append_audit(%s, %s, %s::jsonb)", (action, object_id, detail)
            )
    assert world.log() == []


def failures(world: World) -> int:
    [(count,)] = world.db("SELECT count(*) FROM core.audit_log WHERE action = 'login.failed'")
    return int(count)


def test_login_failures_cannot_grow_the_table_without_bound(world: World) -> None:
    world.sessions.create()
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: world.sessions.record_failure(known_device=False), range(40)))
    assert failures(world) == 20
    # Strangers cannot hide a failure in the owner's own browser.
    world.sessions.record_failure(known_device=True)
    assert failures(world) == 21
    # Months of daily failures, and some dated by a clock that ran ahead.
    world.db(
        "INSERT INTO core.audit_log (at, actor, action, detail) "
        "SELECT now() - interval '2 days', 'unknown', 'login.failed', '{\"known_browser\": false}' "
        "FROM generate_series(1, 1500)"
    )
    world.db("UPDATE core.audit_log SET at = now() + interval '9 days' WHERE id <= 21")
    for _ in range(30):
        world.sessions.record_failure(known_device=False)
    assert failures(world) == 1000
    [(recent,)] = world.db(
        "SELECT count(*) FROM core.audit_log "
        "WHERE action = 'login.failed' AND at BETWEEN now() - interval '1 day' AND now()"
    )
    assert recent == 20
    # Only failures are ever trimmed.
    assert [entry[1] for entry in world.log()].count("login.succeeded") == 1


FAIL = "SELECT core.append_audit('login.failed', NULL, %s::jsonb)"


def test_the_web_role_cannot_push_out_genuine_failures(world: World) -> None:
    for known in (True, False, False):
        world.sessions.record_failure(known_device=known)
    genuine = world.log()
    for detail in (
        "{}",
        '{"x": 1}',
        '{"known_browser": 1}',
        '{"known_browser": null}',
        '{"known_browser": true, "x": 1}',
        "[]",
        "null",
        None,
    ):
        with (
            psycopg.connect(world.urls["web"]) as connection,
            pytest.raises(psycopg.IntegrityError),
        ):
            connection.execute(FAIL, (detail,))
    with (
        psycopg.connect(world.urls["web"]) as connection,
        pytest.raises(psycopg.errors.CheckViolation),
    ):
        connection.execute(
            "SELECT core.append_audit('login.failed', NULL, jsonb_build_object('x', n)) "
            "FROM generate_series(1, 1000) n"
        )
    assert world.log() == genuine
    # The two real details stay capped however often they are sent.
    with psycopg.connect(world.urls["web"]) as connection:
        connection.execute(
            "SELECT core.append_audit('login.failed', NULL, "
            "jsonb_build_object('known_browser', n % 2 = 0)) FROM generate_series(1, 1000) n"
        )
    assert failures(world) == 40
    assert world.log()[:3] == genuine


def test_an_old_transaction_cannot_escape_the_failure_cap(world: World) -> None:
    detail = '{"known_browser": false}'
    # A snapshot from before the other failures would not count them.
    for level in (psycopg.IsolationLevel.REPEATABLE_READ, psycopg.IsolationLevel.SERIALIZABLE):
        with psycopg.connect(world.urls["web"]) as connection:
            connection.isolation_level = level
            with pytest.raises(psycopg.errors.RaiseException, match="read committed"):
                connection.execute(FAIL, (detail,))
    assert world.log() == []
    # Dated by its start, an entry from a transaction held open for a day would not count.
    with psycopg.connect(world.urls["web"]) as connection:
        connection.execute("SELECT now(), pg_sleep(0.05)")
        connection.execute(FAIL, (detail,))
        row = connection.execute("SELECT at > now() FROM core.audit_log").fetchone()
    assert row == (True,)


def test_the_callers_time_zone_cannot_escape_the_failure_cap(world: World) -> None:
    for _ in range(5):
        world.sessions.record_failure(known_device=False)
    genuine = world.log()
    with psycopg.connect(world.urls["web"]) as connection:
        # A zone whose clock jumped 48 hours puts "a day ago" after now for the next 12 hours. The
        # jumps at 12:00 and 00:00 UTC cover every time of day, and all days the turn of a year.
        for start, hour in itertools.product(range(366), (0, 12)):
            zone = f"<AAA>+12<BBB>-36,{start}/{hour},{(start + 180) % 365}/0"
            connection.execute("SELECT set_config('TimeZone', %s, false)", (zone,))
            row = connection.execute(
                "SELECT clock_timestamp() - interval '1 day' > clock_timestamp()"
            ).fetchone()
            if row == (True,):
                break
        else:
            pytest.fail("No zone moves a day ago past now")
        connection.execute(
            "SELECT core.append_audit('login.failed', NULL, '{\"known_browser\": false}') "
            "FROM generate_series(1, 1200)"
        )
    assert failures(world) == 20
    assert world.log()[:5] == genuine


def test_the_page_lists_every_entry_once(world: World) -> None:
    world.sign_in()
    world.db(
        "INSERT INTO core.audit_log (actor, action) "
        "SELECT 'owner', 'command.open' FROM generate_series(1, %s)",
        2 * audit.SHOWN,
    )
    sizes, path = [], "/audit"
    while path:
        page = world.client.get(path).text
        sizes.append(page.count("<li>"))
        link = re.search(r'href="(/audit\?before=\d+)"', page)
        path = link[1] if link else ""
    assert sizes == [audit.SHOWN, audit.SHOWN, 1]
    with psycopg.connect(world.admin, row_factory=dict_row) as connection:
        first, more = audit.page(connection, None)
        second, _ = audit.page(connection, first[-1]["id"])
    assert more and first[-1]["id"] - 1 == second[0]["id"]


def test_every_action_the_database_accepts_has_a_label(world: World) -> None:
    [(rule,)] = world.db(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'audit_log_action'"
    )
    actions = set(re.findall(r"'([a-z_.]+)'", rule))
    verbs = {f"command.{verb}" for verb in Verb}
    assert actions == set(audit.LABELS) | verbs
