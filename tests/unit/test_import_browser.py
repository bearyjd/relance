import asyncio
import logging
import re
import secrets
from collections.abc import Iterator
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from relance.db.fields import FieldProtector
from relance.ingest.store import IngestStore
from relance.ingest.whatsapp_import import ImportRefused, ImportUnavailable
from relance.web import browser, uploads
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app

CANARY = "canary-body-text"
EXPORT = f"20/12/2025, 09:14 - Dana: {CANARY}\n20/12/2025, 09:15 - <b>Robin</b>: hi\n".encode()
AMBIGUOUS = f"02/01/2025, 09:14 - Dana: {CANARY}\n03/01/2025, 09:15 - Robin: hi\n".encode()
SCOPE = uuid4()
URL = f"/conversations/{SCOPE}/import"


class Page:
    def __init__(self) -> None:
        self.store = MagicMock(spec=IngestStore)
        self.row = {
            "id": SCOPE,
            "channel": "whatsapp",
            "external_id": str(SCOPE),
            "type": "direct",
            "title": "Example chat",
            "enabled": True,
            "knowledge_enabled": False,
        }
        self.store.configured_conversations.return_value = [self.row]
        self.sessions = MagicMock(spec=Sessions)
        self.sessions.csrf.return_value = "fixture-csrf"
        self.sessions.authorized_write.side_effect = lambda _token, write: write(MagicMock())
        self.sessions.authorized_read.return_value = None
        app = create_app(
            self.store,
            self.sessions,
            MagicMock(),
            ["relance.example.test"],
            protector=FieldProtector(secrets.token_bytes(32)),
        )
        self.client = TestClient(
            app, base_url="https://relance.example.test", follow_redirects=False
        )
        self.client.cookies.set(SESSION, "first")

    def upload(self, data: bytes, csrf: str = "fixture-csrf") -> tuple[int, str]:
        response = self.client.post(
            URL, data={"csrf": csrf}, files={"file": (f"{CANARY}.txt", data, "text/plain")}
        )
        return response.status_code, response.text

    def answer(self, action: str, **values: str) -> tuple[int, str]:
        response = self.client.post(action, data={"csrf": "fixture-csrf", **values})
        return response.status_code, response.text


@pytest.fixture
def page() -> Iterator[Page]:
    current = Page()
    with current.client:
        yield current


def action(source: str) -> str:
    found = re.search(rf'action="({URL}/[^"]+)"', source)
    assert found is not None
    return found[1]


def test_owner_confirms_dates_and_identity_before_anything_is_stored(
    page: Page, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    imported = MagicMock()
    monkeypatch.setattr(browser, "import_export", imported)
    status, review = page.upload(EXPORT)
    assert status == 200 and "read day first" in review and "20/12/2025" in review
    assert "&lt;b&gt;Robin" in review and "<b>Robin" not in review and CANARY not in review
    imported.assert_not_called()
    assert page.answer(action(review), order="dmy", owner="0")[0] == 303
    assert imported.call_args.args[2] == SCOPE
    # Participants are listed in name order, and the answer is a position in that list.
    assert imported.call_args.kwargs["owner"] == "<b>Robin</b>"
    # The upload is gone, so a second click cannot repeat the import.
    assert page.answer(action(review), order="dmy", owner="0")[0] == 409
    assert imported.call_count == 1

    status, question = page.upload(AMBIGUOUS)
    assert status == 200 and "02/01/2025" in question and "Which participant" not in question
    dates = action(question)
    assert dates.endswith("/dates")
    assert page.answer(dates, order="guess")[0] == 422
    status, review = page.answer(dates, order="mdy")
    assert status == 200 and "read month first" in review
    assert page.answer(action(review), order="mdy", owner="none")[0] == 303
    assert imported.call_args.args[3].date_order == "mdy"
    assert imported.call_args.kwargs["owner"] is None
    assert CANARY not in caplog.text


def test_upload_needs_a_session_a_token_and_an_enabled_whatsapp_conversation(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = MagicMock(side_effect=AssertionError("held"))
    monkeypatch.setattr(uploads.Uploads, "hold", held)
    assert page.upload(EXPORT, csrf="wrong")[0] == 403
    page.row["enabled"] = False
    assert page.upload(EXPORT)[0] == 404
    assert page.client.get(URL).status_code == 404
    page.row.update(enabled=True, channel="signal")
    assert page.upload(EXPORT)[0] == 404
    page.row["channel"] = "whatsapp"
    page.sessions.active.return_value = False
    assert page.upload(EXPORT)[0] == 401
    assert page.client.get(URL).headers["location"] == "/login"
    held.assert_not_called()


def test_consent_withdrawn_during_the_questions_refuses_the_import(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, review = page.upload(EXPORT)
    page.row["enabled"] = False
    assert page.answer(action(review), order="dmy", owner="none")[0] == 404
    page.row["enabled"] = True
    monkeypatch.setattr(browser, "import_export", MagicMock(side_effect=ImportUnavailable))
    assert page.answer(action(review), order="dmy", owner="none")[0] == 404


@pytest.mark.parametrize("route", ["/logout", f"/settings/{SCOPE}/disable"])
def test_signing_out_or_disabling_drops_the_upload(page: Page, route: str) -> None:
    _, review = page.upload(EXPORT)
    assert page.answer(route)[0] == 303
    assert page.answer(action(review), order="dmy", owner="none")[0] == 409


def test_another_session_cannot_use_the_upload(page: Page) -> None:
    _, review = page.upload(EXPORT)
    page.client.cookies.set(SESSION, "second")
    assert page.answer(action(review), order="dmy", owner="none")[0] == 409


def test_size_limit_and_malformed_uploads(
    page: Page, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    status, refusal = page.upload(f"{CANARY} is not an export".encode())
    assert status == 422 and "does not start like" in refusal and CANARY not in refusal
    assert page.answer(URL)[0] == 422
    monkeypatch.setattr(browser, "MAX_PARTICIPANTS", 1)
    assert "too many participants" in page.upload(EXPORT)[1]
    monkeypatch.setattr(browser, "MAX_BYTES", 100)
    monkeypatch.setattr(browser, "MAX_FORM", 0)
    status, refusal = page.upload(EXPORT)
    assert status == 413 and CANARY not in refusal
    assert CANARY not in caplog.text


def test_refusals_are_shown_and_drop_the_upload(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, review = page.upload(EXPORT)
    for owner in ("7", "x"):
        assert page.answer(action(review), order="dmy", owner=owner)[0] == 422
    monkeypatch.setattr(browser, "import_export", MagicMock(side_effect=ImportRefused("Example.")))
    _, review = page.upload(EXPORT)
    status, refusal = page.answer(action(review), order="dmy", owner="none")
    assert status == 422 and "Not imported. Example." in refusal
    _, question = page.upload(AMBIGUOUS)
    assert page.answer(action(question).removesuffix("/dates"), order="dmy", owner="9")[0] == 422


def test_settings_create_and_enable_whatsapp_conversations(page: Page) -> None:
    page.store.create_whatsapp.return_value = SCOPE
    values = {"title": "Example chat", "kind": "group", "knowledge": "no"}
    response = page.client.post("/settings/whatsapp", data={"csrf": "fixture-csrf", **values})
    assert response.headers["location"] == URL
    assert page.client.post("/settings/whatsapp", data={"csrf": "no", **values}).status_code == 403
    assert page.answer("/settings/whatsapp", **{**values, "knowledge": "maybe"})[0] == 422
    page.store.create_whatsapp.side_effect = ValueError
    assert page.answer("/settings/whatsapp", **values)[0] == 422
    enable = f"/settings/{SCOPE}/enable"
    assert page.answer(enable, knowledge="yes")[0] == 303
    assert page.answer(enable, knowledge="maybe")[0] == 422
    assert page.client.post(enable, data={"csrf": "no", "knowledge": "yes"}).status_code == 403
    page.store.enable_whatsapp.return_value = False
    assert page.answer(enable, knowledge="no")[0] == 404


def test_held_upload_expires_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(uploads, "HOLD_SECONDS", 0.01)
        slot = uploads.Uploads()
        first = slot.hold("s", SCOPE, b"one")
        second = slot.hold("s", SCOPE, b"two")
        assert slot.get("s", SCOPE, first.id) is None
        assert slot.get("s", SCOPE, second.id) is second
        assert slot.get("s", uuid4(), second.id) is None
        assert "two" not in repr(second)
        await asyncio.sleep(0.05)
        assert slot._held is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"--x\r\n\r\n--x--\r\n",
        b'--x\r\nContent-Disposition: form-data; name="file"\r\n\r\na',
        b'--x\r\nContent-Disposition: form-data; name="other"\r\n\r\na\r\n--x--\r\n',
        b'junk\r\n--x\r\nContent-Disposition: form-data; name="file"\r\n\r\na\r\n--x--\r\n',
    ],
)
def test_multipart_refuses_other_shapes(body: bytes) -> None:
    with pytest.raises(ValueError):
        uploads.multipart("multipart/form-data; boundary=x", body, {"file"})


def test_multipart_keeps_the_file_bytes() -> None:
    body = (
        b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n'
        b"Content-Type: text/plain\r\n\r\n\r\n--y\r\n\xff\r\n\r\n--x--\r\n"
    )
    read = uploads.multipart('multipart/form-data; boundary="x"', body, {"file"})
    assert read == {"file": b"\r\n--y\r\n\xff\r\n"}
    with pytest.raises(ValueError):
        uploads.multipart("text/plain", body, {"file"})
