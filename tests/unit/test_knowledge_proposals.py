import asyncio
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import psycopg
import pytest

from relance.extraction.fake import FakeLLM
from relance.extraction.output import validate_output
from relance.extraction.provider import ExtractionInput, LLMProvider
from relance.extraction.reader import ConversationPolicy, IngestReader, Message, Snapshot
from relance.extraction.window import SourceVersion, Window
from relance.knowledge import proposals
from relance.knowledge.proposals import StaleKnowledgeSources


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
    window = Window(
        scope,
        frozenset({"m1"}),
        request,
        {"m1": SourceVersion(message, None, None, None, None)},
        {},
        {},
    )
    candidates = validate_output(output, request, crm_enabled=False).knowledge
    current = fetch_one({"transaction_isolation": "read committed"})
    enabled = fetch_one({"enabled": True})
    connection.execute.side_effect = [
        current,
        enabled,
        fetch_all([source]),
        fetch_one(None),
        fetch_one({"id": candidate}),
        MagicMock(),
        MagicMock(),
    ]
    assert proposals._commit("fixture", window, candidates) == 1
    record_sources = connection.cursor.return_value.__enter__.return_value.executemany
    assert record_sources.call_args.args[1] == [(candidate, message, None, None, None)]

    connection.reset_mock()
    connection.execute.side_effect = [current, fetch_one(None)]
    with pytest.raises(StaleKnowledgeSources, match="consent changed"):
        proposals._commit("fixture", window, candidates)
    assert connection.execute.call_count == 2

    connection.reset_mock()
    connection.execute.side_effect = [current, enabled, fetch_all([])]
    with pytest.raises(StaleKnowledgeSources, match="source changed"):
        proposals._commit("fixture", window, candidates)
    assert connection.execute.call_count == 3


def test_candidate_refresh_preserves_exact_replays(monkeypatch: pytest.MonkeyPatch) -> None:
    request, output = fixture()
    connection = MagicMock()
    manager = MagicMock()
    manager.__enter__.return_value = connection
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: manager)
    scope, source, candidate = uuid4(), uuid4(), uuid4()
    window = Window(
        scope,
        frozenset({"m1"}),
        request,
        {"m1": SourceVersion(source, None, None, None, None)},
        {},
        {},
    )
    candidates = validate_output(output, request, crm_enabled=False).knowledge
    unchanged_deps = MagicMock(rowcount=0)
    row: dict[str, object] = {
        "id": source,
        "edited_at": None,
        "quote_author_key": None,
        "quote_ts_ms": None,
    }
    opening = [
        fetch_one({"transaction_isolation": "read committed"}),
        fetch_one({"enabled": True}),
        fetch_all([row]),
        fetch_one({"id": candidate, "status": "pending"}),
    ]
    connection.execute.side_effect = [
        *opening,
        fetch_all([row]),
        fetch_one({"count": 1}),
        unchanged_deps,
    ]
    assert proposals._commit("fixture", window, candidates) == 0
    connection.cursor.assert_not_called()
    connection.execute.side_effect = [
        *opening,
        fetch_all([]),
        fetch_one({"count": 1}),
        unchanged_deps,
        MagicMock(),
        MagicMock(),
        MagicMock(),
    ]
    assert proposals._commit("fixture", window, candidates) == 1
    connection.cursor.assert_called_once()


def test_proposal_submits_the_snapshot_then_commits_its_unchanged_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation, message, author = uuid4(), uuid4(), uuid4()
    source_text = "We decided to use the synthetic fixture"
    reader = MagicMock(spec=IngestReader)
    provider = MagicMock(spec=LLMProvider)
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
    )
    commit = MagicMock(return_value=1)
    monkeypatch.setattr(proposals, "_commit", commit)

    async def mutate(request: ExtractionInput) -> object:
        assert request["new"][0]["text"] == source_text
        assert request["open_items"] == [] and request["examples"] == []
        output = await FakeLLM().extract(request)
        request["new"][0]["text"] = "Synthetic provider mutation"
        return output

    provider.extract.side_effect = mutate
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
    provider.extract.assert_not_called()

    reader.snapshot.return_value = captured
    reader.policy.return_value = None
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
    provider.extract.assert_not_called()

    reader.policy.return_value = captured.policy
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
    window = commit.call_args.args[1]
    assert window.request["new"][0]["text"] == source_text
    assert window.sources["m1"].message_id == message
    assert window.conversation_id == conversation
