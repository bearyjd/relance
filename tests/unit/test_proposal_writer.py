from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from relance.crm.items import Action, InvalidTransition, ItemState, record_transition
from relance.extraction.leases import Lease, Leases, LostLease, Work
from relance.extraction.materialize import ProposalWriter, Written
from relance.extraction.output import Knowledge
from relance.extraction.reader import ConversationPolicy, Message, Snapshot
from relance.extraction.window import OpenReference, Window, build_window
from relance.ingest.versions import SourceRevision, StaleSources
from relance.knowledge.proposals import stage_proposals

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)
SCOPE, CONTACT, ASK, REPLY, ITEM = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
SUMMARY = "Send the survey"


def message(source: UUID, sent: int, author: UUID | None) -> Message:
    return Message(
        id=source,
        from_me=author is None,
        author_key="me" if author is None else str(author),
        sent_at=NOW - timedelta(minutes=30 - sent),
        sent_ts_ms=sent,
        kind="text",
        quote_author_key=None,
        quote_ts_ms=None,
        mentions_me=False,
        expires_in_seconds=None,
        edited_at=None,
        text="Synthetic message",
    )


def window(*, prompted: bool = False, kind: Any = "direct", item_kind: Any = "ask") -> Window:
    return build_window(
        Snapshot(
            conversation_id=SCOPE,
            captured_at=NOW,
            knowledge_generation=3,
            quote_targets={},
            policy=ConversationPolicy(channel="signal", type=kind, knowledge_enabled=True),
            messages=[message(ASK, 1, CONTACT), message(REPLY, 2, None)],
        ),
        {ASK, REPLY},
        [OpenReference(SCOPE, 40, item_kind, CONTACT, SUMMARY)] if prompted else [],
        timezone="UTC",
    )


LEASE = Lease(uuid4(), SCOPE, (Work(ASK, 1), Work(REPLY, 2)), NOW)


def stored(**changes: object) -> dict[str, object]:
    return {
        "id": ITEM,
        "ref": 40,
        "kind": "ask",
        "identity_id": CONTACT,
        "summary": SUMMARY,
        "status": "open",
        "created_at": NOW,
        "snoozed_until": None,
        "resolution": None,
        "dismiss_reason": None,
        "closed_at": None,
        "maybe_done": False,
        "redacted": False,
        "sources": [ASK],
        "seen": [],
        "extracted": [],
        "edited": [],
        "origin": [ASK],
        "authors": [str(CONTACT)],
        "owned": [],
        **changes,
    }


class Database:
    """Answer the writer's reads by statement and record its writes."""

    def __init__(self, items: list[dict[str, object]], *, later: bool = True) -> None:
        self.items = items
        self.order: dict[str, object] = {
            "later": later,
            "all_later": later,
            "waiting": False,
            "quoted": [],
            "unquoted": True,
            "astray": False,
            "sent": NOW,
        }
        self.scope: dict[str, object] = {
            "channel": "signal",
            "knowledge_enabled": True,
            "knowledge_generation": 3,
        }
        self.sources: list[dict[str, object]] = [
            {"id": source, "edited_at": None, "quote_author_key": None, "quote_ts_ms": None}
            for source in (ASK, REPLY)
        ]
        self.behind: list[dict[str, object]] = []
        self.writes: list[tuple[str, Any]] = []
        self.reacted: list[Any] = []

    def execute(self, statement: str, values: Any = ()) -> MagicMock:
        text = " ".join(statement.split())
        result = MagicMock()
        if text.startswith(("INSERT", "UPDATE")):
            self.writes.append((text, values))
            result.fetchone.return_value = {"id": uuid4(), "ref": 41, "created_at": NOW}
        elif text.startswith("SELECT id, edited_at"):
            result.fetchall.return_value = self.sources
        elif text.startswith("SELECT item.id"):
            result.fetchall.return_value = self.items
        elif text.startswith("SELECT source.id"):
            result.fetchall.return_value = self.behind
        elif text.startswith("WITH evidence"):
            result.fetchone.return_value = self.order
        elif text.startswith("SELECT crm.flag_done_reactions"):
            self.reacted.append(values)
        else:
            raise AssertionError(text)
        return result

    def events(self) -> list[str]:
        return [
            next(value for value in values if isinstance(value, str))
            if "'pipeline'" in text
            else values[2]
            for text, values in self.writes
            if "crm.item_events" in text
        ]


@pytest.fixture
def settle(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(database: Database) -> ProposalWriter:
        @contextmanager
        def held(_: Leases, lease: Lease) -> Iterator[Any]:
            assert lease == LEASE
            yield database, database.scope

        monkeypatch.setattr(Leases, "settle", held)
        return ProposalWriter("unused")

    return install


def item(**changes: object) -> dict[str, object]:
    return {
        "kind": "ask",
        "who": "p1",
        "summary": SUMMARY,
        "sources": ["m1"],
        "confidence": 0.9,
        "directed_at_me": True,
        "due_date": None,
        "due_hint": None,
        "same_as": None,
        **changes,
    }


def output(*items: object, resolutions: tuple[object, ...] = ()) -> dict[str, object]:
    return {"items": list(items), "resolutions": list(resolutions), "knowledge": []}


@pytest.mark.parametrize("crm", [True, False])
def test_reactions_from_before_the_items_are_applied_for_the_crm_only(
    settle: Any, crm: bool
) -> None:
    database = Database([])
    settle(database).commit(LEASE, window(), output(), crm_enabled=crm)
    assert database.reacted == ([(SCOPE, [ASK, REPLY])] if crm else [])


def test_new_item_records_citations_dependencies_and_an_event(settle: Any) -> None:
    database = Database([])
    due = item(due_date="2026-02-04")
    assert settle(database).commit(LEASE, window(), output(due, due)) == Written(1, 0, 0)
    created, covered, cited, dependencies, classified, event, repeated = database.writes
    assert repeated == covered
    assert covered[1][1:] == ([ASK, REPLY], [None, None])
    assert created[1][5] == datetime(2026, 2, 4, tzinfo=UTC)
    assert cited[1][1] == [ASK]
    assert dependencies[1][1] == [ASK, REPLY] and classified[1][1] == [ASK, REPLY]
    assert event[1][1:] == ("extract", None, "open")


@pytest.mark.parametrize("due", ["0001-01-01", "9999-12-31"])
def test_implausible_due_dates_are_dropped(settle: Any, due: str) -> None:
    database = Database([])
    changed = window()
    changed.prompt["timezone"] = "Pacific/Kiritimati"
    assert settle(database).commit(LEASE, changed, output(item(due_date=due))).items == 1
    assert database.writes[0][1][5] is None


@pytest.mark.parametrize(
    "changes",
    [{"confidence": 0.39}, {"directed_at_me": False}, {"summary": "  "}],
)
def test_items_below_the_display_bar_are_not_stored(
    settle: Any, changes: dict[str, object]
) -> None:
    database = Database([])
    assert settle(database).commit(LEASE, window(), output(item(**changes))) == Written(0, 0, 0)
    assert database.writes == []


def test_group_items_need_more_confidence_without_a_mention(settle: Any) -> None:
    database = Database([])
    group = window(kind="group")
    unsure = output(item(confidence=0.6))
    assert settle(database).commit(LEASE, group, unsure).items == 0
    group.prompt["new"][0]["mentions_me"] = True
    assert settle(database).commit(LEASE, group, unsure).items == 1


@pytest.mark.parametrize("status", ["open", "done", "dismissed"])
def test_evidence_an_item_already_covered_is_a_replay(settle: Any, status: str) -> None:
    database = Database([stored(status=status, seen=[ASK, REPLY], extracted=[ASK, REPLY])])
    replay = output(
        item(),
        item(summary="Other words"),
        item(kind="question", sources=["m1", "m2"]),
        item(sources=["m2"]),
    )
    assert settle(database).commit(LEASE, window(), replay) == Written(0, 0, 0)
    assert database.writes == []


def test_only_messages_an_item_was_extracted_from_make_a_replay(settle: Any) -> None:
    other = output(item(summary="Book the room"))
    pending = Database([stored(seen=[ASK, REPLY], extracted=[REPLY])])
    assert settle(pending).commit(LEASE, window(), other).items == 1
    covered = {"seen": [ASK, REPLY], "extracted": [ASK, REPLY]}
    closed = stored(status="done", redacted=True, **covered)
    assert settle(Database([closed])).commit(LEASE, window(), other).items == 0
    lost = stored(id=uuid4(), ref=41, redacted=True, **covered)
    assert settle(Database([closed, lost])).commit(LEASE, window(), other).items == 1


def test_matching_text_merges_and_different_text_stays_separate(settle: Any) -> None:
    database = Database([stored()])
    assert settle(database).commit(LEASE, window(), output(item())) == Written(0, 0, 0)
    # Nothing changes except the record that this pass covered the messages.
    assert ["item_extracted_sources" in text for text, _ in database.writes] == [True]
    assert settle(database).commit(
        LEASE, window(), output(item(sources=["m1", "m2"]), item(summary="Book the room"))
    ) == Written(2, 0, 0)
    assert database.events() == ["merge_sources", "extract"]
    closed = Database([stored(status="dismissed")])
    assert settle(closed).commit(LEASE, window(), output(item())).items == 0


def test_an_edited_source_refreshes_only_the_named_item(settle: Any) -> None:
    changed = item(summary="Send the invoice", same_as=1)
    added = item(summary="Book the room", same_as=1)
    database = Database([stored(edited=[ASK])])
    result = settle(database).commit(LEASE, window(prompted=True), output(changed, added))
    assert result.items == 2
    assert database.writes[0][1] == ("Send the invoice", None, None, 0.9, ITEM)
    assert database.events() == ["refresh", "extract"]
    unnamed = Database([stored(edited=[ASK])])
    assert settle(unnamed).commit(LEASE, window(), output({**added, "same_as": None})).items == 1
    assert unnamed.events() == ["extract"]


def test_a_merge_keeps_the_revision_behind_an_edited_source(settle: Any) -> None:
    database = Database([stored(edited=[ASK])])
    late = output(item(summary="By Friday", sources=["m2"], same_as=1))
    assert settle(database).commit(LEASE, window(prompted=True), late).items == 1
    assert database.events() == ["merge_sources"]
    [classified] = [v for text, v in database.writes if "item_classification_sources" in text]
    assert classified[1] == [REPLY]


@pytest.mark.parametrize("extra", ["\0", "\ud800"])
def test_display_text_is_cleaned_for_storage(settle: Any, extra: str) -> None:
    database = Database([])
    dirty = output(item(summary=f"Send the{extra} survey", due_hint=f"soon{extra}"))
    assert settle(database).commit(LEASE, window(), dirty).items == 1
    assert database.writes[0][1][4:7] == (SUMMARY, None, "soon")


def test_changed_input_is_refused_before_any_write(settle: Any) -> None:
    good = output(item())
    for change in ("generation", "knowledge", "source", "missing", "summary", "redacted", "closed"):
        database = Database([stored()])
        if change == "generation":
            database.scope["knowledge_generation"] = 4
        elif change == "knowledge":
            database.scope["knowledge_enabled"] = False
        elif change == "source":
            database.sources[0]["edited_at"] = NOW
        elif change == "missing":
            database.items = []
        elif change == "summary":
            database.items = [stored(summary="Replaced")]
        elif change == "closed":
            database.items = [stored(status="dismissed")]
        else:
            database.items = [stored(redacted=True)]
        with pytest.raises(StaleSources):
            settle(database).commit(LEASE, window(prompted=True), good)
        assert database.writes == []
    writer = settle(Database([]))
    with pytest.raises(ValueError, match="does not cover"):
        writer.commit(replace(LEASE, jobs=LEASE.jobs[:1]), window(), good)
    with_example = window()
    with_example.prompt["examples"] = [{}]
    with pytest.raises(ValueError, match="examples"):
        writer.commit(LEASE, with_example, good)


def test_prompted_items_extend_the_privacy_dependencies(settle: Any) -> None:
    known, unknown = uuid4(), uuid4()
    database = Database([stored()])
    revision = {"edited_at": None, "quote_author_key": None, "quote_ts_ms": None}
    database.behind = [
        {"id": known, **revision, "unchanged": True},
        {"id": unknown, **revision, "unchanged": False},
    ]
    result = output(item(summary="Book the room"))
    assert settle(database).commit(LEASE, window(prompted=True), result).items == 1
    assert database.writes[3][1][1] == [ASK, REPLY, known, unknown]
    assert database.writes[4][1][1] == [ASK, REPLY, known]


def resolution(source: str = "m2", confidence: float = 0.9) -> dict[str, object]:
    return {"ref": 1, "outcome": "done", "sources": [source], "confidence": confidence}


def test_resolution_needs_the_right_author_order_and_an_unambiguous_item(settle: Any) -> None:
    prompted = window(prompted=True)

    def run(database: Database, *entries: object) -> tuple[int, list[str]]:
        written = settle(database).commit(LEASE, prompted, output(resolutions=entries))
        return written.resolutions, database.events()

    assert run(Database([stored()]), resolution("m1")) == (0, [])
    assert run(Database([stored()], later=False), resolution()) == (0, [])
    assert run(Database([stored()]), resolution(), resolution()) == (1, ["auto_done"])
    assert run(Database([stored()]), resolution(confidence=0.7)) == (1, ["maybe_done"])
    assert run(Database([stored(maybe_done=True)]), resolution(confidence=0.7)) == (0, [])
    rival = stored(id=uuid4(), ref=41, summary="Book the room")
    assert run(Database([stored(), rival]), resolution()) == (1, ["maybe_done"])
    # A rival closed after the reply was sent still counts. One closed before does not.
    for minutes, event in ((1, "maybe_done"), (-1, "auto_done")):
        closed = {**rival, "status": "done", "closed_at": NOW + timedelta(minutes=minutes)}
        assert run(Database([stored(), closed]), resolution()) == (1, [event])
    linked = Database([stored(), rival])
    linked.order.update(quoted=[ITEM], unquoted=False)
    assert run(linked, resolution()) == (1, ["auto_done"])
    # Another cited message without a quote may have meant the rival.
    mixed = Database([stored(), rival])
    mixed.order["quoted"] = [ITEM]
    assert run(mixed, resolution()) == (1, ["maybe_done"])
    astray = Database([stored()])
    astray.order["astray"] = True
    assert run(astray, resolution()) == (1, ["maybe_done"])
    # Older evidence among the cited messages, or an earlier message still to be extracted.
    for doubt in ({"all_later": False}, {"waiting": True}):
        unsure = Database([stored()])
        unsure.order.update(doubt)
        assert run(unsure, resolution()) == (1, ["maybe_done"])
    for quoted in ([rival["id"]], [ITEM, rival["id"]], [uuid4()]):
        other = Database([stored(), rival])
        other.order.update(quoted=quoted, unquoted=False)
        assert run(other, resolution()) == (1, ["maybe_done"])


def test_pipeline_transitions_outside_the_table_raise() -> None:
    connection = MagicMock()
    for status in ("done", "dismissed"):
        state = ItemState(status, "ask", NOW)
        for action in (Action.AUTO_DONE, Action.WITHDRAWN):
            with pytest.raises(InvalidTransition):
                record_transition(connection, ITEM, state, action)
    connection.execute.assert_not_called()


def test_settling_requires_the_current_lease_and_acknowledges_every_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MagicMock()
    manager.__exit__.return_value = False
    connection = manager.__enter__.return_value
    monkeypatch.setattr(Leases, "_connect", lambda _: manager)

    def script(scope: object, jobs: tuple[Work, ...], removed: int) -> None:
        connection.reset_mock()
        rows = [
            {"message_id": job.message_id, "event_seq": job.event_seq, "attempts": 0}
            for job in jobs
        ]
        answers = [MagicMock() for _ in range(5)]
        answers[0].fetchone.return_value = {"seq": 1}
        answers[1].fetchone.return_value = {"stamp": NOW}
        answers[2].fetchone.return_value = scope
        answers[3].fetchall.return_value = rows
        answers[4].rowcount = removed
        connection.execute.side_effect = answers

    entered: list[object] = []

    def run() -> None:
        with Leases("unused").settle(LEASE) as (_, scope):
            entered.append(scope)

    current = {"version": "41"}
    script(None, LEASE.jobs, 2)
    with pytest.raises(LostLease):
        run()
    script(current, LEASE.jobs[:1], 2)
    with pytest.raises(LostLease):
        run()
    assert entered == []
    script(current, LEASE.jobs, 1)
    with pytest.raises(LostLease, match="acknowledgement"):
        run()
    script(current, LEASE.jobs, 2)
    run()
    assert connection.execute.call_args.args[0].startswith("DELETE FROM core.extraction_pending")
    assert entered == [current, current]


def test_a_withdrawal_only_flags_and_only_the_requester_can_rewrite_a_group_item(
    settle: Any,
) -> None:
    stranger = str(uuid4())
    group = window(prompted=True, kind="group")
    withdrawn = {**resolution("m1"), "outcome": "withdrawn"}
    changed = item(summary="Nothing to do", same_as=1)
    cases: list[tuple[list[str | None], str]] = [
        ([str(CONTACT)], "refresh"),
        ([str(CONTACT), None], "refresh"),
        ([None], "refresh"),
        ([stranger], "extract"),
        ([str(CONTACT), stranger], "extract"),
    ]
    for authors, editing in cases:
        database = Database([stored(authors=authors)])
        settle(database).commit(LEASE, group, output(resolutions=(withdrawn,)))
        assert database.events() == ["maybe_withdrawn"]
        database = Database([stored(authors=authors, edited=[ASK])])
        settle(database).commit(LEASE, group, output(changed))
        assert database.events() == [editing]


@pytest.mark.parametrize("status", ["open", "snoozed"])
@pytest.mark.parametrize(
    ("kind", "source"), [("ask", "m1"), ("question", "m1"), ("waiting_on_them", "m2")]
)
def test_the_clearest_withdrawal_leaves_every_kind_open(
    settle: Any, kind: str, source: str, status: str
) -> None:
    prompted = window(prompted=True, item_kind=kind)
    waking = NOW + timedelta(days=1) if status == "snoozed" else None
    database = Database([stored(kind=kind, status=status, snoozed_until=waking)])
    claim = {**resolution(source, confidence=1.0), "outcome": "withdrawn"}
    written = settle(database).commit(LEASE, prompted, output(resolutions=(claim, claim)))
    assert written.resolutions == 1
    assert database.events() == ["maybe_withdrawn"]
    assert not [text for text, _ in database.writes if "SET status" in text]


def test_a_third_person_behind_a_group_item_keeps_a_done_claim_from_closing_it(
    settle: Any,
) -> None:
    group = window(prompted=True, kind="group", item_kind="waiting_on_them")
    for authors, event in (([None], "auto_done"), ([None, str(uuid4())], "maybe_done")):
        database = Database([stored(kind="waiting_on_them", authors=authors)])
        settle(database).commit(LEASE, group, output(resolutions=(resolution("m1"),)))
        assert database.events() == [event]


def test_an_edited_follow_up_does_not_replace_the_summary(settle: Any) -> None:
    follow = item(summary="Do it by Thursday", sources=["m2"], same_as=1)
    database = Database([stored(sources=[ASK, REPLY], edited=[REPLY])])
    assert settle(database).commit(LEASE, window(prompted=True), output(follow)).items == 1
    assert database.events() == ["extract"]
    assert not any(text.startswith("UPDATE") for text, _ in database.writes)


def test_a_dismissal_covers_its_messages_whatever_the_wording(settle: Any) -> None:
    dismissed = stored(status="dismissed", sources=[ASK, REPLY])
    reworded = output(item(summary="Send over the survey"))
    assert settle(Database([dismissed])).commit(LEASE, window(), reworded).items == 0
    # An open item with this text still takes the edit.
    sibling = stored(id=uuid4(), ref=41, summary="Send over the survey", edited=[ASK])
    database = Database([dismissed, sibling])
    assert settle(database).commit(LEASE, window(), reworded).items == 1
    assert database.events() == ["refresh"]
    done = Database([stored(status="done")])
    assert settle(done).commit(LEASE, window(), reworded).items == 1


@pytest.mark.parametrize(
    ("kind", "edited", "owned", "cited", "event"),
    [
        ("ask", [ASK], [REPLY], ["m1"], "extract"),
        ("ask", [ASK], [REPLY], ["m1", "m2"], "refresh"),
        ("ask", [ASK], [], ["m1"], "refresh"),
        ("commitment", [ASK], [REPLY], ["m1", "m2"], "extract"),
        ("commitment", [REPLY], [REPLY], ["m1", "m2"], "refresh"),
        ("commitment", [ASK, REPLY], [REPLY], ["m1", "m2"], "refresh"),
    ],
)
def test_an_edit_replaces_only_text_its_author_wrote(
    settle: Any, kind: str, edited: list[UUID], owned: list[UUID], cited: list[str], event: str
) -> None:
    prompted = window(prompted=True)
    prompted.prompt["open_items"][0]["kind"] = kind
    database = Database(
        [stored(kind=kind, sources=[ASK, REPLY], origin=[ASK, REPLY], edited=edited, owned=owned)]
    )
    changed = item(kind=kind, summary="Nothing to do", sources=cited, same_as=1)
    settle(database).commit(LEASE, prompted, output(changed))
    assert database.events() == [event]


def test_repeating_a_request_the_owner_closed_with_more_evidence_adds_nothing(settle: Any) -> None:
    repeated = item(sources=["m1", "m2"])
    dismissed = Database([stored(status="dismissed")])
    assert settle(dismissed).commit(LEASE, window(), output(repeated)).items == 0
    for resolution, added in (("user", 0), ("auto", 1), ("withdrawn", 1)):
        done = Database([stored(status="done", resolution=resolution)])
        assert settle(done).commit(LEASE, window(), output(repeated)).items == added
    reworded = {**repeated, "summary": "Book the room"}
    assert settle(dismissed).commit(LEASE, window(), output(reworded)).items == 1


def test_a_redacted_item_blocks_only_its_own_kind_and_person(settle: Any) -> None:
    covered = {"seen": [ASK, REPLY], "extracted": [ASK, REPLY], "redacted": True}
    closed = stored(status="dismissed", **covered)
    lost = stored(id=uuid4(), ref=41, kind="fyi", **covered)
    database = Database([closed, lost])
    result = output(item(), item(kind="fyi", summary="Event moved"))
    assert settle(database).commit(LEASE, window(), result).items == 1


class Candidates:
    """Answer the staging reads and record the writes."""

    def __init__(self, covering: list[dict[str, str | bool]], rejected: UUID | None) -> None:
        self.covering, self.rejected = covering, rejected
        self.writes: list[tuple[str, Any]] = []

    def cursor(self) -> MagicMock:
        return MagicMock()

    def execute(self, statement: str, values: Any = ()) -> MagicMock:
        text = " ".join(statement.split())
        result = MagicMock()
        result.fetchone.return_value = None
        if text.startswith("INSERT"):
            self.writes.append((text.split()[2], values))
            result.fetchone.return_value = {"id": ITEM}
        elif text.startswith("SELECT clock_timestamp"):
            result.fetchone.return_value = {"cutoff": NOW}
        elif text.startswith("SELECT prior.kind"):
            result.fetchall.return_value = self.covering
        elif text.startswith("SELECT lapsed.id") and values[3] and self.rejected:
            result.fetchone.return_value = {"id": self.rejected}
        return result


def test_only_new_evidence_becomes_a_knowledge_candidate() -> None:
    source = SourceRevision(ASK, None, None, None)
    fact = Knowledge(
        kind="decision", subject="Fixture", text="Use it", sources=["m1"], confidence=0.9
    )

    def run(*covering: tuple[str, str, bool], rejected: UUID | None = None) -> list[str]:
        rows: list[dict[str, str | bool]] = [
            {"kind": kind, "status": status, "source_redacted": redacted}
            for kind, status, redacted in covering
        ]
        database = Candidates(rows, rejected)
        stored = stage_proposals(
            database,  # type: ignore[arg-type]
            SCOPE,
            {"m1": source},
            [fact],
            [source],
            [source],
        )
        assert stored == any(table == "knowledge.candidates" for table, _ in database.writes)
        return [table for table, _ in database.writes]

    assert "knowledge.candidate_extracted_sources" in run()
    assert run(("reference", "pending", False)) == []
    assert run(("decision", "rejected", True)) == []
    assert run(("decision", "rejected", True), ("reference", "retracted", True)) == []
    assert len(run(("decision", "retracted", True), ("decision", "rejected", True))) == 4
    assert run(rejected=uuid4()) == ["knowledge.candidate_extracted_sources"]


def test_a_vanishing_confidence_becomes_zero() -> None:
    kept = {"kind": "decision", "subject": "A", "text": "B", "sources": ["m1"]}
    for given, expected in ((1e-60, 0.0), (0.0, 0.0), (0.7999, 0.7999), (1.0, 1.0)):
        assert Knowledge.model_validate({**kept, "confidence": given}).confidence == expected


def test_example_sources_become_dependencies_and_must_be_current(settle: Any) -> None:
    behind = SourceRevision(uuid4(), None, None, None)
    # An example can also come from a message that is in the window itself.
    shown = SourceRevision(ASK, None, None, None)
    base = window()
    base.prompt["examples"] = [{}]
    prompted = replace(base, example_sources=frozenset({behind, shown}))
    database = Database([])
    database.sources.append({**vars(behind)})
    checked = database.execute

    def scoped(statement: str, values: Any = ()) -> MagicMock:
        result = checked(statement, values)
        if statement.startswith("SELECT id, edited_at"):
            result.fetchall.return_value = [r for r in database.sources if r["id"] in values[1]]
        return result

    database.execute = scoped  # type: ignore[method-assign]
    assert settle(database).commit(LEASE, prompted, output(item())).items == 1
    _, _, _, dependencies, classified, _ = database.writes
    assert dependencies[1][1] == classified[1][1] == [ASK, REPLY, behind.id]
    database.sources[-1]["edited_at"] = NOW
    database.writes.clear()
    with pytest.raises(StaleSources):
        settle(database).commit(LEASE, prompted, output(item()))
    assert database.writes == []


def test_a_resolution_records_the_messages_it_took_into_account(settle: Any) -> None:
    for confidence in (0.9, 0.7):
        database = Database([stored()])
        settle(database).commit(
            LEASE, window(prompted=True), output(resolutions=(resolution(confidence=confidence),))
        )
        [covered] = [v for text, v in database.writes if "item_extracted_sources" in text]
        assert covered[:2] == (ITEM, [ASK, REPLY])
