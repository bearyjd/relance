"""Bounded correction records accepted by extraction providers."""

from dataclasses import dataclass, field
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from relance.ingest.versions import SourceRevision

MAX_EXAMPLES = 6
MAX_EXAMPLE_INPUT = 600
MAX_EXAMPLE_ANSWER = 160
Feedback = Literal["done", "not_a_task", "wrong", "edit"]


class CorrectionExample(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Feedback
    excerpt: Annotated[str, Field(min_length=1, max_length=MAX_EXAMPLE_INPUT)]
    previous: Annotated[str, Field(max_length=MAX_EXAMPLE_ANSWER)]
    corrected: Annotated[str, Field(min_length=1, max_length=MAX_EXAMPLE_ANSWER)]


@dataclass(frozen=True)
class ScopedExample:
    """An example with its conversation and every message behind it, so erasures reach its uses."""

    conversation_id: UUID
    example: CorrectionExample = field(repr=False)
    sources: tuple[SourceRevision, ...] = field(repr=False)
    # Those whose text had already expired. The example does not quote them.
    expired: frozenset[UUID] = field(default=frozenset(), repr=False)
