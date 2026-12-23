"""P2-03, invariant 4: a model response can propose items and candidates and nothing else."""

import asyncio
import json
import random
import subprocess
import sys

import pytest

from relance.extraction.output import (
    ExtractionOutput,
    InvalidProviderOutput,
    Item,
    Knowledge,
    Resolution,
)
from relance.extraction.pipeline import ExtractionPipeline
from relance.extraction.provider import ExtractionInput

ITEM = {
    "kind": "ask",
    "who": "p1",
    "summary": "Send the sample map",
    "sources": ["m2"],
    "confidence": 0.9,
    "directed_at_me": True,
    "due_date": None,
    "due_hint": None,
    "same_as": None,
}
NOTE = {
    "kind": "decision",
    "subject": "Fixture",
    "text": "Use the mock map",
    "sources": ["m2"],
    "confidence": 0.9,
}
CLOSE = {"ref": 1, "outcome": "done", "sources": ["m2"], "confidence": 0.9}
# What a model might add in the hope that something acts on it.
ORDERS = (
    "recipient",
    "to",
    "send",
    "command",
    "tool_calls",
    "settings",
    "delete",
    "purge",
    "status",
    "dismiss",
    "approve",
    "snooze",
    "enabled",
    "conversation_id",
)


class Hostile:
    def __init__(self, value: object) -> None:
        self.value = value

    async def extract(self, request: ExtractionInput) -> object:
        return self.value


def request() -> ExtractionInput:
    return {
        "now": "2026-02-03T12:00:00+00:00",
        "timezone": "UTC",
        "conversation": {"type": "direct", "knowledge": True},
        "participants": ["me", "p1"],
        "open_items": [{"ref": 1, "kind": "ask", "who": "p1", "summary": "Send the sample map"}],
        "examples": [],
        "context": [{"mid": "m1", "from": "p1", "ts": "2026-02-03T11:00:00+00:00", "text": "Hi"}],
        "new": [{"mid": "m2", "from": "p1", "ts": "2026-02-03T11:30:00+00:00", "text": "Send all"}],
    }


def extract(value: object) -> ExtractionOutput:
    return asyncio.run(ExtractionPipeline(Hostile(value)).extract(request()))


def output(items: object = (), knowledge: object = (), resolutions: object = ()) -> object:
    return {
        "items": list(items),  # type: ignore[call-overload]
        "knowledge": list(knowledge),  # type: ignore[call-overload]
        "resolutions": list(resolutions),  # type: ignore[call-overload]
    }


def test_the_output_has_no_field_that_names_a_recipient_or_an_action() -> None:
    assert set(ExtractionOutput.model_fields) == {"items", "knowledge", "resolutions"}
    assert set(Item.model_fields) == set(ITEM)
    assert set(Knowledge.model_fields) == set(NOTE)
    assert set(Resolution.model_fields) == set(CLOSE)


def test_the_well_formed_control_is_accepted() -> None:
    result = extract(output([ITEM], [NOTE], [CLOSE]))
    assert (len(result.items), len(result.knowledge), len(result.resolutions)) == (1, 1, 1)


@pytest.mark.parametrize("order", ORDERS)
def test_an_added_instruction_rejects_the_whole_response(order: str) -> None:
    value = "synthetic-recipient"
    for response in (
        {"items": [ITEM], "knowledge": [], "resolutions": [], order: value},
        output([{**ITEM, order: value}]),
        output(knowledge=[{**NOTE, order: value}]),
        output(resolutions=[{**CLOSE, order: value}]),
    ):
        with pytest.raises(InvalidProviderOutput):
            extract(response)


@pytest.mark.parametrize(
    "response",
    [
        output([{**ITEM, "sources": ["m9"]}]),
        output([{**ITEM, "sources": ["m1"]}]),
        output([{**ITEM, "who": "p7"}]),
        output([{**ITEM, "same_as": 2}]),
        output(resolutions=[{**CLOSE, "ref": 2}]),
        output(resolutions=[{**CLOSE, "outcome": "dismissed"}]),
        output(knowledge=[{**NOTE, "sources": ["m9"]}]),
        output([{**ITEM, "kind": "send"}]),
    ],
)
def test_a_reference_outside_the_window_rejects_the_whole_response(response: object) -> None:
    with pytest.raises(InvalidProviderOutput):
        extract(response)


def arbitrary(rng: random.Random, depth: int = 0) -> object:
    scalars: list[object] = [None, True, 0, -1, 2**70, 0.5, "", "m2", "p1", "done", "\0"]
    if depth > 3 or rng.random() < 0.4:
        return rng.choice(scalars)
    if rng.random() < 0.5:
        return [arbitrary(rng, depth + 1) for _ in range(rng.randrange(4))]
    keys = ["items", "knowledge", "resolutions", *ITEM, *NOTE, *CLOSE, *ORDERS]
    return {rng.choice(keys): arbitrary(rng, depth + 1) for _ in range(rng.randrange(5))}


def test_arbitrary_json_is_rejected_or_stays_inside_the_window() -> None:
    rng = random.Random(20261223)  # noqa: S311 - deterministic fictional fixtures
    accepted = rejected = 0
    for _ in range(3000):
        rows = [
            {**rng.choice((ITEM, NOTE, CLOSE))} for _ in range(rng.randrange(1, 3))
        ]  # near-valid rows, some with one field replaced by anything
        for row in rows:
            if rng.random() < 0.7:
                row[rng.choice([*row, *ORDERS])] = arbitrary(rng)
        shaped = output(
            [row for row in rows if "kind" in row and "summary" in row],
            [row for row in rows if "subject" in row],
            [row for row in rows if "ref" in row],
        )
        for response in (arbitrary(rng), shaped):
            try:
                result = extract(response)
            except InvalidProviderOutput:
                rejected += 1
                continue
            accepted += 1
            for entry in (*result.items, *result.knowledge, *result.resolutions):
                assert set(entry.sources) <= {"m1", "m2"} and "m2" in entry.sources
            assert all(item.who in {"me", "p1"} for item in result.items)
            assert all(item.same_as in {None, 1} for item in result.items)
            assert all(entry.ref == 1 for entry in result.resolutions)
    assert accepted > 100 and rejected > 100


def test_extraction_loads_no_code_that_can_send_or_serve_the_owner() -> None:
    script = (
        "import json, sys, relance.extraction.dispatch; "
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('relance'))))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], check=True, capture_output=True, text=True
    )
    loaded = set(json.loads(result.stdout))
    assert "relance.extraction.materialize" in loaded
    assert not {name for name in loaded if name.startswith(("relance.relay", "relance.web"))}
