"""Choose the storage disposition for an already scoped CRM proposal."""

from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from .items import Status

Disposition = Literal["insert", "merge", "ignore"]


@dataclass(frozen=True)
class Proposal:
    conversation: UUID
    kind: str
    counterparty: UUID | None
    sources: frozenset[UUID] = field(repr=False)
    same_as_ref: int | None = None


@dataclass(frozen=True)
class Existing:
    conversation: UUID
    ref: int
    kind: str
    counterparty: UUID | None
    status: Status
    sources: frozenset[UUID] = field(repr=False)
    source_redacted: bool = False


@dataclass(frozen=True)
class Dedupe:
    disposition: Disposition
    ref: int | None = None


def choose(proposal: Proposal, items: list[Existing]) -> Dedupe:
    if not proposal.sources:
        raise ValueError("A CRM proposal requires a source")
    overlapping: list[tuple[int, int]] = []
    matching_ref = None
    blocked = []
    for item in items:
        if item.conversation != proposal.conversation or item.counterparty != proposal.counterparty:
            continue
        if item.kind != proposal.kind:
            continue
        explicit = item.ref == proposal.same_as_ref
        overlap = len(item.sources & proposal.sources)
        if item.status in {"done", "dismissed"} or item.source_redacted:
            if proposal.sources <= item.sources:
                blocked.append(item.ref)
            continue
        if explicit:
            matching_ref = item.ref
        if overlap:
            overlapping.append((-overlap, item.ref))

    if matching_ref is not None:
        if overlapping and all(ref != matching_ref for _, ref in overlapping):
            return Dedupe("ignore")
        return Dedupe("merge", matching_ref)
    if blocked:
        return Dedupe("ignore", min(blocked))
    if overlapping:
        strength, ref = min(overlapping)
        if sum(overlap == strength for overlap, _ in overlapping) > 1:
            return Dedupe("ignore")
        return Dedupe("merge", ref)
    return Dedupe("insert")
