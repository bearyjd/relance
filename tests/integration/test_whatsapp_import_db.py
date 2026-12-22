"""Import WhatsApp exports through the web app, as the restricted web role."""

import logging
import os
import re
import secrets
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import psycopg
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.store import IngestStore
from relance.ingest.whatsapp_export import Export, parse_export
from relance.ingest.whatsapp_import import ImportUnavailable, import_export
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.contacts import Contacts
from scripts.generate_whatsapp_export import SEED, Variant, generate

OWNER = UUID("00000000-0000-4000-8000-000000000001")
ROLE = "relance_import_fixture"
HOST = "relance.example.test"
CANARY = "canary lantern rehearsal"
FIRST = f"""20/12/2025, 09:14 - Messages and calls are end-to-end encrypted.
20/12/2025, 09:15 - Dana: Could you bring the notes?
20/12/2025, 09:15 - Robin: yes
20/12/2025, 09:15 - Robin: yes
20/12/2025, 09:16 - Dana: {CANARY}
20/12/2025, 09:17 - Dana: canary-file.pdf (file attached)
"""


class Owner:
    """A signed-in browser. The app connects as a login role holding only the web grants."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.protector = FieldProtector(secrets.token_bytes(32))
        password = secrets.token_hex(16)
        with psycopg.connect(url) as admin:
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(ROLE), sql.Literal(password)
                )
            )
            for grant in GRANTS:
                if "relance_web" in grant and "compose_deployment" not in grant:
                    admin.execute(
                        grant.replace("relance_ingest, relance_web", ROLE)
                        .replace("relance_web", ROLE)
                        .encode()
                    )
        self.web_url = make_conninfo(url, user=ROLE, password=password)
        self.store = IngestStore(self.web_url, self.protector, OWNER)
        self.sessions = Sessions(self.web_url, PasswordHasher().hash(secrets.token_urlsafe(32)))
        self.token = self.sessions.create()
        self.client = TestClient(
            create_app(self.store, self.sessions, AsyncMock(), [HOST], protector=self.protector),
            base_url=f"https://{HOST}",
            follow_redirects=False,
        )
        self.client.cookies.set(SESSION, self.token)

    def post(self, path: str, **values: str) -> tuple[int, str, str]:
        response = self.client.post(path, data={"csrf": self.sessions.csrf(self.token), **values})
        return response.status_code, response.text, response.headers.get("location", "")

    def create(self) -> UUID:
        status, _, target = self.post(
            "/settings/whatsapp", title="Example chat", kind="group", knowledge="no"
        )
        assert status == 303
        return UUID(target.split("/")[2])

    def upload(self, scope: UUID, data: str | bytes) -> tuple[int, str]:
        response = self.client.post(
            f"/conversations/{scope}/import",
            data={"csrf": self.sessions.csrf(self.token)},
            files={"file": ("canary-upload.txt", data)},
        )
        return response.status_code, response.text

    def load(
        self, scope: UUID, data: str | bytes, owner: str = "Robin", read_as: str = "dmy"
    ) -> tuple[int, str]:
        """Upload a file and answer the questions. Returns the last status and page."""
        status, page = self.upload(scope, data)
        assert status == 200, page
        if dates := re.search(r'action="(/conversations/[^"]+/dates)"', page):
            status, page, _ = self.post(dates[1], order=read_as)
            assert status == 200, page
        action = re.search(r'action="(/conversations/[^"]+/import/[^"]+)"', page)
        order = re.search(r'name="order" value="(\w+)"', page)
        choice = re.search(rf'value="(\d+)" required(?: checked)?> {owner}<', page)
        assert action is not None and order is not None
        status, page, _ = self.post(
            action[1], order=order[1], owner=choice[1] if choice else "none"
        )
        return status, page

    def result(self, scope: UUID) -> tuple[int, int]:
        page = self.client.get(f"/conversations/{scope}/import").text
        found = re.search(r"(\d+) added, (\d+) skipped", page)
        assert found is not None
        return int(found[1]), int(found[2])

    def texts(self, scope: UUID) -> list[str | None]:
        return [row["text"] for row in self.store.messages(scope, 1000) or []]

    def events(self, scope: UUID) -> list[str]:
        with psycopg.connect(self.url) as admin:
            return [
                row[0]
                for row in admin.execute(
                    "SELECT type FROM ingest.events WHERE conversation_id = %s ORDER BY seq",
                    (scope,),
                )
            ]


@pytest.fixture
def owner() -> Iterator[Owner]:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    with psycopg.connect(url) as admin:
        if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROLE,)).fetchone():
            admin.execute(f"DROP OWNED BY {ROLE}")
            admin.execute(f"DROP ROLE {ROLE}")
    current = Owner(url)
    try:
        yield current
    finally:
        with psycopg.connect(url) as admin:
            admin.execute("DELETE FROM ingest.conversations WHERE channel = 'whatsapp'")
            admin.execute(f"DROP OWNED BY {ROLE}")
            admin.execute(f"DROP ROLE {ROLE}")


def everything_stored(url: str) -> str:
    """Every row of every table as text."""
    with psycopg.connect(url) as admin:
        tables = admin.execute(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_type = 'BASE TABLE' "
            "AND table_schema IN ('ingest', 'crm', 'knowledge', 'relay', 'core')"
        ).fetchall()
        assert len(tables) > 20
        return "\n".join(
            str(row[0])
            for table in tables
            for row in admin.execute(
                sql.SQL("SELECT to_jsonb(t)::text FROM {} t").format(sql.Identifier(*table))
            )
        )


def test_repeat_and_longer_imports_add_only_new_messages(
    owner: Owner, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    scope = owner.create()
    assert owner.load(scope, FIRST)[0] == 303
    # Repeated lines are kept, in file order although they share one written minute.
    first = ["Could you bring the notes?", "yes", "yes", CANARY, "[attachment]"]
    assert owner.texts(scope) == first
    assert owner.result(scope) == (5, 1)
    assert owner.events(scope) == ["message.created"] * 5

    # The same file, and then the same messages in a file with different bytes.
    for data in (FIRST, FIRST.replace("\n", "\r\n")):
        assert owner.load(scope, data)[0] == 303
        assert owner.result(scope) == (0, 6)
    assert owner.texts(scope) == first and len(owner.events(scope)) == 5

    longer = FIRST + "20/12/2025, 09:17 - Dana: thanks\n20/12/2025, 09:18 - Robin: yes\n"
    assert owner.load(scope, longer)[0] == 303
    assert owner.result(scope) == (2, 6)
    assert owner.texts(scope) == [*first, "thanks", "yes"]
    assert owner.events(scope) == ["message.created"] * 7

    with psycopg.connect(owner.url, row_factory=dict_row) as admin:
        rows = admin.execute(
            "SELECT from_me, author_key, channel, dedupe_ordinal FROM ingest.messages "
            "WHERE conversation_id = %s ORDER BY sent_ts_ms, id",
            (scope,),
        ).fetchall()
        assert [row["from_me"] for row in rows] == [False, True, True, False, False, False, True]
        assert [row["dedupe_ordinal"] for row in rows[1:3]] == [0, 1]
        assert {row["channel"] for row in rows} == {"whatsapp"}
        assert len({row["author_key"] for row in rows}) == 2
    # Bodies are encrypted. File names are not kept at all, nor is anything logged.
    stored = everything_stored(owner.url)
    assert "Dana" in stored
    for secret in (CANARY, CANARY.encode().hex(), "canary-file", "canary-upload"):
        assert secret not in stored and secret not in caplog.text


def test_generated_exports_import_once(owner: Owner) -> None:
    for platform in ("ios", "android"):
        scope = owner.create()
        data, truth = generate(SEED, Variant(platform, True))
        expected = sum(line.kind != "system" for line in truth)
        for added in (expected, 0):
            assert owner.load(scope, data, owner="Example Owner")[0] == 303
            assert owner.result(scope) == (added, len(truth) - added)
        assert len(owner.texts(scope)) == expected


def test_disabled_conversations_refuse_at_every_step(owner: Owner) -> None:
    scope = owner.create()
    status, page = owner.upload(scope, FIRST)
    action = re.search(r'action="(/conversations/[^"]+/import/[^"]+)"', page)
    assert status == 200 and action is not None
    assert owner.post(f"/settings/{scope}/disable")[0] == 303
    assert owner.upload(scope, FIRST)[0] == 404
    assert owner.post(action[1], order="dmy", owner="none")[0] == 404
    signal = owner.store.enable(str(uuid4()), "direct", "Synthetic Signal contact")
    assert owner.upload(signal, FIRST)[0] == 404

    # The database refuses too, whatever the page checked before.
    export = parse_export(FIRST.encode())
    assert isinstance(export, Export)
    for refused in (scope, signal, uuid4()):
        with pytest.raises(ImportUnavailable):
            owner.sessions.authorized_write(
                owner.token,
                lambda tx, target=refused: import_export(  # type: ignore[misc]
                    tx, owner.protector, target, export, digest="d", owner=None
                ),
            )
        for call in (
            "SELECT ingest.web_import_senders(%s, NULL, ARRAY['Dana'])",
            "SELECT ingest.web_import_messages(%s, 'd', NULL, 'dmy', 0, '{}', '{}', '{}', '{}', "
            "'{}', '{}', 1, '{}')",
        ):
            with (
                psycopg.connect(owner.web_url) as connection,
                pytest.raises(psycopg.errors.InvalidParameterValue),
            ):
                connection.execute(call.encode(), (refused,))
        assert owner.events(refused) == []

    assert owner.post(f"/settings/{scope}/enable", knowledge="no")[0] == 303
    assert owner.load(scope, FIRST)[0] == 303
    assert owner.result(scope) == (5, 1)


def test_disabling_waits_for_a_running_import(owner: Owner) -> None:
    scope = owner.create()
    export = parse_export(FIRST.encode())
    assert isinstance(export, Export)
    with psycopg.connect(owner.web_url, row_factory=dict_row) as running:
        import_export(running, owner.protector, scope, export, digest="d", owner=None)
        with psycopg.connect(owner.web_url, options="-c lock_timeout=100") as other:
            with pytest.raises(psycopg.errors.LockNotAvailable):
                other.execute(
                    "UPDATE ingest.conversations SET enabled = false WHERE id = %s", (scope,)
                )
    assert len(owner.texts(scope)) == 5


def test_simultaneous_imports_add_each_message_once(owner: Owner) -> None:
    scope = owner.create()

    def load(digest: str) -> None:
        export = parse_export(FIRST.encode())
        assert isinstance(export, Export)
        owner.sessions.authorized_write(
            owner.token,
            lambda tx: import_export(
                tx, owner.protector, scope, export, digest=digest, owner="Robin"
            ),
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(load, "abcd"))
    assert len(owner.texts(scope)) == 5 and len(owner.events(scope)) == 5


def test_a_deletion_in_a_later_export_erases_and_stays_erased(owner: Owner) -> None:
    scope = owner.create()
    owner.load(scope, FIRST)
    later = FIRST.replace(CANARY, "This message was deleted")
    assert owner.load(scope, later)[0] == 303
    expected = ["Could you bring the notes?", "yes", "yes", None, "[attachment]"]
    assert owner.texts(scope) == expected
    assert owner.events(scope) == ["message.created"] * 5 + ["message.erased"]
    # Neither the first file nor an older one with other bytes brings the text back.
    for data in (FIRST, FIRST + "20/12/2025, 09:30 - Dana: later\n"):
        owner.load(scope, data)
    assert owner.texts(scope) == [*expected, "later"]
    with psycopg.connect(owner.url) as admin:
        assert admin.execute(
            "SELECT erased_reason FROM ingest.messages "
            "WHERE conversation_id = %s AND body_enc IS NULL",
            (scope,),
        ).fetchall() == [("remote",)]


def minute(*bodies: str) -> str:
    """An export where Dana wrote everything in one minute."""
    return "".join(f"20/12/2025, 09:15 - Dana: {body}\n" for body in ("start", *bodies))


MARK = "This message was deleted"


@pytest.mark.parametrize(
    "exports",
    [
        [("U edited", CANARY), ("U edited", MARK), ("U", CANARY)],
        [("U edited", MARK), ("U", CANARY)],
        [("U", "X", CANARY), ("U edited", MARK, CANARY), ("U edited", MARK, MARK)],
    ],
)
def test_withdrawn_text_does_not_survive_an_edit_beside_it(
    owner: Owner, exports: list[tuple[str, ...]]
) -> None:
    scope = owner.create()
    for bodies in exports:
        assert owner.load(scope, minute(*bodies))[0] == 303
    assert [body for body in owner.texts(scope) if body] == ["start", "U edited"]
    if len(exports[-1]) == 3:
        assert owner.events(scope).count("message.erased") == 3


def test_the_same_file_with_other_answers_is_refused_and_changes_nothing(owner: Owner) -> None:
    scope = owner.create()
    assert owner.load(scope, FIRST, owner="nobody")[0] == 303
    status, page = owner.load(scope, FIRST)
    assert status == 422 and "already imported here with other answers" in page
    longer = FIRST + "20/12/2025, 09:18 - Dana: later\n"
    assert owner.load(scope, longer, owner="nobody")[0] == 303
    assert owner.result(scope) == (1, 6)

    scope = owner.create()
    ambiguous = "02/01/2025, 09:14 - Dana: one\n03/01/2025, 09:15 - Dana: two\n"
    assert owner.load(scope, ambiguous)[0] == 303
    assert owner.load(scope, ambiguous, read_as="mdy")[0] == 422
    # Nor does a file that adds nothing change the date order shown for the next one.
    same_date = "01/01/2025, 09:14 - Dana: \n"
    assert owner.load(scope, same_date, read_as="mdy")[0] == 303
    assert owner.result(scope)[0] == 0
    longer = ambiguous + "04/01/2025, 09:15 - Dana: three\n"
    assert "were read day first" in owner.upload(scope, longer)[1]
    assert owner.load(scope, longer)[0] == 303
    assert owner.texts(scope) == ["one", "two", "three"]


def test_the_owner_cannot_change_between_imports(owner: Owner) -> None:
    scope = owner.create()
    owner.load(scope, FIRST)
    longer = FIRST + "20/12/2025, 09:18 - Dana: later\n"
    status, page = owner.load(scope, longer, owner="Dana")
    assert status == 422 and "another participant as you" in page
    assert owner.load(scope, longer, owner="nobody")[0] == 422
    assert len(owner.texts(scope)) == 5 and len(owner.events(scope)) == 5


def test_one_name_in_two_conversations_stays_two_contacts(owner: Owner) -> None:
    scopes = [owner.create(), owner.create()]
    for scope in scopes:
        owner.load(scope, FIRST)
    names = [
        row["display_name"]
        for row in owner.sessions.authorized_read(
            owner.token, lambda tx: Contacts().render_index(tx, lambda rows: rows)
        )
    ]
    assert names.count("Dana") == 2 and "Robin" not in names


def test_the_web_role_cannot_write_messages_outside_the_import(owner: Owner) -> None:
    first, second = owner.create(), owner.create()
    owner.load(first, FIRST)
    with psycopg.connect(owner.web_url) as connection:
        for table in ("messages", "events", "contacts", "identities", "import_runs"):
            for privilege in ("INSERT", "UPDATE", "DELETE"):
                assert connection.execute(
                    "SELECT has_table_privilege(%s, %s)", (f"ingest.{table}", privilege)
                ).fetchone() == (False,)
        found = connection.execute(
            "SELECT id, author_identity_id FROM ingest.messages "
            "WHERE conversation_id = %s AND NOT from_me LIMIT 1",
            (first,),
        ).fetchone()
        assert found is not None
        message, author = found
        # An erasure reaches only the named conversation, and so does an author.
        connection.execute(
            "SELECT ingest.web_import_messages(%s, 'd', NULL, 'dmy', 0, '{}', '{}', '{}', '{}', "
            "'{}', '{}', 1, %s)",
            (second, [message]),
        )
        assert connection.execute(
            "SELECT erased_at FROM ingest.messages WHERE id = %s", (message,)
        ).fetchone() == (None,)
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            connection.execute(
                "SELECT ingest.web_import_messages(%s, 'd', NULL, 'dmy', 0, %s, %s, '{1}', '{0}', "
                "'{text}', ARRAY['x'::bytea], 1, '{}')",
                (second, [uuid4()], [author]),
            )
