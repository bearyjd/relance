"""Run stand-in command-line tools and check that tool activity costs them their answer.

Each stand-in is a small local program that prints a synthetic transcript. The worker starts it
the way it starts the real tool. No model or network is involved.
"""

import asyncio
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_subscription_provider import (
    DONE,
    INIT,
    THREAD,
    TURN,
    answer,
    claude_result,
    codex_message,
    extraction_request,
    transcript,
)

from relance.extraction import runner
from relance.extraction.output import InvalidProviderProtocol
from relance.extraction.subscription import (
    CLIRequest,
    CLIResponse,
    FallbackProvider,
    Provider,
    SubscriptionProvider,
)

CREDENTIAL: dict[Provider, str] = {
    "claude": "synthetic-subscription-credential",
    "codex": '{"auth_mode":"chatgpt","tokens":{"access_token":"synthetic"}}',
}
# Fields as the Codex event stream gives them. `text` is added to some, so that only the type
# of the item can be the reason for a refusal.
TOOL_ITEMS: dict[str, dict[str, Any]] = {
    "command_execution": {"command": "ls", "aggregated_output": "", "exit_code": 0},
    "file_change": {"changes": [{"path": "example.txt", "kind": "add"}]},
    "mcp_tool_call": {"server": "example", "tool": "read", "arguments": {}},
    "web_search": {"query": "example"},
    "todo_list": {"items": [{"text": "Example", "completed": True}]},
    "error": {"message": "Synthetic warning"},
    # A type the worker has no name for, and one that does not exist.
    "collab_tool_call": {"tool": "spawn_agent", "prompt": "example"},
    "made_up_activity": {"detail": "example"},
}
# Events that are not about an item.
STRAY_EVENTS: list[dict[str, Any]] = [
    {"type": "error", "message": "Synthetic stream error"},
    {"type": "exec_command_begin", "command": ["ls"]},
    {"type": "mcp_tool_call_begin", "server": "example", "tool": "read"},
    {"type": "item.made_up", "item": {"id": "item_0", "type": "reasoning", "text": "Example"}},
    {"type": "made_up.event"},
    {"type": None},
]


def extract(
    provider: Provider, folder: Path, monkeypatch: pytest.MonkeyPatch, *rows: dict[str, Any]
) -> object:
    """Send one request through a stand-in tool that prints these events."""
    credential, output = folder / "credential", folder / "transcript.jsonl"
    credential.write_text(CREDENTIAL[provider])
    credential.chmod(0o400)
    output.write_bytes(transcript(*rows).stdout)
    tool = folder / provider
    tool.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "assert sys.stdin.buffer.read()\n"
        f"sys.stdout.buffer.write(pathlib.Path({str(output)!r}).read_bytes())\n"
    )
    tool.chmod(0o700)
    command = runner.command

    def stand_in(name: Provider, scratch: Path, model: str | None) -> list[str]:
        return [str(tool), *command(name, scratch, model)[1:]]

    monkeypatch.setattr(runner, "SECRET", credential)
    monkeypatch.setattr(runner, "SCRATCH", folder)
    monkeypatch.setattr(runner, "command", stand_in)

    async def transport(request: CLIRequest) -> CLIResponse:
        return await runner.run(request.provider, request.input_json)

    # Another provider must not answer instead.
    fallback = AsyncMock()
    fallback.extract.side_effect = AssertionError("fell back")
    primary = SubscriptionProvider(provider, transport)
    return asyncio.run(FallbackProvider(primary, fallback).extract(extraction_request()))


def test_a_stand_in_without_tools_is_believed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for provider, rows in (
        ("claude", (INIT, claude_result(answer()))),
        ("codex", (THREAD, TURN, codex_message(answer()), DONE)),
    ):
        folder = tmp_path / provider
        folder.mkdir()
        with monkeypatch.context() as patch:
            assert extract(provider, folder, patch, *rows) == answer()  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "listed",
    [
        {"tools": ["Read"]},
        {"tools": ["mcp__example__read"]},
        {"mcp_servers": [{"name": "example", "status": "connected"}]},
        {"mcp_servers": [{"name": "example", "status": "failed"}]},
    ],
)
def test_claude_with_any_tool_or_server_is_refused(
    listed: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(InvalidProviderProtocol, match="empty tool set"):
        extract("claude", tmp_path, monkeypatch, {**INIT, **listed}, claude_result(answer()))


@pytest.mark.parametrize(
    "event",
    [
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "Example"}]}},
        {"type": "tool_progress", "tool_name": "Read"},
        {"type": "made_up_event"},
    ],
)
def test_claude_with_any_other_event_loses_its_answer(
    event: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(InvalidProviderProtocol, match="Unexpected Claude event"):
        extract("claude", tmp_path, monkeypatch, INIT, event, claude_result(answer()))


@pytest.mark.parametrize("position", range(5))
@pytest.mark.parametrize("event", STRAY_EVENTS, ids=lambda event: str(event["type"]))
def test_codex_with_any_other_event_loses_its_answer(
    event: dict[str, Any], position: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Positions 2 and 3 are inside the turn, before and after the message.
    rows = [THREAD, TURN, codex_message(answer()), DONE]
    rows.insert(position, event)
    with pytest.raises(InvalidProviderProtocol, match="Unexpected Codex event"):
        extract("codex", tmp_path, monkeypatch, *rows)


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("phase", ["item.started", "item.updated", "item.completed"])
@pytest.mark.parametrize("kind", TOOL_ITEMS)
def test_codex_with_any_tool_event_loses_its_answer(
    kind: str, phase: str, after: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = {"id": "item_0", "type": kind, "status": "completed", **TOOL_ITEMS[kind]}
    message = codex_message(answer())
    for shown, reason in (
        ({**item, "text": "Example"}, "Unexpected Codex item activity"),
        (item, "Codex item"),
    ):
        event = {"type": phase, "item": shown}
        rows = (message, event) if after else (event, message)
        with (
            monkeypatch.context() as patch,
            pytest.raises(InvalidProviderProtocol, match=reason),
        ):
            extract("codex", tmp_path, patch, THREAD, TURN, *rows, DONE)
        (tmp_path / "credential").unlink()


@pytest.mark.parametrize("kind", TOOL_ITEMS)
def test_codex_tool_output_is_never_taken_for_the_answer(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = codex_message(answer())["item"]
    event = {"type": "item.completed", "item": {**said, **TOOL_ITEMS[kind], "type": kind}}
    with pytest.raises(InvalidProviderProtocol, match="Unexpected Codex item activity"):
        extract("codex", tmp_path, monkeypatch, THREAD, TURN, event, DONE)
