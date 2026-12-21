"""Decide whether validated extraction evidence can resolve an open item."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from relance.extraction.output import Resolution

from .items import Status

Decision = Literal["auto", "withdrawn", "maybe_done"]


@dataclass(frozen=True)
class Obligation:
    conversation_id: UUID
    ref: int
    status: Status
    kind: str
    counterparty: UUID | None


@dataclass(frozen=True)
class ResolutionEvidence:
    conversation_id: UUID
    authors: Mapping[str, UUID | None] = field(repr=False)
    new_sources: frozenset[str] = field(repr=False)
    references: Mapping[int, int] = field(repr=False)


def decide(window: ResolutionEvidence, proposal: Resolution, item: Obligation) -> Decision | None:
    if (
        item.conversation_id != window.conversation_id
        or item.status not in {"open", "snoozed"}
        or item.kind not in {"ask", "question", "commitment", "waiting_on_them"}
    ):
        return None
    if window.references.get(proposal.ref) != item.ref or proposal.confidence < 0.4:
        return None
    if not window.authors.keys() >= set(proposal.sources):
        return None
    evidence = window.new_sources.intersection(proposal.sources)
    if not evidence:
        return None

    if proposal.outcome == "withdrawn":
        if item.kind == "waiting_on_them":
            actor = None  # The owner made the request.
        elif item.kind in {"ask", "question"} and item.counterparty is not None:
            actor = item.counterparty
        else:
            # A standalone commitment has no recorded requester.
            return None
    elif item.kind == "waiting_on_them":
        if item.counterparty is None:
            return None
        actor = item.counterparty
    else:
        actor = None  # The owner owes asks, questions, and commitments.

    if any(window.authors[source] != actor for source in evidence):
        return None
    if proposal.confidence < 0.8:
        return "maybe_done"
    return "withdrawn" if proposal.outcome == "withdrawn" else "auto"
