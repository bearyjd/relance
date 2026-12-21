import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from relance.extraction.fake import FakeLLM
from relance.extraction.output import InvalidProviderOutput, InvalidProviderProtocol
from relance.extraction.pipeline import ExtractionPipeline
from relance.extraction.provider import ExtractionInput
from relance.extraction.subscription import (
    CLIRequest,
    CLIResponse,
    ProviderUnavailable,
    SubscriptionProvider,
)


def window() -> ExtractionInput:
    return {
        "now": "2026-02-03T09:00:00+00:00",
        "timezone": "UTC",
        "conversation": {"type": "direct", "knowledge": True},
        "participants": ["me", "p1"],
        "open_items": [{"ref": 1, "kind": "waiting_on_them", "who": "p1", "summary": "Review"}],
        "examples": [],
        "context": [
            {"mid": "m1", "from": "me", "ts": "2026-02-03T08:01:00Z", "text": "Previous context"}
        ],
        "new": [
            {
                "mid": "m2",
                "from": "p1",
                "ts": "2026-02-03T08:03:00Z",
                "text": "Could you check the draft?",
            },
            {
                "mid": "m3",
                "from": "p1",
                "ts": "2026-02-03T08:04:00Z",
                "text": "We decided to keep the first draft.",
            },
        ],
    }


def test_fake_provider_result_passes_the_pipeline() -> None:
    result = asyncio.run(ExtractionPipeline(FakeLLM()).extract(window()))
    assert [row.sources for row in result.items] == [["m2"]]
    assert [row.sources for row in result.knowledge] == [["m3"]]


@pytest.mark.parametrize("crm,knowledge", [(False, True), (True, False)])
def test_each_consumer_can_be_disabled_independently(crm: bool, knowledge: bool) -> None:
    request = window()
    response = asyncio.run(FakeLLM().extract(request))
    provider = AsyncMock()
    provider.extract.return_value = response
    result = asyncio.run(
        ExtractionPipeline(provider).extract(request, crm_enabled=crm, knowledge_enabled=knowledge)
    )
    supplied = provider.extract.await_args.args[0]
    assert bool(result.items) == crm
    assert bool(supplied["open_items"]) == crm
    assert bool(result.knowledge) == knowledge
    assert supplied["conversation"]["knowledge"] == knowledge
    assert request["conversation"]["knowledge"] and request["open_items"]


def test_provider_is_skipped_for_empty_work() -> None:
    provider = AsyncMock()
    pipeline = ExtractionPipeline(provider)
    outcome = asyncio.run(pipeline.extract(window(), crm_enabled=False, knowledge_enabled=False))
    assert not outcome.items and not outcome.knowledge and not outcome.resolutions
    request = window()
    request["new"] = []
    asyncio.run(pipeline.extract(request))
    provider.extract.assert_not_awaited()


@pytest.mark.parametrize("source", ["m1", "other-conversation"])
def test_old_only_and_foreign_citations_are_rejected_without_mutations(source: str) -> None:
    request = window()

    async def extract(input_: ExtractionInput) -> object:
        # The provider may mutate its copy. It cannot enlarge the authoritative window.
        input_["new"][0]["mid"] = source
        return {
            "items": [],
            "knowledge": [],
            "resolutions": [{"ref": 1, "outcome": "done", "sources": [source], "confidence": 1.0}],
        }

    provider = AsyncMock()
    provider.extract.side_effect = extract
    with pytest.raises(InvalidProviderOutput, match="new and in-window sources"):
        asyncio.run(ExtractionPipeline(provider).extract(request))
    assert provider.extract.await_count == 2
    assert request["new"][0]["mid"] == "m2"


def test_bad_shape_is_retried_once_but_operational_failure_is_not() -> None:
    original = asyncio.run(FakeLLM().extract(window()))
    provider = AsyncMock()
    provider.extract.side_effect = [{"unexpected": True}, original]
    result = asyncio.run(ExtractionPipeline(provider).extract(window()))
    assert result.items and provider.extract.await_count == 2
    provider.extract.reset_mock(side_effect=True)
    provider.extract.side_effect = ProviderUnavailable("fixture failure")
    with pytest.raises(ProviderUnavailable):
        asyncio.run(ExtractionPipeline(provider).extract(window()))
    provider.extract.assert_awaited_once()


def test_bad_window_does_not_call_provider() -> None:
    provider = AsyncMock()
    request = window()
    request["new"][0]["mid"] = "m1"
    with pytest.raises(ValueError, match="identifiers must be unique"):
        asyncio.run(ExtractionPipeline(provider).extract(request))
    request = window()
    request["new"][0]["from"] = "p999"
    with pytest.raises(ValueError, match="participant was not supplied"):
        asyncio.run(ExtractionPipeline(provider).extract(request))
    provider.extract.assert_not_called()


def test_tool_activity_is_not_retried() -> None:
    provider = AsyncMock()
    provider.extract.side_effect = InvalidProviderProtocol("Unexpected provider activity")
    with pytest.raises(InvalidProviderProtocol):
        asyncio.run(ExtractionPipeline(provider).extract(window()))
    provider.extract.assert_awaited_once()


@pytest.mark.parametrize("crm,knowledge", [(False, True), (True, False)])
def test_invalid_disabled_output_cannot_block_the_other_consumer(
    crm: bool, knowledge: bool
) -> None:
    async def extract(invocation: CLIRequest) -> CLIResponse:
        outgoing = json.loads(invocation.input_json)
        assert "crm_enabled" not in outgoing
        baseline = await FakeLLM().extract(window())
        assert isinstance(baseline, dict)
        if not crm:
            baseline["items"] = [{"invalid": "Disabled item"}]
            baseline["resolutions"] = "Disabled resolutions"
        if not knowledge:
            baseline["knowledge"] = [{"invalid": "Disabled knowledge"}]
        rows = [
            {
                "type": "system",
                "subtype": "init",
                "tools": [],
                "mcp_servers": [],
                "session_id": "fixture",
            },
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": json.dumps(baseline),
                "session_id": "fixture",
            },
        ]
        return CLIResponse(0, "\n".join(map(json.dumps, rows)).encode())

    provider = SubscriptionProvider("claude", extract)
    result = asyncio.run(
        ExtractionPipeline(provider).extract(window(), crm_enabled=crm, knowledge_enabled=knowledge)
    )
    assert bool(result.items) == crm
    assert bool(result.knowledge) == knowledge
