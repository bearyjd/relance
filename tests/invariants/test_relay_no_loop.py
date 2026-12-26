"""Invariant 3: nothing the relay sends can come back as a message or a command."""

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2
import pytest

from relance.ingest.envelope import message_address
from relance.relay.commands import Command, parse
from relance.relay.gateway.app import GatewayTokens, create_app
from relance.relay.gateway.signal import SignalAdapter, classify
from relance.relay.service import TAG, ZONE, Message, Relay
from relance.relay.store import Ref, RelayStore

OWNER = "00000000-0000-4000-8000-000000000001"
START = 1760000000000
NOW = datetime.fromtimestamp(START / 1000, UTC)
TOKENS = GatewayTokens("example-ingest-" * 3, "example-self-" * 3, "example-send-" * 3)
COMMANDS = [
    "done 12",
    "DONE 12",
    "snooze 12 tomorrow",
    "why 12",
    "who Example",
    "open",
    "digest",
    "approve 5",
    "reject 5",
    "note Example reminder",
    "find example",
    "ignore Example",
    "draft 12",
]
OUTPUTS = [*COMMANDS, "", " open", "\nopen", "Relance: open", "1. Example asked for a reply"]


class Memory(RelayStore):
    """Record in memory. With `crash`, sends succeed but are never confirmed."""

    def __init__(self, *, crash: bool = False) -> None:
        self.crash = crash
        self.sent: set[int] = set()
        self.commands: dict[int, str] = {}

    def begin(self, kind: str, refs: Sequence[Ref]) -> int:
        return 1

    def confirm(self, outbound: int, sent_ts_ms: int) -> None:
        if self.crash:
            raise RuntimeError("Synthetic crash")
        self.sent.add(sent_ts_ms)

    def sent_refs(self, sent_ts_ms: int) -> tuple[Ref, ...] | None:
        return () if sent_ts_ms in self.sent else None

    def claim(self, received_ts_ms: int, verb: str, outcome: str) -> bool:
        new = received_ts_ms not in self.commands
        self.commands.setdefault(received_ts_ms, verb)
        return new

    def finish(self, received_ts_ms: int, outcome: str) -> None:
        pass


class Account(SignalAdapter):
    """Stand in for the owner's Signal account and keep what it was asked to send."""

    def __init__(self) -> None:
        super().__init__(Path("unused"), UUID(OWNER))
        self.sent: list[tuple[int, str]] = []

    async def send_self(self, text: str) -> int:
        self.sent.append((START + len(self.sent), text))
        return self.sent[-1][0]


def echoes(stamp: int, text: str) -> list[dict[str, Any]]:
    """Both ways Signal reports a message to yourself, from this device and another."""
    data = {"timestamp": stamp, "message": text}
    return [
        {"sourceUuid": OWNER, "sourceDevice": device, "timestamp": stamp, **payload}
        for device in (1, 2)
        for payload in (
            {"dataMessage": data},
            {"syncMessage": {"sentMessage": {**data, "destinationUuid": OWNER}}},
        )
    ]


async def replay(texts: list[str], *, crash: bool, tagged: bool) -> tuple[list[Command], Memory]:
    """Post every text through the gateway, then deliver every output back twice."""
    account, store, executed = Account(), Memory(crash=crash), []

    async def dispatch(command: Command, refs: tuple[Ref, ...]) -> Message | None:
        executed.append(command)
        return Message("ack", "done 12")

    app = create_app(account, TOKENS)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://gateway"
    ) as client:
        relay = Relay(store, client, TOKENS.send, UUID(OWNER), dispatch=dispatch, clock=lambda: NOW)
        if tagged:
            for text in texts:
                try:
                    await relay.post(Message("digest", text, (Ref("item", 12),)))
                except RuntimeError:
                    assert crash
        else:
            account.sent = [(START + index, text) for index, text in enumerate(texts)]
        assert len(account.sent) == len(texts)
        for stamp, text in list(account.sent) * 2:
            for envelope in echoes(stamp, text):
                # The self chat is addressed to no conversation, so ingest stores nothing.
                assert message_address(envelope, OWNER) is None
                routed = classify(envelope, OWNER, {OWNER})
                assert routed is not None and routed[0] == "self"
                await relay.handle(routed[1])
    return executed, store


@pytest.mark.parametrize("crash", [False, True])
def test_no_relay_output_becomes_a_command(crash: bool) -> None:
    executed, store = asyncio.run(replay(OUTPUTS, crash=crash, tagged=True))
    assert not executed and not store.commands
    assert len(store.sent) == (0 if crash else len(OUTPUTS))


def test_the_same_text_from_the_owner_is_a_command() -> None:
    executed, store = asyncio.run(replay(COMMANDS, crash=False, tagged=False))
    assert len(executed) == len(COMMANDS)  # Once each, though all arrive eight times.
    assert set(store.commands) == {START + index for index in range(len(COMMANDS))}


@pytest.mark.parametrize("quoted", [False, True])
def test_the_grammar_cannot_spell_the_tag(quoted: bool) -> None:
    for text in OUTPUTS:
        assert parse(TAG + text, now=NOW, zone=ZONE, quoted=quoted) is None
