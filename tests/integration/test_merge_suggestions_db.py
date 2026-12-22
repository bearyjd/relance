"""P4-07: merge suggestions through the web app, as the restricted web role."""

import os
import re
import secrets
from collections.abc import Iterator
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import psycopg
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.identity import ContactBook
from relance.ingest.store import IngestStore
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.contacts import Contacts
from relance.web.merges import Merges

SELF = UUID("00000000-0000-4000-8000-000000000001")
ROLE = "relance_merge_fixture"
HOST = "relance.example.test"
PAGE = "/contacts/suggestions"


class Owner:
    """A signed-in browser. The app connects as a login role holding only the web grants."""

    def __init__(self, url: str) -> None:
        self.url = url
        protector = FieldProtector(secrets.token_bytes(32))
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
        self.ingest = IngestStore(url, protector, SELF)
        self.sessions = Sessions(self.web_url, PasswordHasher().hash(secrets.token_urlsafe(32)))
        self.token = self.sessions.create()
        self.client = TestClient(
            create_app(
                IngestStore(self.web_url, protector, SELF),
                self.sessions,
                AsyncMock(),
                [HOST],
                protector=protector,
                contacts=Contacts(),
                merges=Merges(ContactBook(self.web_url)),
            ),
            base_url=f"https://{HOST}",
            follow_redirects=False,
        )
        self.client.cookies.set(SESSION, self.token)
        self.scopes: list[UUID] = []
        self.stamp = 1_760_000_000_000

    def post(self, path: str, **values: str) -> int:
        values.setdefault("csrf", self.sessions.csrf(self.token))
        return self.client.post(path, data=values).status_code

    def page(self) -> str:
        response = self.client.get(PAGE)
        assert response.status_code == 200, response.text
        return response.text

    def offered(self) -> list[tuple[str, str]]:
        return re.findall(
            r'action="/contacts/suggestions/confirm".*?name="whatsapp" value="([^"]+)">'
            r'\s*<input type="hidden" name="signal" value="([^"]+)"',
            self.page(),
            re.DOTALL,
        )

    def signal(self, name: str) -> UUID:
        sender = str(uuid4())
        self.scopes.append(self.ingest.enable(sender, "direct", f"Signal chat {len(self.scopes)}"))
        self.stamp += 1
        assert self.ingest.ingest(
            {
                "sourceUuid": sender,
                "sourceName": name,
                "dataMessage": {"timestamp": self.stamp, "message": "Synthetic fixture"},
            }
        )
        return self.contact("aci", sender)

    def whatsapp(self, name: str, scope: UUID | None = None) -> tuple[UUID, UUID]:
        if scope is None:
            response = self.client.post(
                "/settings/whatsapp",
                data={
                    "csrf": self.sessions.csrf(self.token),
                    "title": f"WhatsApp chat {len(self.scopes)}",
                    "kind": "direct",
                    "knowledge": "no",
                },
            )
            scope = UUID(response.headers["location"].split("/")[2])
            self.scopes.append(scope)
        export = f"20/12/2025, 09:15 - {name}: Synthetic fixture\n".encode()
        upload = self.client.post(
            f"/conversations/{scope}/import",
            data={"csrf": self.sessions.csrf(self.token)},
            files={"file": ("chat.txt", export)},
        )
        action = re.search(r'action="(/conversations/[^"]+/import/[^"]+)"', upload.text)
        assert action is not None, upload.text
        assert self.post(action[1], order="dmy", owner="none") == 303
        return self.contact("wa_name", f"{scope}:{name}"), scope

    def contact(self, kind: str, value: str) -> UUID:
        with psycopg.connect(self.url) as admin:
            row = admin.execute(
                "SELECT contact_id FROM ingest.identities WHERE kind = %s AND value = %s",
                (kind, value),
            ).fetchone()
        assert row is not None
        return UUID(str(row[0]))

    def state(self) -> tuple[list[tuple[object, ...]], int, int]:
        """Everything a suggestion could change."""
        with psycopg.connect(self.url) as admin:
            identities = admin.execute(
                "SELECT i.id, i.contact_id, c.display_name FROM ingest.identities i "
                "JOIN ingest.contacts c ON c.id = i.contact_id ORDER BY i.id"
            ).fetchall()
            merged = admin.execute(
                "SELECT count(*) FROM ingest.merge_log WHERE undone_at IS NULL"
            ).fetchone()
            dismissed = admin.execute("SELECT count(*) FROM ingest.merge_dismissals").fetchone()
        assert merged is not None and dismissed is not None
        return identities, merged[0], dismissed[0]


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
            admin.execute(
                "UPDATE ingest.conversations SET enabled = false WHERE id = ANY(%s)",
                (current.scopes,),
            )
            admin.execute(f"DROP OWNED BY {ROLE}")
            admin.execute(f"DROP ROLE {ROLE}")


def name() -> str:
    return f"Dana {secrets.token_hex(4)}"


def test_nothing_changes_until_confirmed_and_undo_restores(owner: Owner) -> None:
    person = name()
    signal = owner.signal(person)
    other = owner.signal(name())
    whatsapp, _ = owner.whatsapp(person.upper())
    pair = {"whatsapp": str(whatsapp), "signal": str(signal)}
    with psycopg.connect(owner.url) as admin:
        admin.execute("INSERT INTO crm.contact_prefs VALUES (%s, true)", (whatsapp,))
    before = owner.state()

    assert (str(whatsapp), str(signal)) in owner.offered()
    assert "has notes or VIP status" in owner.page()
    assert owner.post(f"{PAGE}/confirm", **pair, csrf="wrong") == 403
    # Only a suggested pair can be merged: not another contact, and not the other way round.
    assert owner.post(f"{PAGE}/confirm", whatsapp=str(whatsapp), signal=str(other)) == 409
    assert owner.post(f"{PAGE}/confirm", whatsapp=str(signal), signal=str(whatsapp)) == 409
    assert owner.post(f"{PAGE}/confirm", whatsapp=str(signal), signal=str(signal)) == 409
    assert owner.state() == before

    assert owner.post(f"{PAGE}/confirm", **pair) == 303
    assert owner.post(f"{PAGE}/confirm", **pair) == 409
    assert (str(whatsapp), str(signal)) not in owner.offered()
    merged = owner.client.get(f"/contacts/{signal}").text
    assert "WhatsApp chat" in merged and "Signal chat" in merged
    merge = re.search(r'action="(/contacts/merges/\d+/undo)"', owner.page())
    assert merge is not None

    assert owner.post(merge[1]) == 303
    assert owner.state() == before
    assert owner.post(merge[1]) == 409
    assert (str(whatsapp), str(signal)) in owner.offered()


def test_a_dismissal_survives_new_messages_and_later_merges(owner: Owner) -> None:
    person = name()
    signal = owner.signal(person)
    first, scope = owner.whatsapp(person)
    pair = {"whatsapp": str(first), "signal": str(signal)}
    assert owner.post(f"{PAGE}/dismiss", **pair) == 303
    assert owner.offered() == []
    assert owner.post(f"{PAGE}/confirm", **pair) == 409
    assert owner.post(f"{PAGE}/dismiss", **pair) == 409

    owner.whatsapp(person, scope)
    assert owner.offered() == []
    # A second chat is a second identity: it is offered, the dismissed one still is not.
    second, _ = owner.whatsapp(person)
    assert owner.offered() == [(str(second), str(signal))]
    assert owner.post(f"{PAGE}/confirm", whatsapp=str(second), signal=str(signal)) == 303
    assert owner.offered() == []

    # A dismissal holds no more than the identities, and goes when one of them is purged.
    with psycopg.connect(owner.url) as admin:
        counted = "SELECT count(*) FROM ingest.merge_dismissals"
        assert admin.execute(counted).fetchone() == (1,)
        admin.execute("DELETE FROM ingest.messages WHERE conversation_id = %s", (scope,))
        admin.execute("DELETE FROM ingest.identities WHERE contact_id = %s", (first,))
        assert admin.execute(counted).fetchone() == (0,)


def test_hostile_names_neither_merge_nor_hide_a_merge(owner: Owner) -> None:
    person = name()
    real = owner.signal(person)
    hidden = owner.signal(f"\u202e{person[:2]}\u200b{person[2:]}")
    markup = owner.signal('<script>x</script>" name="signal')
    whatsapp, scope = owner.whatsapp(person)
    before = owner.state()

    page = owner.page()
    # Both are offered, the earlier contact first, each with what tells them apart.
    assert owner.offered() == [(str(whatsapp), str(real)), (str(whatsapp), str(hidden))]
    assert "More than one Signal contact uses this name" in page
    assert "[U+202E]" in page and "[U+200B]" in page
    assert "\u202e" not in page and "\u200b" not in page
    assert "<script>" not in page and str(markup) not in page
    assert owner.state() == before

    # Withdrawing consent withdraws the suggestion, and a stale form cannot merge.
    assert owner.post(f"/settings/{scope}/disable") == 303
    assert owner.offered() == []
    assert owner.post(f"{PAGE}/confirm", whatsapp=str(whatsapp), signal=str(real)) == 409
    assert owner.state() == before


def test_web_role_cannot_rename_contacts_or_forget_dismissals(owner: Owner) -> None:
    for statement in (
        "UPDATE ingest.contacts SET display_name = 'x'",
        "DELETE FROM ingest.merge_dismissals",
        "DELETE FROM ingest.merge_log",
        "UPDATE ingest.identities SET value = 'x'",
        "SELECT value FROM ingest.identities",
    ):
        with (
            psycopg.connect(owner.web_url) as web,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            web.execute(statement)
