import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from relance.ingest.identity import ContactBook, ContactConflict
from relance.ingest.store import IngestStore
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.contacts import Contacts
from relance.web.merges import SHOWN, MergePage, Merges, Side, Suggestion, match_key, readable

START = datetime(2025, 12, 20, tzinfo=UTC)


@pytest.mark.parametrize(
    "variant",
    [
        "dana example",
        "  DANA \n EXAMPLE ",
        "Da\u200bna Exam\u00adple",
        "\u202eDana Example\u202c",
        "\uff24\uff41\uff4e\uff41 Example",
        "Dana\u3164 Example\ufe0f",
    ],
)
def test_matching_ignores_what_a_reader_cannot_see(variant: str) -> None:
    assert match_key(variant) == match_key("Dana Example")


def test_unusable_and_look_alike_names_do_not_match() -> None:
    assert match_key("\u200b\u3164 ") == ""
    assert match_key("Signal  Contact") == ""
    assert match_key("D\u0430na") != match_key("Dana")  # a Cyrillic letter
    assert readable("Da\u202ena\n") == "Da[U+202E]na[U+000A]"
    assert readable("Dana Example") == "Dana Example"
    assert readable("Dana \u2764\ufe0f") == "Dana \u2764\ufe0f"


class Tables:
    """Answers the module's reads. Records what it writes."""

    def __init__(self) -> None:
        self.people: list[dict[str, Any]] = []
        self.dismissed: list[dict[str, Any]] = []
        self.kept: list[dict[str, Any]] = []
        self.merges: list[dict[str, Any]] = []
        self.written: list[tuple[str, Any]] = []

    def add(
        self,
        name: str,
        channel: str,
        *,
        contact: UUID | None = None,
        age: int = 0,
        seen: bool = True,
    ) -> UUID:
        contact = contact or uuid4()
        self.people.append(
            {
                "id": uuid4(),
                "contact_id": contact,
                "channel": channel,
                "first_seen": START + timedelta(days=age),
                "display_name": name,
                "conversation_id": uuid4() if seen else None,
                "title": "Fixture\u202e chat" if seen else None,
            }
        )
        return contact

    def execute(self, query: str, params: Any = None) -> MagicMock:
        rows: list[dict[str, Any]] = []
        if "ORDER BY id FOR UPDATE" in query:
            rows = [{"id": contact} for contact in set(params[0])]
        elif "FROM ingest.identities identity" in query and "seen" in query:
            rows = self.people
        elif "merge_dismissals (" in query or query.startswith("UPDATE ingest.identities"):
            self.written.append((query, params))
            rows = [{"id": uuid4()}]
        elif "FROM ingest.merge_dismissals" in query:
            rows = self.dismissed
        elif "knowledge.notes" in query:
            rows = self.kept
        elif "FROM ingest.merge_log log" in query:
            rows = self.merges
        elif "INSERT INTO ingest.merge_log" in query:
            self.written.append((query, params))
            rows = [{"id": 7}]
        cursor = MagicMock()
        cursor.fetchall.return_value = rows
        cursor.fetchone.return_value = rows[0] if rows else None
        return cursor


def merges() -> Merges:
    book = ContactBook("postgresql:///synthetic_test")
    book._connect = MagicMock(side_effect=AssertionError)  # type: ignore[method-assign]
    return Merges(book)


def test_only_a_whatsapp_only_contact_is_offered_to_a_visible_signal_contact() -> None:
    tables = Tables()
    signal = tables.add("Dana", "signal")
    whatsapp = tables.add("dana", "whatsapp", age=1)
    hidden = tables.add("Robin", "signal", seen=False)
    tables.add("Robin", "whatsapp")
    both = tables.add("Sam", "signal", seen=False)
    tables.add("Sam", "whatsapp", contact=both)  # already on both channels
    tables.add("Sam", "whatsapp")
    tables.kept = [{"contact_id": whatsapp}]
    tables.merges = [{"source_name": "a\u200b", "target_name": "b"}]

    page = merges().page(tables)  # type: ignore[arg-type]

    assert [(pair.whatsapp.contact, pair.signal.contact) for pair in page.suggestions] == [
        (whatsapp, signal)
    ]
    assert hidden not in {pair.signal.contact for pair in page.suggestions}
    assert page.kept_apart == {whatsapp} and page.waiting == 0
    assert page.merges[0]["source_name"] == "a[U+200B]"
    assert page.suggestions[0].signal.conversations[0][1] == "Fixture[U+202E] chat"
    assert not page.suggestions[0].shared_name
    assert tables.written == []


def test_later_names_cannot_push_an_earlier_suggestion_off_the_page() -> None:
    tables = Tables()
    signal = tables.add("Robin", "signal")
    whatsapp = tables.add("Robin", "whatsapp")
    for day in range(SHOWN):
        tables.add("Dana", "signal", age=day + 1)
    tables.add("Dana", "whatsapp", age=1)

    page = merges().page(tables)  # type: ignore[arg-type]

    first = page.suggestions[0]
    assert (first.whatsapp.contact, first.signal.contact) == (whatsapp, signal)
    assert len(page.suggestions) == SHOWN and page.waiting == 1
    assert page.suggestions[1].shared_name


def test_confirm_and_dismiss_require_a_current_suggestion() -> None:
    tables = Tables()
    signal = tables.add("Dana", "signal")
    whatsapp = tables.add("Dana", "whatsapp")
    other = tables.add("Robin", "signal")
    views = merges()
    for change in (views.confirm, views.dismiss):
        with pytest.raises(ContactConflict, match="no longer available"):
            change(tables, whatsapp, other)  # type: ignore[arg-type]
    assert tables.written == []

    views.confirm(tables, whatsapp, signal)  # type: ignore[arg-type]
    assert tables.written[0][1] == (signal, whatsapp)
    assert tables.written[1][1][:2] == (whatsapp, signal)

    tables.written.clear()
    views.dismiss(tables, whatsapp, signal)  # type: ignore[arg-type]
    pair = sorted(row["id"] for row in tables.people[:2])
    assert [params for _, params in tables.written] == [pair]

    tables.dismissed = [{"first_identity_id": pair[0], "second_identity_id": pair[1]}]
    assert views.page(tables).suggestions == []  # type: ignore[arg-type]
    with pytest.raises(ContactConflict):
        views.confirm(tables, whatsapp, signal)  # type: ignore[arg-type]


def test_merge_routes_need_a_session_and_the_form_token() -> None:
    sessions = MagicMock(spec=Sessions)
    views = MagicMock(spec=Merges)
    txn = MagicMock()
    token = secrets.token_urlsafe(32)
    sessions.active.side_effect = lambda supplied: supplied == token
    sessions.csrf.return_value = "fixture-csrf"
    sessions.authorized_write.side_effect = lambda supplied, write: write(txn)
    sessions.authorized_read.side_effect = lambda supplied, read: read(txn)
    whatsapp, signal = uuid4(), uuid4()
    pair = Suggestion(
        Side(whatsapp, "<dana>", "dana", frozenset(), [(uuid4(), "Chat")], START, True),
        Side(signal, "Dana", "dana", frozenset(), [(uuid4(), "Chat")], START, False),
        True,
    )
    views.page.return_value = MergePage(
        [pair],
        2,
        {whatsapp},
        [{"id": 7, "source_name": "Sam", "target_name": "Sam", "target_id": signal}],
    )

    def app(with_merges: Merges | None) -> TestClient:
        return TestClient(
            create_app(
                MagicMock(spec=IngestStore),
                sessions,
                MagicMock(),
                ["relance.example.test"],
                contacts=MagicMock(spec=Contacts),
                merges=with_merges,
            ),
            base_url="https://relance.example.test",
            follow_redirects=False,
        )

    form = {"whatsapp": str(whatsapp), "signal": str(signal), "csrf": "fixture-csrf"}
    with app(views) as web:
        assert web.get("/contacts/suggestions").headers["location"] == "/login"
        assert web.post("/contacts/suggestions/confirm", data=form).status_code == 401
        assert web.post("/contacts/merges/7/undo", data={"csrf": "x"}).status_code == 401
        web.cookies.set(SESSION, token, domain="relance.example.test")
        page = web.get("/contacts/suggestions").text
        assert "&lt;dana&gt;" in page and "2 more" in page and "hidden characters" in page
        assert 'action="/contacts/merges/7/undo"' in page
        for path in ("confirm", "dismiss"):
            url = f"/contacts/suggestions/{path}"
            assert web.post(url, data={**form, "csrf": "wrong"}).status_code == 403
            assert web.post(url, data={**form, "signal": "x"}).status_code == 422
        assert web.post("/contacts/suggestions/other", data=form).status_code == 404
        assert web.post("/contacts/merges/7/undo", data={"csrf": "wrong"}).status_code == 403
        views.confirm.assert_not_called()
        views.dismiss.assert_not_called()
        views.undo.assert_not_called()

        assert web.post("/contacts/suggestions/confirm", data=form).status_code == 303
        views.confirm.assert_called_once_with(txn, whatsapp, signal)
        assert web.post("/contacts/suggestions/dismiss", data=form).status_code == 303
        views.dismiss.assert_called_once_with(txn, whatsapp, signal)
        assert web.post("/contacts/merges/7/undo", data={"csrf": "fixture-csrf"}).status_code == 303
        views.undo.assert_called_once_with(txn, 7)
        views.undo.side_effect = ContactConflict("The requested merge is unavailable")
        assert web.post("/contacts/merges/7/undo", data={"csrf": "fixture-csrf"}).status_code == 409
    with app(None) as web:
        web.cookies.set(SESSION, token, domain="relance.example.test")
        assert web.get("/contacts/suggestions").status_code == 404
