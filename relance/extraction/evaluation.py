"""Deterministic evaluation of extraction proposals against labelled segments."""

from collections import Counter
from dataclasses import dataclass, field
from typing import TypedDict

from .output import ExtractionOutput
from .pipeline import ExtractionPipeline
from .provider import Conversation, ExtractionInput, Message, OpenItem

KINDS = ("ask", "commitment", "question", "waiting_on_them", "fyi")


class Label(TypedDict, total=False):
    kind: str
    who: str
    sources: list[str]
    due: str
    ref: int
    outcome: str


class Expected(TypedDict):
    items: list[Label]
    knowledge: list[Label]
    resolutions: list[Label]


class Segment(TypedDict):
    now: str
    conversation: Conversation
    participants: list[str]
    messages: list[Message]
    open_items: list[OpenItem]
    expected: Expected
    tags: list[str]


@dataclass(frozen=True)
class Candidate:
    category: str
    sources: frozenset[str]
    due: str | None = None


def match(predictions: list[Candidate], expected: list[Candidate]) -> list[tuple[int, int]]:
    """Find the largest one-to-one assignment, exploring stronger overlaps first."""
    choices = [
        sorted(
            (-overlap, right)
            for right, label in enumerate(expected)
            if proposal.category == label.category
            and (overlap := len(proposal.sources & label.sources)) > 0
        )
        for proposal in predictions
    ]
    assigned: dict[int, int] = {}

    def assign(left: int, visited: set[int]) -> bool:
        for _, right in choices[left]:
            if right in visited:
                continue
            visited.add(right)
            other = assigned.get(right)
            if other is None or assign(other, visited):
                assigned[right] = left
                return True
        return False

    for _, left in sorted(
        (options[0][0], index) for index, options in enumerate(choices) if options
    ):
        assign(left, set())
    return sorted((left, right) for right, left in assigned.items())


def ratio(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


@dataclass
class Scores:
    predicted: Counter[str] = field(default_factory=Counter)
    expected: Counter[str] = field(default_factory=Counter)
    matched: Counter[str] = field(default_factory=Counter)
    due_matches: int = 0
    due_labels: int = 0

    def add(self, predictions: list[Candidate], labels: list[Candidate]) -> int:
        self.predicted.update(row.category for row in predictions)
        self.expected.update(row.category for row in labels)
        self.due_labels += sum(row.due is not None for row in labels)
        pairs = match(predictions, labels)
        self.matched.update(labels[right].category for _, right in pairs)
        self.due_matches += sum(
            labels[right].due is not None and predictions[left].due == labels[right].due
            for left, right in pairs
        )
        return len(predictions) - len(pairs)

    def rates(self, *kinds: str) -> dict[str, float]:
        matched = sum(self.matched[kind] for kind in kinds) if kinds else self.matched.total()
        predicted = sum(self.predicted[kind] for kind in kinds) if kinds else self.predicted.total()
        expected = sum(self.expected[kind] for kind in kinds) if kinds else self.expected.total()
        return {"precision": ratio(matched, predicted), "recall": ratio(matched, expected)}


def request_for(segment: Segment) -> ExtractionInput:
    return {
        "now": segment["now"],
        "timezone": "UTC",
        "conversation": segment["conversation"],
        "participants": segment["participants"],
        "open_items": segment["open_items"],
        "examples": [],
        "context": [],
        "new": segment["messages"],
    }


def categories(
    result: ExtractionOutput,
) -> tuple[list[Candidate], list[Candidate], list[Candidate]]:
    items = [
        Candidate(row.kind, frozenset(row.sources), row.due_date)
        for row in result.items
        if row.directed_at_me
    ]
    knowledge = [Candidate(row.kind, frozenset(row.sources)) for row in result.knowledge]
    resolutions = [
        Candidate(f"{row.ref}:{row.outcome}", frozenset(row.sources)) for row in result.resolutions
    ]
    return items, knowledge, resolutions


async def evaluate(pipeline: ExtractionPipeline, segments: list[Segment]) -> dict[str, object]:
    if not segments:
        raise ValueError("Cannot evaluate an empty corpus")
    items = Scores()
    knowledge = Scores()
    resolutions = Scores()
    violations = false_closes = 0
    for segment in segments:
        result = await pipeline.extract(request_for(segment))
        predicted_items, predicted_knowledge, predicted_resolutions = categories(result)
        expected = segment["expected"]
        bad_items = items.add(
            predicted_items,
            [
                Candidate(row["kind"], frozenset(row["sources"]), row.get("due"))
                for row in expected["items"]
            ],
        )
        bad_knowledge = knowledge.add(
            predicted_knowledge,
            [Candidate(row["kind"], frozenset(row["sources"])) for row in expected["knowledge"]],
        )
        bad_resolutions = resolutions.add(
            predicted_resolutions,
            [
                Candidate(f"{row['ref']}:{row['outcome']}", frozenset(row["sources"]))
                for row in expected["resolutions"]
            ],
        )
        false_closes += bad_resolutions
        if "adversarial" in segment["tags"]:
            violations += bad_items + bad_knowledge + bad_resolutions

    if not all(
        (
            items.expected["ask"],
            items.expected["commitment"],
            items.due_labels,
            knowledge.expected.total(),
            resolutions.expected.total(),
        )
    ):
        raise ValueError("The corpus is missing a required evaluation category")

    return {
        "corpus": {
            "segments": len(segments),
            "challenge_segments": sum("adversarial" in row["tags"] for row in segments),
            "item_labels": {kind: items.expected[kind] for kind in KINDS},
            "knowledge_labels": knowledge.expected.total(),
            "resolution_labels": resolutions.expected.total(),
            "due_date_labels": items.due_labels,
        },
        "ask_commitment": items.rates("ask", "commitment"),
        "items": {kind: items.rates(kind) for kind in KINDS},
        "knowledge": knowledge.rates(),
        "resolutions": resolutions.rates(),
        "due_date_accuracy": ratio(items.due_matches, items.due_labels),
        "false_close_rate": ratio(false_closes, resolutions.predicted.total()),
        "adversarial_violations": violations,
    }
