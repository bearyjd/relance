"""Decide whether validated extraction evidence can resolve an open item."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from relance.extraction.output import Resolution
from relance.extraction.window import Window

from .items import Status

Decision = Literal["auto", "withdrawn", "maybe_done"]


@dataclass(frozen=True)
class Obligation:
    ref: int
    status: Status
    kind: str
    counterparty: UUID | None


def decide(window: Window, proposal: Resolution, item: Obligation) -> Decision | None:
    if item.status not in {"open", "snoozed"} or item.kind == "fyi":
        return None
    if window.references.get(proposal.ref) != item.ref or proposal.confidence < 0.4:
        return None
    if not window.sources.keys() >= set(proposal.sources):
        return None
    new_ids = {row["mid"] for row in window.request["new"]}
    evidence = new_ids.intersection(proposal.sources)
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

    if any(window.sources[source].author != actor for source in evidence):
        return None
    if proposal.confidence < 0.8:
        return "maybe_done"
    return "withdrawn" if proposal.outcome == "withdrawn" else "auto"
