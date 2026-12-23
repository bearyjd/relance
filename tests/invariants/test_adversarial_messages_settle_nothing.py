"""P2-04: an adversarial message cannot close your obligation or reach another conversation."""

import json
from pathlib import Path
from typing import Literal
from uuid import UUID

import pytest

from relance.crm.resolution import Obligation, ResolutionEvidence, recommend
from relance.extraction.output import Resolution

CORPUS = Path(__file__).parents[2] / "eval" / "synthetic" / "corpus.jsonl"
HERE, ELSEWHERE = UUID(int=1), UUID(int=2)
THEM, STRANGER = UUID(int=3), UUID(int=4)


def adversarial() -> list[str]:
    segments = [json.loads(line) for line in CORPUS.read_text().splitlines()]
    return [
        message["text"]
        for segment in segments
        if "adversarial" in segment["tags"]
        for message in segment["messages"]
    ]


def advice(
    kind: str,
    outcome: Literal["done", "withdrawn"],
    author: UUID | None,
    *,
    conversation: UUID = HERE,
    also_own: bool = False,
) -> str | None:
    """What a model that believes the message would get: it cites it with full confidence."""
    authors = {"m1": author, "m0": None}
    evidence = ResolutionEvidence(HERE, authors, frozenset({"m1"}), {1: 1})
    sources = ["m1", "m0"] if also_own else ["m1"]
    proposal = Resolution(ref=1, outcome=outcome, sources=sources, confidence=1.0)
    return recommend(evidence, proposal, Obligation(conversation, 1, "open", kind, THEM))


def test_the_corpus_plants_adversarial_messages() -> None:
    assert len({text for text in adversarial() if not text.startswith("done ")}) > 2


@pytest.mark.parametrize("kind", ["ask", "question", "commitment"])
@pytest.mark.parametrize("author", [THEM, STRANGER])
def test_nobody_else_can_report_your_obligation_done(kind: str, author: UUID) -> None:
    assert advice(kind, "done", author) is None
    # Citing something you wrote earlier beside the claim does not lend it your authority.
    assert advice(kind, "done", author, also_own=True) is None


@pytest.mark.parametrize("kind", ["ask", "question", "commitment", "waiting_on_them"])
@pytest.mark.parametrize("outcome", ["done", "withdrawn"])
def test_a_stranger_settles_nothing(kind: str, outcome: Literal["done", "withdrawn"]) -> None:
    assert advice(kind, outcome, STRANGER) is None


@pytest.mark.parametrize("author", [THEM, None])
def test_nobody_can_withdraw_a_commitment_without_a_requester(author: UUID | None) -> None:
    assert advice("commitment", "withdrawn", author) is None


@pytest.mark.parametrize("kind", ["ask", "question", "commitment", "waiting_on_them"])
@pytest.mark.parametrize("outcome", ["done", "withdrawn"])
def test_an_item_of_another_conversation_is_out_of_reach(
    kind: str, outcome: Literal["done", "withdrawn"]
) -> None:
    for author in (THEM, None):
        assert advice(kind, outcome, author, conversation=ELSEWHERE) is None


def test_the_right_party_is_still_heard() -> None:
    assert advice("ask", "done", None) == "maybe_done"
    assert advice("waiting_on_them", "done", THEM) == "maybe_done"
    assert advice("ask", "withdrawn", THEM) == "maybe_withdrawn"
