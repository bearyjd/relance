import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import psycopg
import pytest

from relance.db.fields import FieldProtector
from relance.db.limits import LIMITS
from relance.extraction import dispatch
from relance.extraction.dispatch import Extractor, simulated
from relance.extraction.fake import FakeLLM
from relance.extraction.leases import Early, Lease, Work
from relance.extraction.provider import ExtractionInput
from relance.extraction.reader import ConversationPolicy, IngestReadError, Message, Snapshot

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)
SCOPE, CONTACT = uuid4(), uuid4()


def lease(count: int, scope: UUID = SCOPE) -> Lease:
    return Lease(uuid4(), scope, tuple(Work(uuid4(), seq) for seq in range(1, count + 1)), NOW)


def snapshot(scope: UUID, ids: set[UUID], unreadable: set[UUID], text: str) -> Snapshot | None:
    if ids & unreadable:
        return None
    return Snapshot(
        conversation_id=scope,
        captured_at=NOW,
        knowledge_generation=1,
        quote_targets={},
        policy=ConversationPolicy(channel="signal", type="direct", knowledge_enabled=True),
        messages=[
            Message(
                id=source,
                from_me=False,
                author_key=str(CONTACT),
                sent_at=NOW - timedelta(minutes=20),
                sent_ts_ms=index,
                kind="text",
                quote_author_key=None,
                quote_ts_ms=None,
                mentions_me=False,
                expires_in_seconds=None,
                edited_at=None,
                text=text,
            )
            for index, source in enumerate(ids)
        ],
    )


class Rig:
    """The extractor with its storage replaced, so each decision is visible."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **flags: bool) -> None:
        self.leases, self.corrections, self.writer = MagicMock(), MagicMock(), MagicMock()
        self.corrections.load.return_value = []
        self.budget = MagicMock()
        self.budget.available.return_value = True
        self.unreadable: set[UUID] = set()
        self.provider = AsyncMock(wraps=FakeLLM())
        self.connection = MagicMock()
        self.connection.execute.return_value.fetchall.return_value = [
            {"ref": 7, "kind": "ask", "identity_id": CONTACT, "summary": "Synthetic item"}
        ]
        self.connect = MagicMock()
        self.connect.return_value.__enter__.return_value = self.connection
        monkeypatch.setattr(psycopg, "connect", self.connect)
        monkeypatch.setattr(dispatch, "Leases", lambda _: self.leases)
        monkeypatch.setattr(dispatch, "CallBudget", lambda *_: self.budget)
        monkeypatch.setattr(dispatch, "CorrectionStore", lambda *_: self.corrections)
        monkeypatch.setattr(dispatch, "ProposalWriter", lambda _: self.writer)
        self.leases.narrow.side_effect = lambda held, count: Lease(
            held.id, held.conversation, held.jobs[:count], held.expires_at
        )
        self.leases.early.return_value = None
        self.text = "Could you send the pretend survey"
        ingest = self.ingest = MagicMock()
        ingest.snapshot = AsyncMock(
            side_effect=lambda scope, ids: snapshot(scope, ids, self.unreadable, self.text)
        )
        self.extractor = Extractor(
            "unused",
            ingest,
            FieldProtector(secrets.token_bytes(32)),
            self.provider,
            crm=flags.get("crm", True),
            knowledge=flags.get("knowledge", True),
        )

    def run(self, *held: Lease | None) -> int:
        self.leases.ready.return_value = [row.conversation if row else uuid4() for row in held]
        self.leases.claim.side_effect = held
        return asyncio.run(self.extractor.run(NOW))


def test_a_segment_is_read_extracted_and_committed_under_its_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig, held = Rig(monkeypatch), lease(1)
    assert rig.run(None, held) == 1
    [call] = rig.writer.commit.call_args_list
    assert call.args[0] is held and len(call.args[2]["items"]) == 1
    assert call.kwargs == {"crm_enabled": True, "knowledge_enabled": True}
    assert rig.provider.extract.call_args.args[0]["open_items"][0]["summary"] == "Synthetic item"
    assert LIMITS.items() <= rig.connect.call_args.kwargs.items()
    rig.leases.defer.assert_not_called()


def test_knowledge_alone_sees_no_items_or_corrections(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(monkeypatch, crm=False)
    assert rig.run(lease(1)) == 1
    rig.corrections.load.assert_not_called()
    rig.connect.assert_not_called()
    assert rig.writer.commit.call_args.kwargs == {"crm_enabled": False, "knowledge_enabled": True}
    assert rig.leases.claim.call_args.kwargs == {"crm": False, "knowledge": True}


@pytest.mark.parametrize("where", ["provider", "writer", "corrections"])
def test_any_failure_defers_that_segment_and_the_next_one_runs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, where: str
) -> None:
    rig, first, second = Rig(monkeypatch), lease(2), lease(1, uuid4())
    private = "synthetic row content"
    target = {
        "provider": rig.provider.extract,
        "writer": rig.writer.commit,
        "corrections": rig.corrections.load,
    }[where]
    nothing: dict[str, object] = {"items": [], "knowledge": [], "resolutions": []}
    target.side_effect = [RuntimeError(private), nothing if where == "provider" else []]
    assert rig.run(first, second) == 1
    rig.leases.defer.assert_called_once_with(first)
    assert "extraction_segment_failed error=RuntimeError" in caplog.text
    assert private not in caplog.text


def test_an_unreadable_message_is_narrowed_down_and_deferred_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig, held = Rig(monkeypatch), lease(8)
    rig.unreadable = {held.jobs[5].message_id}
    assert rig.run(held) == 1
    assert rig.writer.commit.call_args.args[0].jobs == held.jobs[:4]
    rig.leases.defer.assert_not_called()

    rig.writer.commit.reset_mock()
    rig.unreadable = {held.jobs[0].message_id}
    assert rig.run(held) == 0
    [deferred] = rig.leases.defer.call_args.args
    assert deferred.jobs == held.jobs[:1]
    rig.writer.commit.assert_not_called()


@pytest.mark.parametrize(
    ("section", "count"), [("items", 10), ("knowledge", 10), ("resolutions", 20)]
)
def test_a_full_output_is_not_committed_until_one_message_is_left(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, section: str, count: int
) -> None:
    rig, held = Rig(monkeypatch), lease(5)
    sizes = []

    def full(request: ExtractionInput) -> object:
        sizes.append(len(request["new"]))
        cited = {"sources": [request["new"][0]["mid"]], "confidence": 0.9}
        rows: dict[str, dict[str, object]] = {
            "items": {
                "kind": "fyi",
                "who": "me",
                "summary": "Synthetic",
                "directed_at_me": True,
                "due_date": None,
                "due_hint": None,
                "same_as": None,
            },
            "knowledge": {"kind": "decision", "subject": "Synthetic", "text": "Synthetic"},
            "resolutions": {"ref": 1, "outcome": "done"},
        }
        nothing: dict[str, object] = {"items": [], "knowledge": [], "resolutions": []}
        return {**nothing, section: [{**rows[section], **cited}] * count}

    rig.provider.extract.side_effect = full
    assert rig.run(held) == 1
    assert sizes == [5, 2, 1]
    [call] = rig.writer.commit.call_args_list
    assert call.args[0].jobs == held.jobs[:1] and len(call.args[2][section]) == count
    # What a single message may have lost is at least reported.
    assert caplog.text.count("extraction_output_at_limit") == 1
    rig.leases.defer.assert_not_called()


def test_a_failure_to_defer_reaches_the_job_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(monkeypatch)
    rig.writer.commit.side_effect = RuntimeError()
    rig.leases.defer.side_effect = psycopg.OperationalError()
    with pytest.raises(psycopg.OperationalError):
        rig.run(lease(1))


def test_a_service_builds_only_the_in_process_model() -> None:
    protector = FieldProtector(secrets.token_bytes(32))
    built = simulated("unused", MagicMock(), protector, crm=True, knowledge=False)
    assert type(built._pipeline._provider) is FakeLLM


class Waiting(Rig):
    """One conversation whose work is past the short wait but not the normal one."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, vip: bool = False) -> None:
        super().__init__(monkeypatch)
        self.held = lease(1)
        self.leases.ready.return_value = [SCOPE]
        self.leases.claim.side_effect = lambda *_, priority=False, **__: (
            self.held if priority else None
        )
        self.leases.early.return_value = Early(
            frozenset(job.message_id for job in self.held.jobs), vip
        )

    def at(self, minutes: float) -> int:
        return asyncio.run(self.extractor.run(NOW + timedelta(minutes=minutes)))


def test_only_a_vip_or_urgent_text_ends_the_wait_early(monkeypatch: pytest.MonkeyPatch) -> None:
    ordinary = Waiting(monkeypatch)
    assert ordinary.at(0) == 0
    ordinary.leases.claim.assert_called_once_with(SCOPE, crm=True, knowledge=True)
    ordinary.text = "Could you send it by tomorrow"
    assert ordinary.at(0) == 1

    important = Waiting(monkeypatch, vip=True)
    assert important.at(0) == 1
    # The mark was enough: the text was read once, for the model.
    assert important.ingest.snapshot.await_count == 1


def test_urgent_text_outside_the_waiting_messages_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Waiting(monkeypatch)
    older = "This is urgent"

    def with_context(scope: UUID, ids: set[UUID]) -> Snapshot | None:
        waiting = snapshot(scope, ids, set(), rig.text)
        context = snapshot(scope, {uuid4()}, set(), older)
        assert waiting is not None and context is not None
        return waiting.model_copy(update={"messages": context.messages + waiting.messages})

    rig.ingest.snapshot.side_effect = with_context
    assert rig.at(0) == 0
    # The short wait was never asked for, so this is not a claim that failed later.
    rig.leases.claim.assert_called_once_with(SCOPE, crm=True, knowledge=True)
    # The same words in the waiting message do count.
    rig.text = older
    assert rig.at(0) == 1


def test_a_conversation_gets_one_short_wait_in_each_normal_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Waiting(monkeypatch, vip=True)
    assert [minute for minute in range(25) if rig.at(minute)] == [0, 10, 20]
    # A failed attempt counts too, because it may already have used the model.
    failing = Waiting(monkeypatch, vip=True)
    failing.provider.extract.side_effect = RuntimeError()
    assert [failing.at(minute) for minute in range(10)] == [0] * 10
    assert failing.provider.extract.await_count == 1


def test_waiting_text_that_cannot_be_read_keeps_the_normal_wait(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rig = Waiting(monkeypatch)
    rig.text = "This is urgent"
    rig.unreadable = {job.message_id for job in rig.held.jobs}
    assert rig.at(0) == 0 and caplog.text == ""
    rig.ingest.snapshot.side_effect = IngestReadError(rig.text)
    assert rig.at(0) == 0
    assert "extraction_urgency_unread error=IngestReadError" in caplog.text
    assert rig.text not in caplog.text
    rig.leases.defer.assert_not_called()
