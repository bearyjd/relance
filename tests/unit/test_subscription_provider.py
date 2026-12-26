import asyncio
import json
import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from relance.extraction.output import InvalidProviderOutput
from relance.extraction.provider import ExtractionInput
from relance.extraction.subscription import (
    MAX_EVENTS,
    MAX_INPUT,
    CLIRequest,
    CLIResponse,
    FallbackProvider,
    Provider,
    ProviderInterrupted,
    ProviderUnavailable,
    SubscriptionProvider,
)

IDENTIFIER = "fixture" + "@" + "example.test"
INIT = {"type": "system", "subtype": "init", "tools": [], "mcp_servers": []}
THREAD = {"type": "thread.started", "thread_id": "synthetic-thread"}
TURN = {"type": "turn.started"}
DONE = {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 50}}


def extraction_request() -> ExtractionInput:
    return {
        "now": "2026-02-03T09:00:00Z",
        "timezone": "UTC",
        "conversation": {"type": "direct", "knowledge": True},
        "participants": ["me", "p1"],
        "open_items": [{"ref": 1, "kind": "ask", "who": "p1", "summary": "Review the draft"}],
        "examples": [],
        "context": [],
        "new": [{"mid": "m1", "from": "p1", "ts": "2026-02-03T08:05:00Z", "text": IDENTIFIER}],
    }


def answer(summary: str = "Review the draft") -> dict[str, Any]:
    return {
        "items": [
            {
                "kind": "ask",
                "who": "p1",
                "summary": summary,
                "sources": ["m1"],
                "confidence": 0.9,
                "directed_at_me": True,
                "due_date": None,
                "due_hint": None,
                "same_as": None,
            }
        ],
        "knowledge": [],
        "resolutions": [],
    }


def transcript(*rows: dict[str, Any], exit_code: int = 0) -> CLIResponse:
    if any(row["type"] == "system" for row in rows):
        rows = tuple({"session_id": "synthetic-session", **row} for row in rows)
    payload = "".join(json.dumps(row) + "\n" for row in rows).encode()
    return CLIResponse(exit_code, payload)


def claude_result(value: object) -> dict[str, Any]:
    return {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(value)}


def codex_message(value: object) -> dict[str, Any]:
    return {
        "type": "item.completed",
        "item": {"id": "item_1", "type": "agent_message", "text": json.dumps(value)},
    }


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_provider_redacts_request_and_restores_display_text(name: Provider) -> None:
    async def exchange(invocation: CLIRequest) -> CLIResponse:
        assert invocation.provider == name
        assert IDENTIFIER.encode() not in invocation.input_json
        assert IDENTIFIER not in repr(invocation)
        assert json.loads(invocation.schema)["additionalProperties"] is False
        token = json.loads(invocation.input_json)["new"][0]["text"]
        assert token.startswith("[[relance-")
        result = answer(token)
        if name == "claude":
            assistant = {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "{}"}]},
            }
            return transcript(INIT, assistant, claude_result(result))
        reasoning = {
            "type": "item.completed",
            "item": {"id": "item_0", "type": "reasoning", "text": "Reasoning"},
        }
        return transcript(THREAD, TURN, reasoning, codex_message(result), DONE)

    provider = SubscriptionProvider(name, exchange)
    assert asyncio.run(provider.extract(extraction_request())) == answer(IDENTIFIER)


@pytest.mark.parametrize(
    "init",
    [
        {**INIT, "tools": ["Read"]},
        {**INIT, "mcp_servers": ["fixture"]},
        {"type": "system", "subtype": "init", "mcp_servers": []},
    ],
)
def test_claude_requires_empty_capability_lists(init: dict[str, Any]) -> None:
    transport = AsyncMock(return_value=transcript(init, claude_result(answer())))
    with pytest.raises(InvalidProviderOutput, match="empty tool set"):
        asyncio.run(SubscriptionProvider("claude", transport).extract(extraction_request()))


@pytest.mark.parametrize(
    "name,reply",
    [
        (
            "claude",
            transcript(
                INIT,
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "tool_use", "name": "Read"}]},
                },
                claude_result(answer()),
            ),
        ),
        ("claude", transcript(INIT, claude_result(answer()), {"type": "user"})),
        (
            "codex",
            transcript(
                THREAD,
                TURN,
                codex_message(answer()),
                {"type": "item.started", "item": {"type": "command_execution"}},
                DONE,
            ),
        ),
        ("codex", transcript(THREAD, TURN, codex_message(answer()), DONE, {"type": "error"})),
        ("codex", transcript(THREAD, TURN, codex_message(answer()), DONE, exit_code=1)),
        ("codex", transcript(THREAD, TURN, codex_message(answer()))),
        ("claude", CLIResponse(0, b'{"type":"system","type":"result"}\n')),
    ],
)
def test_unapproved_or_incomplete_stream_never_falls_back(
    name: Provider, reply: CLIResponse
) -> None:
    fallback = AsyncMock()
    primary = SubscriptionProvider(name, AsyncMock(return_value=reply))
    with pytest.raises(InvalidProviderOutput):
        asyncio.run(FallbackProvider(primary, fallback).extract(extraction_request()))
    fallback.extract.assert_not_called()


def test_fallback_on_provider_unavailability() -> None:
    primary = SubscriptionProvider(
        "claude",
        AsyncMock(
            return_value=transcript(
                INIT,
                {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
                {
                    **claude_result(None),
                    "is_error": True,
                    "api_error_status": 429,
                    "terminal_reason": "blocking_limit",
                },
                exit_code=1,
            )
        ),
    )
    secondary = AsyncMock(return_value=transcript(THREAD, TURN, codex_message(answer()), DONE))
    provider = FallbackProvider(primary, SubscriptionProvider("codex", secondary))
    assert asyncio.run(provider.extract(extraction_request())) == answer()
    secondary.assert_awaited_once()


def test_transport_deadline_and_output_bounds() -> None:
    async def slow(_: CLIRequest) -> CLIResponse:
        await asyncio.sleep(1)
        raise AssertionError("Expected the provider deadline to cancel the exchange")

    fallback = AsyncMock()
    with pytest.raises(ProviderInterrupted, match="timed out"):
        primary = SubscriptionProvider("codex", slow, timeout=0.01)
        asyncio.run(FallbackProvider(primary, fallback).extract(extraction_request()))
    fallback.extract.assert_not_called()
    oversized = CLIResponse(0, b"x" * (1024 * 1024 + 1))
    with pytest.raises(InvalidProviderOutput, match="size limit"):
        asyncio.run(
            SubscriptionProvider("codex", AsyncMock(return_value=oversized)).extract(
                extraction_request()
            )
        )


@pytest.mark.parametrize(
    "field, value",
    [
        ("sources", ["m2"]),
        ("sources", ["m1", "m1"]),
        ("same_as", 2),
        ("save_to", "elsewhere"),
        ("due_date", "2026-02-30"),
        ("due_date", "20260203"),
    ],
)
def test_invalid_output_shape_or_reference_is_rejected(field: str, value: object) -> None:
    result = answer()
    result["items"][0][field] = value
    provider = SubscriptionProvider(
        "claude", AsyncMock(return_value=transcript(INIT, claude_result(result)))
    )
    with pytest.raises(InvalidProviderOutput):
        asyncio.run(provider.extract(extraction_request()))


def test_display_length_is_checked_after_restoration() -> None:
    async def exchange(invocation: CLIRequest) -> CLIResponse:
        token = json.loads(invocation.input_json)["new"][0]["text"]
        return transcript(INIT, claude_result(answer(token)))

    request = extraction_request()
    request["new"][0]["text"] = "https://example.test/" + "x" * 200
    with pytest.raises(InvalidProviderOutput, match="display length"):
        asyncio.run(SubscriptionProvider("claude", exchange).extract(request))


@pytest.mark.parametrize(
    "name,reply,exception",
    [
        (
            "claude",
            transcript(INIT, {**claude_result(None), "is_error": True}, exit_code=1),
            ProviderInterrupted,
        ),
        (
            "claude",
            transcript(
                INIT,
                {
                    **claude_result(None),
                    "is_error": True,
                    "subtype": "error_during_execution",
                    "errors": ["Synthetic failure"],
                },
                exit_code=1,
            ),
            ProviderInterrupted,
        ),
        (
            "claude",
            transcript(
                INIT,
                {
                    **claude_result(None),
                    "is_error": True,
                    "api_error_status": 429,
                    "permission_denials": [{"tool_name": "Read"}],
                },
                exit_code=1,
            ),
            InvalidProviderOutput,
        ),
        (
            "codex",
            transcript(THREAD, TURN, {"type": "turn.failed"}, exit_code=1),
            InvalidProviderOutput,
        ),
        (
            "codex",
            transcript(
                THREAD,
                TURN,
                {"type": "turn.failed", "error": {"message": "Synthetic failure"}},
                exit_code=1,
            ),
            ProviderInterrupted,
        ),
        (
            "codex",
            transcript(
                THREAD, TURN, {"type": "error", "message": "Synthetic stream error"}, exit_code=1
            ),
            InvalidProviderOutput,
        ),
    ],
)
def test_failure_never_transmits_to_fallback_without_availability_evidence(
    name: Provider, reply: CLIResponse, exception: type[Exception]
) -> None:
    fallback = AsyncMock()
    primary = SubscriptionProvider(name, AsyncMock(return_value=reply))
    with pytest.raises(exception):
        asyncio.run(FallbackProvider(primary, fallback).extract(extraction_request()))
    fallback.extract.assert_not_called()


@pytest.mark.parametrize("kind", ["item.started", "item.updated"])
def test_incomplete_codex_reasoning_sequence_is_rejected(kind: str) -> None:
    reasoning = {"type": kind, "item": {"id": "item_0", "type": "reasoning", "text": "Reasoning"}}
    reply = transcript(THREAD, TURN, reasoning, codex_message(answer()), DONE)
    with pytest.raises(InvalidProviderOutput, match="(active item|reasoning sequence)"):
        asyncio.run(
            SubscriptionProvider("codex", AsyncMock(return_value=reply)).extract(
                extraction_request()
            )
        )


def test_input_and_event_limits_are_enforced() -> None:
    exchange = AsyncMock()
    request = extraction_request()
    request["new"][0]["text"] = "x" * MAX_INPUT
    with pytest.raises(ValueError, match="input exceeded"):
        asyncio.run(SubscriptionProvider("claude", exchange).extract(request))
    exchange.assert_not_awaited()
    rate_event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}
    transcript_at_limit = transcript(
        INIT, *([rate_event] * (MAX_EVENTS - 2)), claude_result(answer())
    )
    exchange.return_value = transcript_at_limit
    read = SubscriptionProvider("claude", exchange)
    assert asyncio.run(read.extract(extraction_request())) == answer()
    exchange.return_value = CLIResponse(0, transcript_at_limit.stdout + b"{}\n")
    with pytest.raises(InvalidProviderOutput, match="event count"):
        asyncio.run(read.extract(extraction_request()))


def test_restores_only_explicit_display_paths() -> None:
    async def exchange(invocation: CLIRequest) -> CLIResponse:
        token = json.loads(invocation.input_json)["new"][0]["text"]
        result = answer(token)
        result["items"][0]["due_hint"] = token
        result["knowledge"] = [
            {
                "kind": "reference",
                "subject": token,
                "text": token,
                "sources": ["m1"],
                "confidence": 1,
            }
        ]
        return transcript(INIT, claude_result(result))

    expected = answer(IDENTIFIER)
    expected["items"][0]["due_hint"] = IDENTIFIER
    expected["knowledge"] = [
        {
            "kind": "reference",
            "subject": IDENTIFIER,
            "text": IDENTIFIER,
            "sources": ["m1"],
            "confidence": 1,
        }
    ]
    provider = SubscriptionProvider("claude", exchange)
    assert asyncio.run(provider.extract(extraction_request())) == expected


@pytest.mark.parametrize("late_failure", [False, True])
def test_expired_transport_cannot_return_or_trigger_fallback(late_failure: bool) -> None:
    async def exchange(_: CLIRequest) -> CLIResponse:
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            if late_failure:
                raise ProviderUnavailable("Synthetic late transport failure") from None
            return transcript(INIT, claude_result(answer()))
        raise AssertionError("Expected the provider deadline to cancel the exchange")

    fallback = AsyncMock()
    provider = FallbackProvider(SubscriptionProvider("claude", exchange, timeout=0.01), fallback)
    with pytest.raises(ProviderInterrupted, match="timed out"):
        asyncio.run(provider.extract(extraction_request()))
    fallback.extract.assert_not_called()


@pytest.mark.parametrize("wrong_session", [False, True])
def test_rate_notice_alone_or_from_another_session_cannot_trigger_fallback(
    wrong_session: bool,
) -> None:
    notice = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}
    failure = {**claude_result(None), "is_error": True}
    if wrong_session:
        notice["session_id"] = "other-session"
        failure.update(api_error_status=429, terminal_reason="blocking_limit")
    transport = AsyncMock(return_value=transcript(INIT, notice, failure))
    fallback = AsyncMock()
    error = InvalidProviderOutput if wrong_session else ProviderInterrupted
    with pytest.raises(error):
        asyncio.run(
            FallbackProvider(SubscriptionProvider("claude", transport), fallback).extract(
                extraction_request()
            )
        )
    fallback.extract.assert_not_called()


@pytest.mark.parametrize(
    "extra",
    [{"structured_output": {}}, {"api_error_status": 429}, {"errors": ["Synthetic failure"]}],
)
def test_claude_success_rejects_conflicting_terminal_metadata(extra: dict[str, object]) -> None:
    transport = AsyncMock(return_value=transcript(INIT, {**claude_result(answer()), **extra}))
    with pytest.raises(InvalidProviderOutput):
        asyncio.run(SubscriptionProvider("claude", transport).extract(extraction_request()))


@pytest.mark.parametrize("late_failure", [False, True])
def test_elapsed_deadline_is_enforced_before_the_timeout_callback(late_failure: bool) -> None:
    async def exchange(_: CLIRequest) -> CLIResponse:
        time.sleep(0.02)
        if late_failure:
            raise ProviderUnavailable("Synthetic late transport failure")
        return transcript(INIT, claude_result(answer()))

    fallback = AsyncMock()
    provider = FallbackProvider(SubscriptionProvider("claude", exchange, timeout=0.01), fallback)
    with pytest.raises(ProviderInterrupted, match="timed out"):
        asyncio.run(provider.extract(extraction_request()))
    fallback.extract.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [{"subtype": "success", "result": None}, {"subtype": "error_during_execution", "errors": [1]}],
)
def test_malformed_availability_payload_cannot_trigger_fallback(payload: dict[str, object]) -> None:
    failure = {
        "type": "result",
        "is_error": True,
        "api_error_status": 429,
        "terminal_reason": "blocking_limit",
        **payload,
    }
    transport = AsyncMock(return_value=transcript(INIT, failure, exit_code=1))
    fallback = AsyncMock()
    with pytest.raises(InvalidProviderOutput):
        asyncio.run(
            FallbackProvider(SubscriptionProvider("claude", transport), fallback).extract(
                extraction_request()
            )
        )
    fallback.extract.assert_not_called()
