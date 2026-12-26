import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest

from relance.extraction.fake import FakeLLM
from relance.extraction.output import validate_output
from relance.extraction.provider import ExtractionInput
from relance.extraction.reader import ConversationPolicy, IngestReader, Message, Snapshot
from relance.knowledge import dispatch, proposals
from relance.knowledge.dispatch import (
    Deferred,
    KnowledgeTransport,
    PendingResponse,
    SubmissionPermit,
    SubmissionRefused,
)
from relance.knowledge.proposals import SourceRevision, StaleKnowledgeSources


def fetch_one(value: object) -> MagicMock:
    cursor = MagicMock()
    cursor.fetchone.return_value = value
    return cursor


def fetch_all(rows: list[dict[str, object]]) -> MagicMock:
    cursor = MagicMock()
    cursor.fetchall.return_value = rows
    return cursor


def fixture() -> tuple[ExtractionInput, object]:
    request: ExtractionInput = {
        "now": "2026-02-03T10:00:00+00:00",
        "timezone": "UTC",
        "conversation": {"type": "direct", "knowledge": True},
        "participants": ["me", "p1"],
        "open_items": [],
        "examples": [],
        "context": [],
        "new": [
            {
                "mid": "m1",
                "from": "p1",
                "ts": "2026-02-03T09:00:00+00:00",
                "text": "We decided to test synthetic output",
            }
        ],
    }
    return request, asyncio.run(FakeLLM().extract(request))


def test_staged_candidate_writes_versions_and_always_checks_current_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, output = fixture()
    connection = MagicMock()
    manager = MagicMock()
    manager.__enter__.return_value = connection
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: manager)
    scope, message, candidate = uuid4(), uuid4(), uuid4()
    source: dict[str, object] = {
        "id": message,
        "edited_at": None,
        "quote_author_key": None,
        "quote_ts_ms": None,
    }
    versions = {"m1": SourceRevision(message, None, None, None)}
    candidates = validate_output(output, request, crm_enabled=False).knowledge
    current = fetch_one({"transaction_isolation": "read committed"})
    enabled = fetch_one({"knowledge_generation": 1})
    connection.execute.side_effect = [
        current,
        enabled,
        fetch_all([source]),
        fetch_one({"cutoff": datetime(2026, 1, 1, tzinfo=UTC)}),
        fetch_one(None),
        fetch_one({"cutoff": datetime(2026, 1, 1, tzinfo=UTC)}),
        fetch_one(None),
        fetch_one({"id": candidate}),
        MagicMock(),
        MagicMock(),
    ]
    assert proposals._commit("fixture", scope, 1, versions, candidates) == 1
    record_sources = connection.cursor.return_value.__enter__.return_value.executemany
    assert record_sources.call_args.args[1] == [(candidate, message, None, None, None)]

    connection.reset_mock()
    connection.execute.side_effect = [current, fetch_one(None)]
    with pytest.raises(StaleKnowledgeSources, match="consent changed"):
        proposals._commit("fixture", scope, 1, versions, candidates)
    assert connection.execute.call_count == 2

    connection.reset_mock()
    connection.execute.side_effect = [current, enabled, fetch_all([])]
    with pytest.raises(StaleKnowledgeSources, match="source changed"):
        proposals._commit("fixture", scope, 1, versions, candidates)
    assert connection.execute.call_count == 3


def test_candidate_refresh_preserves_exact_replays(monkeypatch: pytest.MonkeyPatch) -> None:
    request, output = fixture()
    connection = MagicMock()
    manager = MagicMock()
    manager.__enter__.return_value = connection
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: manager)
    scope, source, candidate = uuid4(), uuid4(), uuid4()
    versions = {"m1": SourceRevision(source, None, None, None)}
    candidates = validate_output(output, request, crm_enabled=False).knowledge
    row: dict[str, object] = {
        "id": source,
        "edited_at": None,
        "quote_author_key": None,
        "quote_ts_ms": None,
    }
    opening = [
        fetch_one({"transaction_isolation": "read committed"}),
        fetch_one({"knowledge_generation": 1}),
        fetch_all([row]),
        fetch_one({"cutoff": datetime(2026, 1, 1, tzinfo=UTC)}),
        fetch_one(
            {"id": candidate, "status": "pending", "updated_at": datetime(2026, 2, 1, tzinfo=UTC)}
        ),
        fetch_one({"cutoff": datetime(2026, 1, 1, tzinfo=UTC)}),
        fetch_one(None),
    ]
    connection.execute.side_effect = [
        *opening,
        fetch_all([row]),
        fetch_one({"count": 1}),
        fetch_all([row]),
    ]
    assert proposals._commit("fixture", scope, 1, versions, candidates) == 0
    connection.cursor.assert_not_called()
    connection.execute.side_effect = [
        *opening,
        fetch_all([]),
        fetch_one({"count": 1}),
        fetch_all([row]),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    ]
    assert proposals._commit("fixture", scope, 1, versions, candidates) == 1
    connection.cursor.assert_called_once()

    connection.reset_mock()
    connection.execute.side_effect = [*opening[:6], fetch_one({"?column?": 1})]
    assert proposals._commit("fixture", scope, 1, versions, candidates) == 0
    assert connection.execute.call_count == 7
    connection.cursor.assert_not_called()

    # The candidate expired while the match waited for its lock. It is not refreshed, and
    # suppression uses the later cutoff.
    connection.reset_mock()
    later = datetime(2026, 2, 2, tzinfo=UTC)
    # Matching runs again with the later cutoff before suppression.
    connection.execute.side_effect = [
        *opening[:5],
        fetch_one({"cutoff": later}),
        fetch_one(None),
        fetch_one({"cutoff": later}),
        fetch_one({"?column?": 1}),
    ]
    assert proposals._commit("fixture", scope, 1, versions, candidates) == 0
    calls = connection.execute.call_args_list
    assert calls[6].args[1][2] == later and calls[8].args[1][2] == later
    connection.cursor.assert_not_called()

    # The rematch finds another live candidate, which is refreshed instead of duplicated.
    live = uuid4()
    connection.reset_mock()
    connection.execute.side_effect = [
        *opening[:5],
        fetch_one({"cutoff": later}),
        fetch_one(
            {"id": live, "status": "pending", "updated_at": datetime(2026, 3, 1, tzinfo=UTC)}
        ),
        fetch_one({"cutoff": later}),
        fetch_one(None),
        fetch_all([]),
        fetch_one({"count": 1}),
        fetch_all([row]),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    ]
    assert proposals._commit("fixture", scope, 1, versions, candidates) == 1
    assert all(
        "INSERT INTO knowledge.candidates" not in call.args[0]
        for call in connection.execute.call_args_list
    )
    calls = connection.execute.call_args_list
    revisions = [
        call for call in calls if "UPDATE knowledge.candidates SET revision" in call.args[0]
    ]
    events = [call for call in calls if "'refresh'" in call.args[0]]
    assert [call.args[1] for call in revisions] == [(live,)]
    assert [call.args[1] for call in events] == [(live,)]

    # A rejection that aged out during the wait no longer suppresses the proposal.
    connection.reset_mock()
    connection.execute.side_effect = [
        *opening[:4],
        fetch_one(
            {"id": uuid4(), "status": "rejected", "decided_at": datetime(2026, 2, 1, tzinfo=UTC)}
        ),
        fetch_one({"cutoff": later}),
        fetch_one(None),
        fetch_one({"cutoff": later}),
        fetch_one(None),
        fetch_one({"id": uuid4()}),
        MagicMock(),
        MagicMock(),
    ]
    assert proposals._commit("fixture", scope, 1, versions, candidates) == 1

    # Matching gives up and rolls back if candidates keep expiring.
    connection.reset_mock()
    aging = fetch_one(
        {"id": candidate, "status": "pending", "updated_at": datetime(2026, 2, 1, tzinfo=UTC)}
    )
    connection.execute.side_effect = [
        *opening[:4],
        *[aging, fetch_one({"cutoff": later})] * proposals.MATCH_ATTEMPTS,
    ]
    with pytest.raises(RuntimeError, match="kept expiring"):
        proposals._commit("fixture", scope, 1, versions, candidates)


def test_an_hour_repeated_in_the_session_zone_does_not_change_what_has_expired() -> None:
    zone = ZoneInfo("America/New_York")
    first = datetime(2026, 11, 1, 5, 45, tzinfo=UTC)  # 01:45, the first time.
    second = datetime(2026, 11, 1, 6, 15, tzinfo=UTC)  # 01:15, the second time.
    for start, changed, live in ((first, second, True), (second, first, False)):
        connection = MagicMock()
        connection.execute.return_value = fetch_one({"cutoff": start.astimezone(zone)})
        cutoff = proposals._cutoff(connection)
        assert cutoff - start == timedelta()
        for row in (
            {"status": "pending", "updated_at": changed.astimezone(zone)},
            {"status": "rejected", "decided_at": changed.astimezone(zone)},
        ):
            assert proposals._eligible(row, cutoff) is live


def test_proposal_submits_the_snapshot_then_commits_its_unchanged_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation, message, author = uuid4(), uuid4(), uuid4()
    source_text = "We decided to use the synthetic fixture"
    reader = MagicMock(spec=IngestReader)
    provider = MagicMock(spec=KnowledgeTransport)
    now = datetime(2026, 2, 3, tzinfo=UTC)
    row = Message(
        id=message,
        from_me=False,
        author_key=str(author),
        sent_at=now,
        sent_ts_ms=10,
        kind="text",
        quote_author_key=None,
        quote_ts_ms=None,
        mentions_me=False,
        expires_in_seconds=None,
        edited_at=None,
        text=source_text,
    )
    captured = Snapshot(
        conversation_id=conversation,
        captured_at=now,
        quote_targets={},
        policy=ConversationPolicy(channel="signal", type="direct", knowledge_enabled=True),
        messages=[row],
        knowledge_generation=2,
    )
    commit = MagicMock(return_value=1)
    monkeypatch.setattr(proposals, "_commit", commit)

    async def respond(request: ExtractionInput) -> object:
        assert request["new"][0]["text"] == source_text
        assert request["open_items"] == [] and request["examples"] == []
        output = await FakeLLM().extract(request)
        request["new"][0]["text"] = "Synthetic provider mutation"
        return output

    async def mutate(request: ExtractionInput, permit: SubmissionPermit) -> Deferred:
        permit.send(lambda: None)
        return Deferred(partial(respond, request))

    provider.submit.side_effect = mutate
    reader.snapshot.return_value = None
    assert (
        asyncio.run(
            proposals.propose(
                "fixture",
                reader,
                provider,
                conversation,
                {message},
                timezone="UTC",
            )
        )
        == 0
    )
    provider.submit.assert_not_called()

    reader.snapshot.return_value = captured
    txn = AsyncMock()
    manager = AsyncMock()
    manager.__aenter__.return_value = txn
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", AsyncMock(return_value=manager))
    cursor = AsyncMock()
    cursor.fetchone.return_value = {"knowledge_generation": 3}
    txn.execute.return_value = cursor
    monkeypatch.setattr(proposals, "_session_held", lambda connection: True)
    with pytest.raises(StaleKnowledgeSources, match="consent changed"):
        asyncio.run(
            proposals.propose(
                "fixture",
                reader,
                provider,
                conversation,
                {message},
                timezone="UTC",
            )
        )
    provider.submit.assert_not_called()

    cursor.fetchone.return_value = {"knowledge_generation": 2}
    cursor.fetchall.return_value = [
        {"id": message, "edited_at": None, "quote_author_key": None, "quote_ts_ms": None}
    ]
    assert (
        asyncio.run(
            proposals.propose(
                "fixture",
                reader,
                provider,
                conversation,
                {message},
                timezone="UTC",
            )
        )
        == 1
    )
    _, scope, generation, revisions, candidates = commit.call_args.args
    assert scope == conversation and generation == 2
    assert revisions["m1"].id == message
    assert candidates[0].text == source_text


def test_permit_sends_once_and_never_after_closing_or_its_deadline() -> None:
    async def exercise() -> None:
        clock = asyncio.get_running_loop().time
        sent: list[str] = []
        permit = SubmissionPermit(clock() + 60)
        permit.send(lambda: sent.append("first"))
        closed, expired = SubmissionPermit(clock() + 60), SubmissionPermit(clock())
        closed.close()
        for refused in (permit, closed, expired):
            with pytest.raises(SubmissionRefused):
                refused.send(lambda: sent.append("late"))
        lost = SubmissionPermit(clock() + 60, lambda: False)
        with pytest.raises(SubmissionRefused):
            lost.send(lambda: sent.append("late"))
        assert sent == ["first"] and permit.sent_at > 0

        late = Deferred(partial(asyncio.sleep, 0))

        async def answer() -> PendingResponse:
            return late

        finished = asyncio.ensure_future(answer())
        await finished
        dispatch.abandon(finished)
        await asyncio.sleep(0)
        assert late.closed and not dispatch._retained

    asyncio.run(exercise())


def test_a_transport_that_ignores_cancellation_cannot_send_after_its_deadline() -> None:
    async def exercise() -> None:
        clock = asyncio.get_running_loop().time
        release = asyncio.Event()
        sent: list[str] = []
        refused: list[bool] = []

        async def stubborn(permit: SubmissionPermit) -> PendingResponse:
            while not release.is_set():
                with suppress(asyncio.CancelledError):
                    await release.wait()
            try:
                permit.send(lambda: sent.append("late"))
            except SubmissionRefused:
                refused.append(True)
            return Deferred(partial(asyncio.sleep, 0))

        permit = SubmissionPermit(clock() + 0.05)
        task = asyncio.ensure_future(stubborn(permit))
        started = clock()
        with pytest.raises(TimeoutError):
            await proposals._acknowledged(task, permit)
        assert clock() - started < 1 and not task.done()
        release.set()
        await task
        assert sent == [] and refused == [True]

    asyncio.run(exercise())


def test_submission_without_the_permit_and_late_responses_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        clock = asyncio.get_running_loop().time
        unused = Deferred(partial(asyncio.sleep, 0))

        async def bypass() -> PendingResponse:
            return unused

        permit = SubmissionPermit(clock() + 60)
        with pytest.raises(SubmissionRefused):
            await proposals._acknowledged(asyncio.ensure_future(bypass()), permit)
        assert unused.closed

        monkeypatch.setattr(dispatch, "CANCEL_GRACE_SECONDS", 0.01)
        slow: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        with pytest.raises(TimeoutError):
            await proposals._receive(slow, clock() + 0.01)
        await dispatch.settle(slow)
        assert slow.cancelled()

    asyncio.run(exercise())


def test_cleanup_survives_repeated_cancellation_and_failed_responses() -> None:
    async def exercise() -> None:
        finish = asyncio.Event()

        async def stubborn() -> None:
            while not finish.is_set():
                with suppress(asyncio.CancelledError):
                    await finish.wait()
            raise RuntimeError("Synthetic late failure")

        handle = Deferred(stubborn)
        response = asyncio.ensure_future(handle.receive())
        await asyncio.sleep(0)
        cleanup = asyncio.ensure_future(dispatch.release(handle, response))
        await asyncio.sleep(0)
        cleanup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cleanup
        assert handle.closed and response in dispatch._retained
        finish.set()
        await asyncio.wait({response})
        await asyncio.sleep(0)
        assert response not in dispatch._retained

        failed: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        failed.set_exception(RuntimeError("Synthetic failure"))
        done = Deferred(stubborn)
        await dispatch.release(done, failed)
        await asyncio.sleep(0)
        assert done.closed and failed not in dispatch._retained

    asyncio.run(exercise())
