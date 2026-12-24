"""Press every review button exactly as the page offers it, against the real stores."""

import re
import secrets
from collections.abc import Iterator
from html import unescape
from typing import Any
from unittest.mock import MagicMock

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from test_proposal_writes_db import Chat, answer, database_url, decision, entry, migrated

from relance.crm.corrections import CorrectionStore
from relance.crm.items import ItemStore
from relance.knowledge.candidates import CandidateStore
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.item_views import ItemViews
from relance.web.knowledge_views import KnowledgeViews

__all__ = ["database_url", "migrated"]


class Site:
    def __init__(self, url: str) -> None:
        self.chat = Chat(url)
        sessions = Sessions(url, PasswordHasher().hash(secrets.token_urlsafe(24)))
        app = create_app(
            self.chat.ingest,
            sessions,
            MagicMock(),
            ["relance.example.test"],
            item_views=ItemViews(url),
            items=ItemStore(url),
            corrections=CorrectionStore(url, self.chat.protector),
            knowledge_views=KnowledgeViews(),
            candidates=CandidateStore(url),
        )
        self.web = TestClient(app, base_url="https://relance.example.test", follow_redirects=False)
        self.web.cookies.set(SESSION, sessions.create(), domain="relance.example.test")

    def entry(self, page: str, text: str) -> str:
        """The part of a page that shows one item or candidate."""
        response = self.web.get(page)
        assert response.status_code == 200
        [found] = [part for part in response.text.split("<li>")[1:] if text in part]
        return found.split("</li>")[0]

    def press(self, page: str, text: str, label: str, **typed: str) -> None:
        """Submit the form around a button, with the fields the page put in it."""
        for form in re.findall(r"<form.*?</form>", self.entry(page, text), re.S):
            button = re.search(rf"<button([^>]*)>{label}</button>", form)
            if button is None:
                continue
            fields = dict(re.findall(r'<input[^>]* name="(\w+)"[^>]* value="([^"]*)"', form))
            fields |= dict(re.findall(r'<textarea name="(\w+)"[^>]*>(.*?)</textarea>', form, re.S))
            fields |= dict(re.findall(r'name="(\w+)" value="(\w+)"', button[1]))
            target = re.search(r'action="([^"]+)"', form)
            assert target is not None
            values = {name: unescape(value) for name, value in fields.items()} | typed
            assert self.web.post(target[1], data=values).status_code == 303
            return
        raise AssertionError(f"No button {label}")

    def sources(self, page: str, text: str) -> list[str]:
        """Follow the source links of one entry and return the pages they open."""
        links = re.findall(r'href="(/conversations/[^"]+/messages/[^"]+)"', self.entry(page, text))
        responses = [self.web.get(link) for link in links]
        assert all(response.status_code == 200 for response in responses)
        return [response.text for response in responses]


@pytest.fixture
def site(database_url: str) -> Iterator[Site]:
    current = Site(database_url)
    with current.web:
        yield current


def test_each_item_button_acts_in_one_click(site: Site) -> None:
    chat = site.chat
    chat.them("Could you send the pretend survey")
    chat.them("The one about the plastic plant")
    summaries = ("Finish it", "Delay it", "Not mine", "Misread")
    confidences = (0.91, 0.82, 0.73, 0.64)
    chat.write(
        answer(
            entry("ask", "p1", summary, "m1", "m2", confidence=confidence)
            for summary, confidence in zip(summaries, confidences, strict=True)
        )
    )
    for summary, confidence in zip(summaries, confidences, strict=True):
        assert f"{confidence:.0%} confidence" in site.entry("/items", summary)
        first, second = site.sources("/items", summary)
        assert "pretend survey" in first and "plastic plant" in second

    def item(summary: str) -> dict[str, Any]:
        [row] = [row for row in chat.items() if row["summary"] == summary]
        return row

    for summary, label in zip(
        summaries, ("Done", "Snooze 24 hours", "Not a task", "Wrong"), strict=True
    ):
        assert item(summary)["status"] == "open"
        site.press("/items", summary, label)
    assert [
        (row["status"], row["resolution"], row["dismiss_reason"]) for row in map(item, summaries)
    ] == [
        ("done", "user", None),
        ("snoozed", None, None),
        ("dismissed", None, "not_a_task"),
        ("dismissed", None, "wrong"),
    ]
    delayed = item("Delay it")
    assert (delayed["snoozed_until"] - delayed["updated_at"]).total_seconds() == pytest.approx(
        24 * 3600, abs=60
    )
    # Three of the four also teach the next extraction. A snooze says nothing about the item.
    learned = chat.rows(
        "SELECT item.summary, correction.action FROM crm.corrections correction "
        "JOIN crm.items item ON item.id = correction.item_id"
    )
    assert {(row["summary"], row["action"]) for row in learned} == {
        ("Finish it", "done"),
        ("Not mine", "not_a_task"),
        ("Misread", "wrong"),
    }


def test_each_candidate_button_acts_in_one_click(site: Site) -> None:
    chat = site.chat
    texts = ("Use the red fixture", "Use the green fixture", "Use the blue fixture")
    confidences = (0.92, 0.81, 0.73)
    for text in texts:
        chat.them(f"We decided: {text}")
    chat.write(
        answer(
            knowledge=[
                decision(text, f"m{number}", subject=f"Subject {number}", confidence=confidence)
                for number, (text, confidence) in enumerate(zip(texts, confidences, strict=True), 1)
            ]
        )
    )
    for text, confidence in zip(texts, confidences, strict=True):
        assert f"{confidence:.0%} confidence" in site.entry("/knowledge", text)
        [source] = site.sources("/knowledge", text)
        assert f"We decided: {text}" in source

    red, green, blue = texts
    site.press("/knowledge", red, "Approve")
    site.press("/knowledge", green, "Reject")
    site.press("/knowledge", blue, "Save edit", body="Use the yellow fixture")
    assert set(chat.candidates()) == {
        (red, "approved"),
        (green, "rejected"),
        ("Use the yellow fixture", "pending"),
    }
    # Only the approved one is a note. An edit keeps the sources and the confidence.
    assert [row["body"] for row in chat.rows("SELECT body FROM knowledge.notes")] == [red]
    assert "73% confidence" in site.entry("/knowledge", "yellow fixture")
    assert len(site.sources("/knowledge", "yellow fixture")) == 1
