import secrets
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from relance.db.fields import FieldProtector
from relance.extraction.queue import ExtractionQueue
from relance.ingest.store import IngestStore
from relance.web import purges
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.purges import (
    PurgeBusy,
    PurgeChanged,
    PurgePage,
    Purges,
    PurgeUnavailable,
    fold,
    matcher,
    name_terms,
)

PROTECTOR = FieldProtector(secrets.token_bytes(32))
TARGET = uuid4()
SEEN = "a" * 64


@pytest.mark.parametrize(
    "name,body,found",
    [
        ("Dana Example", "ask DANA about it", True),
        ("Dana Example", "Danae is someone else", False),
        ("Dana Example", "for example", True),  # a listed match can be about someone else
        ("Dana Example", "\uff24\uff41\uff4e\uff41!", True),
        ("Jo", "Jo said so", True),
        ("Jo Example", "Jo said so", True),
        ("Example Jo", "jo said so", True),
        ("Al Smith", "did you ask al about it", True),
        ("Li Na", "na yesterday, li today", True),
        ("Mary-Jane Watson", "mary jane called", True),
        ("Mary\u2011Jane", "ask Jane", True),
        ("Example_Dana", "ask Dana", True),
        ("Dana\U0001f338", "ask Dana", True),
        ("O\u2019Brien", "o'brien called", True),
        ("Dana", "D\u00ada\u200bna called", True),
        ("Dana", "Dana\u3055\u3093", True),
        ("Dana Example", "ask _Dana_", True),
        ("J P", "J.  P. or j  p", True),
        ("Maria de la Cruz", "de la calle", False),
        ("Dana B Example", "plan b", False),
        ("+1 202 555 0101", "555 people", False),
        ("+1 202 555 0101", "call +1 202 555 0101", True),
        ("\u674e \u5a1c", "\u660e\u5929\u674e\u5a1c\u6765", True),
        ("a.b (c", "a.b", True),
        ("a.b (c", "aXb", False),
        ("\u7530\u4e2d", "\u660e\u65e5\u7530\u4e2d\u3055\u3093\u3068", True),
    ],
)
def test_names_are_matched_as_words(name: str, body: str, found: bool) -> None:
    assert (matcher(name_terms([name])[0]).search(fold(body)) is not None) is found


def test_what_is_not_looked_for_is_reported() -> None:
    assert name_terms(["", " \u200b", "Signal contact"]) == ([], [])
    assert name_terms(["Maria de la Cruz J."]) == (["maria", "cruz"], ["de", "la", "j"])
    assert name_terms(["Dana Al", "Al Example"]) == (["dana", "al", "example"], [])


class Tables:
    """Answers the module's reads in the order of its queries."""

    def __init__(self, kind: str = "contact") -> None:
        self.chat, self.identity = uuid4(), uuid4()
        self.scope: dict[str, Any] | None = {
            "contact_ids": [TARGET] if kind == "contact" else [],
            "identity_ids": [self.identity] if kind == "contact" else [],
            "conversation_ids": [self.chat],
            "seen": SEEN,
        }
        self.whole = [{"id": self.chat, "title": "Dana chat", "type": "direct"}]
        self.names = ["Dana Example"]
        self.chats = [{"id": uuid4(), "title": "Example team"}]
        self.bodies: list[dict[str, Any]] = []
        self.answer: str | None = "accepted"
        self.failing = False
        self.slow: tuple[str, ...] = ()  # queries that run into their time limit

    def transaction(self) -> nullcontext[None]:
        return nullcontext()

    def add(self, body: str | None) -> None:
        key = uuid4()
        self.bodies.append(
            {
                "id": key,
                "sent_ts_ms": 1000 - len(self.bodies),
                "key_version": 1,
                "body": None if body is None else PROTECTOR.protect("message", key, body),
            }
        )

    def execute(self, query: str, values: Any = None) -> MagicMock:
        result = MagicMock()
        if any(part in query for part in self.slow):
            raise psycopg.errors.QueryCanceled
        if "set_config" in query or query.startswith("SET LOCAL"):
            pass
        elif "web_purge_scope" in query:
            result.fetchone.return_value = self.scope
        elif "web_request_purge" in query:
            result.fetchone.return_value = {"answer": self.answer}
        elif "WITH source" in query:
            result.fetchone.return_value = {"messages": 3, "items": 2, "candidates": 1, "notes": 0}
        elif "SELECT id, title, type" in query:
            result.fetchall.return_value = self.whole
        elif "count(*) AS messages" in query:
            result.fetchall.return_value = [{"title": "Example team", "messages": 2}]
        elif "SELECT display_name" in query or "contact.display_name" in query:
            result.fetchall.return_value = [{"display_name": name} for name in self.names]
        elif "SELECT id, title, channel FROM" in query:
            result.fetchall.return_value = self.chats
        elif "message.body_enc" in query:
            assert "chat.enabled" in query
            rows = [
                row
                for row in self.bodies
                if values["stamp"] is None or row["sent_ts_ms"] < values["stamp"]
            ]
            result.fetchall.return_value = rows[: values["batch"]]
        elif "web_purge_contacts" in query:
            skipped, size = values
            result.fetchall.return_value = [
                {"id": uuid4(), "display_name": name, "whatsapp": name == "Wendy"}
                for name in self.names[skipped : skipped + size]
            ]
        elif "FROM core.purges" in query:
            result.fetchall.return_value = [
                {
                    "kind": "contact",
                    "cleared": False,
                    "failing": self.failing,
                    "requested_at": datetime(2026, 2, 3, 9, 15, tzinfo=UTC),
                }
            ]
        else:
            raise AssertionError(query)
        return result

    def page(self, kind: str = "contact") -> PurgePage:
        return Purges(PROTECTOR).page(self, kind, TARGET)  # type: ignore[arg-type]


def test_the_page_counts_mentions_across_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(purges, "SCAN_BATCH", 2)
    tables = Tables()
    for body in ("Did Dana call?", "nothing", "dana again", "nothing"):
        tables.add(body)
    page = tables.page()
    assert [(row["title"], row["messages"]) for row in page.matches] == [("Example team", 2)]
    assert (page.name, page.seen, page.incomplete, page.people) == ("Dana Example", SEEN, False, [])
    # What the page holds never shows up in a log or a traceback.
    assert "Dana" not in repr(page)


def test_the_page_says_when_it_could_not_check_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    tables = Tables()
    tables.add("Dana")
    tables.add(None)  # too large to open here
    page = tables.page()
    assert page.incomplete and page.matches[0]["messages"] == 1
    tables.bodies[1]["body"] = b"damaged"
    assert tables.page().incomplete
    del tables.bodies[1]
    assert not tables.page().incomplete
    monkeypatch.setattr(purges, "SCAN_MESSAGES", 0)
    assert tables.page().incomplete
    monkeypatch.undo()
    monkeypatch.setattr(purges, "SCAN_SECONDS", 0)
    assert tables.page().incomplete
    monkeypatch.undo()
    tables.slow = ("message.body_enc",)
    assert tables.page().incomplete
    tables = Tables("conversation")
    monkeypatch.setattr(purges, "MAX_NAMES", 1)
    tables.names = ["Dana", "Robin"]
    assert tables.page("conversation").incomplete


def test_a_contact_is_also_looked_for_by_the_titles_of_its_own_chats() -> None:
    tables = Tables()
    tables.names = ["Signal contact"]
    tables.whole[0]["title"] = "Quillon"
    tables.add("Quillon told me something")
    page = tables.page()
    assert (page.terms, page.matches[0]["messages"]) == (["quillon"], 1)


@pytest.mark.parametrize("kind", ["contact", "conversation"])
def test_slow_details_never_keep_the_owner_from_purging(kind: str) -> None:
    browser = Browser()
    browser.tables = Tables(kind)
    browser.tables.slow = ("WITH source", "count(*) AS messages", "contact.display_name")
    page = browser.client.get(f"/purge/{kind}/{TARGET}")
    assert page.status_code == 200
    assert f'name="seen" value="{SEEN}"' in page.text and re_checkbox(page.text)
    assert "Counting these took too long" in page.text
    assert ("Listing those conversations took too long" in page.text) is (kind == "contact")
    assert ("Listing them took too long" in page.text) is (kind == "conversation")
    assert ("Not every message could be checked" in page.text) is (kind == "conversation")


def test_the_screen_says_what_it_searched_for() -> None:
    browser = Browser()
    browser.tables.names = ["Dana B <i>Example</i>"]
    page = browser.client.get(f"/purge/contact/{TARGET}").text
    assert "were searched for &ldquo;<bdi>dana</bdi>&rdquo;" in page
    assert "too short or too common: &ldquo;<bdi>b</bdi>&rdquo;" in page
    assert "No name matches were found." in page
    browser.tables.names, browser.tables.whole = ["Signal contact"], []
    page = browser.client.get(f"/purge/contact/{TARGET}").text
    assert "No name was available to search for." in page
    assert "No name matches were found" not in page and "were searched for" not in page


def test_a_conversation_is_looked_for_by_its_people_and_title() -> None:
    tables = Tables("conversation")
    tables.names = ["Robin\u202e Example"]
    page = tables.page("conversation")
    assert page.name == "Dana chat" and page.people == ["Robin[U+202E] Example"]
    assert page.terms == ["dana", "chat", "robin", "example"]
    tables.whole[0].update(type="group", title="Book club")
    assert tables.page("conversation").terms == ["book club", "robin", "example"]
    tables.names, tables.whole[0]["title"] = [], " "
    page = tables.page("conversation")
    assert (page.name, page.terms, page.matches) == ("Unnamed", [], [])


def test_missing_targets_and_refused_requests() -> None:
    tables = Tables()
    view = Purges(PROTECTOR)
    connection: Any = tables
    view.record(connection, "contact", TARGET, SEEN)
    for answer, error in (
        ("gone", PurgeUnavailable),
        ("changed", PurgeChanged),
        (None, RuntimeError),
    ):
        tables.answer = answer
        with pytest.raises(error):
            view.record(connection, "contact", TARGET, SEEN)
    tables.scope = None
    with pytest.raises(PurgeUnavailable):
        tables.page()
    busy = MagicMock()
    for refusal in (psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled):
        busy.execute.side_effect = [None, refusal]
        with pytest.raises(PurgeBusy):
            view.record(busy, "contact", TARGET, SEEN)
    assert view.running(connection)[0]["requested_at"].startswith("2026-02-03")


class Browser:
    def __init__(self, *, wired: bool = True) -> None:
        self.tables = Tables()
        self.store = MagicMock(spec=IngestStore)
        self.store.configured_conversations.return_value = [
            {
                "id": self.tables.chat,
                "channel": "signal",
                "external_id": "x",
                "type": "direct",
                "title": "<b>Off</b>",
                "enabled": False,
                "knowledge_enabled": False,
            }
        ]
        self.sessions = MagicMock(spec=Sessions)
        self.sessions.csrf.return_value = "fixture-csrf"
        self.sessions.authorized_write.side_effect = lambda _token, write: write(self.tables)
        self.sessions.authorized_read.side_effect = lambda _token, read: read(self.tables)
        discovery = MagicMock()
        discovery.list_conversations.side_effect = ValueError
        self.client = TestClient(
            create_app(
                self.store,
                self.sessions,
                discovery,
                ["relance.example.test"],
                protector=PROTECTOR,
                purges=Purges(PROTECTOR) if wired else None,
            ),
            base_url="https://relance.example.test",
            follow_redirects=False,
        )
        self.client.cookies.set(SESSION, "first")

    def submit(self, kind: str = "contact", target: UUID = TARGET, **values: str) -> int:
        data = {"csrf": "fixture-csrf", "seen": SEEN, "confirm": "purge", **values}
        return self.client.post(f"/purge/{kind}/{target}", data=data).status_code


def test_the_screen_escapes_names_and_asks_for_confirmation() -> None:
    browser = Browser()
    browser.tables.names = ["<script>x</script>"]
    page = browser.client.get(f"/purge/contact/{TARGET}")
    assert page.status_code == 200
    assert "<script>x" not in page.text and "&lt;script&gt;x" in page.text
    assert f'name="seen" value="{SEEN}"' in page.text
    assert re_checkbox(page.text)
    settings = browser.client.get("/settings").text
    assert "Purges in progress" in settings
    assert f"/purge/conversation/{browser.tables.chat}" in settings
    assert "<b>Off</b>" not in settings
    assert "The last step failed" not in settings
    browser.tables.failing = True
    assert "The last step failed" in browser.client.get("/settings").text


def test_the_list_of_contacts_is_paged_and_escaped(monkeypatch: pytest.MonkeyPatch) -> None:
    browser = Browser()
    monkeypatch.setattr(purges, "PEOPLE_PAGE", 2)
    browser.tables.names = ["<script>x</script>", "", "Wendy"]
    first = browser.client.get("/purge/contact").text
    assert "&lt;script&gt;x" in first and "<script>x" not in first and "Unnamed" in first
    assert "?page=2" in first and "Previous page" not in first and "Wendy" not in first
    second = browser.client.get("/purge/contact?page=2").text
    assert '[WA] <bdi class="name">Wendy</bdi>' in second
    assert "?page=1" in second and "Next page" not in second
    assert "No contacts on this page." in browser.client.get("/purge/contact?page=9").text
    browser.tables.names = []
    assert "No contacts to purge." in browser.client.get("/purge/contact").text
    for page in ("0", "10001", "x"):
        assert browser.client.get(f"/purge/contact?page={page}").status_code == 422
    browser.client.cookies.clear()
    browser.sessions.active.return_value = False
    assert browser.client.get("/purge/contact").status_code == 303


def re_checkbox(page: str) -> bool:
    return 'type="checkbox" name="confirm" value="purge" required' in page


def test_the_request_needs_a_session_a_token_and_a_confirmation() -> None:
    browser = Browser()
    assert browser.submit() == 303
    assert browser.submit(csrf="wrong") == 403
    assert browser.submit(confirm="") == 422
    assert browser.submit(confirm="on") == 422
    assert browser.submit(kind="everything") == 404
    for answer, status in (("gone", 404), ("changed", 409)):
        browser.tables.answer = answer
        assert browser.submit() == status
    browser.tables.scope = None
    assert browser.client.get(f"/purge/contact/{TARGET}").status_code == 404
    assert browser.client.get("/purge/contact/not-an-id").status_code == 422
    browser.sessions.authorized_write.side_effect = PurgeBusy
    assert browser.submit() == 503
    browser.client.cookies.clear()
    browser.sessions.active.return_value = False
    assert browser.client.get(f"/purge/contact/{TARGET}").status_code == 303
    assert browser.submit() in {303, 401, 403}
    assert browser.sessions.authorized_write.call_count == 4


def test_without_the_feature_there_is_no_screen_or_link() -> None:
    browser = Browser(wired=False)
    assert browser.client.get(f"/purge/contact/{TARGET}").status_code == 404
    assert browser.submit() == 404
    assert browser.client.get("/purge/contact").status_code == 404
    assert "/purge/" not in browser.client.get("/settings").text


def test_a_page_read_before_a_purge_step_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = MagicMock()
    row = connection.execute.return_value.fetchone
    monkeypatch.setattr(
        "relance.extraction.queue.psycopg.connect", lambda *_, **__: nullcontext(connection)
    )
    queue = ExtractionQueue("unused")
    row.return_value = (5, 2)
    assert queue.position() == (5, 2)
    assert queue.consume(5, [], purges=1) is False
    assert queue.consume(5, [], purges=2) is True
    assert queue.consume(5, []) is True
    row.return_value = (True,)
    assert queue.advance_purge(limit=7) is True
    assert connection.execute.call_args.args == ("SELECT core.advance_purge(%s)", (7,))
    row.return_value = None
    for call in (queue.position, queue.advance_purge):
        with pytest.raises(RuntimeError):
            call()


def test_a_refused_purge_step_is_postponed_and_still_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = MagicMock()
    execute = connect.return_value.__enter__.return_value.execute
    connect.return_value.__exit__.return_value = False
    monkeypatch.setattr("relance.extraction.queue.psycopg.connect", connect)
    queue = ExtractionQueue("unused")
    for postponed in (MagicMock(), psycopg.OperationalError("synthetic")):
        execute.side_effect = [None, psycopg.errors.QueryCanceled(), postponed]
        with pytest.raises(psycopg.errors.QueryCanceled):
            queue.advance_purge()
        assert execute.call_args.args == ("SELECT core.postpone_purge()",)
    # Without an answer from the server there is nothing to postpone.
    connect.reset_mock()
    connect.side_effect = psycopg.OperationalError("synthetic")
    with pytest.raises(psycopg.OperationalError):
        queue.advance_purge()
    connect.assert_called_once()
