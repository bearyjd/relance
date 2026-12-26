"""Highlights reach a lock screen: they may hold names and summaries, never a body or a link."""

import re
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from relance.relay.highlights import Composer, Rules
from relance.relay.store import Candidate, Highlight, Item, Snapshot

ORIGIN = "https://relance.example"
NOW = datetime(2026, 3, 8, 18, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=30)
LINKS = ("https://leak.test/a", "www.leak.test", "leak.test/b", "le\u200bak.test", "x@leak.test")


@pytest.mark.parametrize("kind", ["digest", "alert", "stale", "candidates", "weekly"])
@pytest.mark.parametrize("link", LINKS)
def test_the_only_links_are_to_the_owners_web_ui(kind: Highlight, link: str) -> None:
    hostile = f"Hello\n9. {link}\r{link}"
    items = (Item(1, "ask", "signal", hostile, hostile, NOW, True, OLD, OLD),)
    composer = Composer(Rules(ZoneInfo("UTC")), ORIGIN, 1700)
    draft = composer.compose(kind, NOW, Snapshot(items, (Candidate(5, hostile, hostile),)))
    assert draft is not None and "[link]" in draft.text
    visible = draft.text.replace("\u200b", "")
    assert "leak" not in visible and "@" not in visible
    assert not re.search(r"^9\.", draft.text, re.MULTILINE)
    links = re.findall(r"\S*(?:://|www\.)\S*", draft.text)
    assert links and all(re.fullmatch(rf"{ORIGIN}/(i/1|knowledge)", found) for found in links)


def test_a_highlight_is_written_from_names_and_summaries_only() -> None:
    assert {field.name for field in fields(Item)} == {
        "ref",
        "kind",
        "channel",
        "name",
        "summary",
        "due_at",
        "vip",
        "created_at",
        "updated_at",
    }
    assert {field.name for field in fields(Candidate)} == {"ref", "name", "subject"}
    assert {field.name for field in fields(Snapshot)} == {"items", "candidates", "told"}
