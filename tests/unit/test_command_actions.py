import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import pytest

from relance.relay.actions import CommandRunner, Refused, clean, resolve, seen, web_origin
from relance.relay.commands import Command, Quoted, Verb
from relance.relay.service import MAX_MESSAGE, TAG
from relance.relay.store import Ref

NOW = datetime(2027, 2, 3, 10, tzinfo=UTC)
SHOWN = "example-version"
SCOPE = UUID("00000000-0000-4000-8000-000000000003")
ORIGIN = "https://relance.example"


def item(ref: int, **changes: object) -> dict[str, Any]:
    return {
        "ref": ref,
        "kind": "waiting_on_them",
        "channel": "signal",
        "status": "open",
        "confidence": 0.9,
        "summary": "Send the example draft",
        "who": "Dana Fictive",
        "contact_id": SCOPE,
        "conversation_id": SCOPE,
        "source_id": SCOPE,
        "said_at": NOW,
        "due_at": None,
        "created_at": NOW,
        "ignored": False,
        "hidden": False,
        "version": SHOWN,
        **changes,
    }


def person(name: str, *, exact: bool = True, ignored: bool = False) -> dict[str, Any]:
    return {"id": SCOPE, "display_name": name, "exact": exact, "ignored": ignored}


LOCKED = {
    "status": "open",
    "kind": "ask",
    "created_at": NOW,
    "snoozed_until": None,
    "resolution": None,
    "dismiss_reason": None,
    "closed_at": None,
    "changed": False,
}
Answers = dict[str, list[dict[str, Any]]]
Run = Callable[..., tuple[str, tuple[Ref, ...], list[tuple[str, tuple[Any, ...]]]]]


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Run:
    """Run one command against canned function results, and return its reply and calls."""

    def work(command: Command, answers: Answers, *refs: Ref) -> Any:
        calls: list[tuple[str, tuple[Any, ...]]] = []
        audited: list[tuple[int, tuple[Any, ...]]] = []

        def execute(query: str, params: tuple[Any, ...] = ()) -> MagicMock:
            if "core.relay_audit_command" in query:
                audited.append((len(calls), params))
                return MagicMock()
            found = re.search(r"(?:crm|ingest|knowledge)\.(\w+)", query)
            assert found is not None
            calls.append((found[1], params))
            rows = [dict(row) for row in answers.get(found[1], [])]
            return MagicMock(fetchall=lambda: rows, fetchone=lambda: rows[0] if rows else None)

        connect = MagicMock()
        connect.return_value.__enter__.return_value.execute = execute
        connect.return_value.__exit__.return_value = False
        monkeypatch.setattr("relance.relay.actions.connect", connect)
        if refs:
            command = replace(command, quoted=Quoted.RELAY)
        reply = CommandRunner("unused", ORIGIN, clock=lambda: NOW).run(command, refs)
        assert reply.type == "ack" and "\n" not in reply.text
        assert len(TAG + reply.text) <= MAX_MESSAGE
        # A command that ran is audited by verb alone, once, after everything it did.
        rolled_back = connect.return_value.__exit__.call_args
        ran = rolled_back is not None and rolled_back.args[0] is None
        assert audited == ([(len(calls), (command.verb.value,))] if ran else [])
        return reply.text, reply.refs, calls

    return work


def test_done_and_snooze_save_what_the_state_machine_planned(run: Run) -> None:
    answers = {"relay_lock_item": [LOCKED], "relay_items": [item(12)]}
    text, refs, calls = run(Command(Verb.DONE, ref=12, written=NOW), answers)
    assert text == "Done: 12 Dana Fictive: Send the example draft"
    assert refs == (Ref("item", 12),) and refs[0].version == SHOWN
    assert calls[:2] == [("relay_lock_item", (12, NOW, None)), ("relay_save_item", (12, None))]
    until = NOW + timedelta(days=1)
    snooze = Command(Verb.SNOOZE, until=until, written=NOW)
    text, _, calls = run(snooze, answers, Ref("item", 12, SHOWN))
    assert text.startswith("Snoozed until 4 Feb 2027, 10:00 UTC: 12")
    assert calls[:2] == [("relay_lock_item", (12, None, SHOWN)), ("relay_save_item", (12, until))]


@pytest.mark.parametrize(
    "command,locked,answer",
    [
        (Command(Verb.DONE, ref=12, written=NOW), [], "There is no item 12."),
        (
            Command(Verb.DONE, ref=12, written=NOW),
            [{**LOCKED, "changed": True}],
            "Item 12 changed after you wrote that.",
        ),
        (
            Command(Verb.DONE, ref=12, written=NOW),
            [{**LOCKED, "status": "done"}],
            "Item 12 is already done.",
        ),
        (
            Command(Verb.SNOOZE, ref=12, until=NOW, written=NOW),
            [LOCKED],
            "That time has already passed.",
        ),
    ],
)
def test_a_refused_item_command_saves_nothing(
    run: Run, command: Command, locked: list[dict[str, Any]], answer: str
) -> None:
    text, refs, calls = run(command, {"relay_lock_item": locked})
    assert text.startswith(answer) and refs == ()
    # A refusal about a changed or closed item looks up its channel for the mark. None writes.
    looked_up = ["relay_items"] if "changed" in answer or "already done" in answer else []
    assert [name for name, _ in calls] == ["relay_lock_item", *looked_up]


@pytest.mark.parametrize(
    "code,answer",
    [
        (None, "Approved candidate 5."),
        ("changed", "Candidate 5 changed after that message."),
        ("not_found", "There is no candidate 5"),
        ("deleted", "A source of candidate 5 was deleted"),
        ("expired", "Candidate 5 is past"),
        ("sources", "The sources of candidate 5 changed"),
        ("rejected_match", "Text matching candidate 5 was rejected"),
        ("state", "Candidate 5 was already decided."),
    ],
)
def test_candidate_answers(run: Run, code: str | None, answer: str) -> None:
    text, refs, calls = run(
        Command(Verb.APPROVE, written=NOW),
        {"relay_decide_candidate": [{"code": code, "version": "8"}]},
        Ref("candidate", 5, SHOWN),
    )
    assert text.startswith(answer)
    assert calls == [
        ("relay_decide_candidate", (5, "approve", None, SHOWN)),
        ("relay_candidate_channel", (5,)),
    ]
    assert [(ref, ref.version) for ref in refs] == (
        [(Ref("candidate", 5), "8")] if code is None else []
    )


def test_why_says_who_when_and_how_sure_with_a_link(run: Run) -> None:
    why = Command(Verb.WHY, ref=12, written=NOW)
    text, _, _ = run(why, {"relay_items": [item(12, channel="whatsapp")]})
    assert text == (
        "Item 12: waiting on them, [WA] Dana Fictive, 3 Feb 2027, 90% confident, "
        f"{ORIGIN}/conversations/{SCOPE}/messages/{SCOPE}"
    )
    text, _, _ = run(why, {"relay_items": [item(12, source_id=None)]})
    assert text.endswith(f"noted 3 Feb 2027, 90% confident, {ORIGIN}/items")
    text, _, _ = run(why, {"relay_items": [item(12, hidden=True, summary=None)]})
    assert text.endswith("its source was deleted")
    assert run(why, {})[0] == "There is no item 12."


def test_lists_stop_at_the_message_limit_and_only_refer_to_what_they_show(run: Run) -> None:
    rows = [item(n, summary="word " * 40, due_at=NOW) for n in range(1, 60)]
    text, refs, _ = run(Command(Verb.DIGEST), {"relay_items": rows})
    assert 5 < len(refs) < 59 and text.endswith(f"; and {59 - len(refs)} more")
    assert "(due 3 Feb 2027)" in text
    quiet = [item(1, ignored=True), item(2, status="snoozed")]
    assert run(Command(Verb.DIGEST), {"relay_items": quiet})[0] == "Nothing is open."
    text, refs, _ = run(Command(Verb.OPEN), {"relay_items": quiet})
    assert text == "1 open, 1 snoozed: 1 Dana Fictive" and refs == (Ref("item", 1),)


def test_find_note_and_draft(run: Run) -> None:
    answers = {"relay_items": [item(12)], "relay_count_notes": [{"notes": 2}]}
    text, _, calls = run(Command(Verb.FIND, text=" example  draft "), answers)
    assert text.startswith(f"Found 1 item and 2 notes, see {ORIGIN}/search: 12 Dana")
    assert calls[1] == ("relay_count_notes", ("example draft",))
    assert run(Command(Verb.FIND, text="x"), {})[2] == []
    text, _, calls = run(Command(Verb.NOTE, text="long " * 40), {})
    assert text == "Noted."
    [(name, (title, memo))] = calls
    assert name == "relay_add_note" and len(title) <= 80 and memo == ("long " * 40).strip()
    assert run(Command(Verb.DRAFT, ref=12), {}) == ("Drafts are unavailable.", (), [])


def test_contacts_by_name(run: Run) -> None:
    dana, other = person("Dana Fictive", ignored=True), person("Dana Example", exact=False)
    who, ignore = Command(Verb.WHO, text="Dana Fictive"), Command(Verb.IGNORE, text="Dana Fictive")
    found = {"relay_contacts": [dana, other], "relay_items": [item(12), item(13, contact_id=None)]}
    text, refs, _ = run(who, found)
    link = f"{ORIGIN}/contacts/{SCOPE}"
    assert text == f"Dana Fictive, ignored, {link} 1 active item: 12"
    assert refs == (Ref("item", 12),)
    assert run(who, {})[0] == "No contact matches that name."
    for contacts in ([dana, dana], [other]):
        text, _, calls = run(ignore, {"relay_contacts": contacts})
        assert text.startswith("Use one contact's full name.") and len(calls) == 1
    assert run(who, {"relay_contacts": [dana, dana]})[0].startswith("Use one contact's full name.")
    assert run(ignore, {})[0] == "No contact has that name."
    for ignored, answer in [
        (True, "Ignoring Dana Fictive in digests. Send it again to undo."),
        (False, "No longer ignoring Dana Fictive."),
        (None, "No contact has that name."),
    ]:
        rows = {"relay_contacts": [dana], "relay_toggle_ignored": [{"ignored": ignored}]}
        assert run(ignore, rows)[0] == answer


def test_a_reference_needs_one_match_and_one_way_to_tell_if_it_is_stale() -> None:
    typed = Command(Verb.DONE, ref=12, written=NOW)
    numbered = replace(typed, quoted=Quoted.RELAY)
    bare = Command(Verb.DONE, written=NOW, quoted=Quoted.RELAY)
    lost = Quoted.UNKNOWN
    one, two = Ref("item", 12, SHOWN), Ref("item", 13, SHOWN)
    assert seen(typed, "item", ()) == (12, NOW, None)
    assert seen(numbered, "item", (one, two)) == (12, None, SHOWN)
    assert seen(bare, "item", (one,)) == (12, None, SHOWN)
    refused: list[tuple[Command, tuple[Ref, ...]]] = [
        (Command(Verb.DONE, written=NOW), ()),
        (bare, ()),
        (bare, (one, two)),
        (bare, (Ref("candidate", 12, SHOWN),)),
        (replace(bare, quoted=lost), ()),
        # A number does not turn a quote-reply into a typed command.
        (numbered, ()),
        (numbered, (two,)),
        (replace(typed, quoted=lost), ()),
    ]
    for command, refs in refused:
        with pytest.raises(Refused):
            resolve(command, "item", refs)
    unversioned = (Ref("item", 12),)
    assert resolve(numbered, "item", unversioned) == Ref("item", 12)
    with pytest.raises(Refused, match="which version"):
        seen(numbered, "item", unversioned)
    with pytest.raises(ValueError):
        seen(Command(Verb.DONE, ref=12), "item", ())


@pytest.mark.parametrize(
    "text,shown",
    [
        ("Two\nlines\u2028here", "Two lines here"),
        ("See https://example.com/a?b=c now", "See [link] now"),
        ("See WWW.example.com/x", "See [link]"),
        ("See example.com, or sub.example.co.uk/x#y", "See [link] or [link]"),
        ("htt\u200bps://example.com", "[link]"),
        ("\u202ereversed", "reversed"),
        ("Pay 3.50 by 10.30", "Pay 3.50 by 10.30"),
        ("look...evil.com/x", "[link]"),
        (".evil.com", "[link]"),
        ("-evil.com", "[link]"),
        ("(evil.com:80/x", "[link]"),
        ("@.evil.com/x", "[link]"),
        ("Write to dana@example.com today", "Write to [link] today"),
        ("x" * 70 + ".evil.com", "[link]"),
        ("a." * 12 + "evil.com/x", "[link]"),
        ("Well...and so on... e.g. this", "Well...and so on... e.g. this"),
        ("Read report.pdf \ud800by 5", "Read report.pdf by 5"),
        # A top-level domain written with combining marks, then domains split by characters
        # that are drawn as nothing but are not format characters.
        ("See evil.\u092d\u093e\u0930\u0924 now", "See [link] now"),
        ("See evil.c\ufe0fom now", "See [link] now"),
        ("See evil.c\u034fom now", "See [link] now"),
        ("See evil.\U000e0100com now", "See [link] now"),
        # Two sentences with no space between them are kept, not taken for a domain.
        ("了解しました。明日送ります。", "了解しました。 明日送ります。"),
    ],
)
def test_other_peoples_text_becomes_one_line_without_links(text: str, shown: str) -> None:
    assert clean(text, 80) == shown


def test_cleaning_is_bounded() -> None:
    assert clean("a" * 100, 10) == "a" * 9 + "…"
    start = time.monotonic()
    for text in (
        "a." * 5000,
        "-a" * 5000,
        "a-" * 5000 + ".",
        "a.b-" * 3000,
        "." * 9999,
        "a.bc" * 3000,
    ):
        clean(text, 80)
    assert time.monotonic() - start < 2


@pytest.mark.parametrize("good", ["http://localhost:8000", ORIGIN])
def test_an_origin_is_accepted(good: str) -> None:
    assert web_origin(good) == good


@pytest.mark.parametrize(
    "bad",
    ["", "relance.example", "ftp://a.example", f"{ORIGIN}/", f"{ORIGIN}/x", "http://a@b.example"],
)
def test_anything_else_is_not_an_origin(bad: str) -> None:
    with pytest.raises(ValueError):
        web_origin(bad)
