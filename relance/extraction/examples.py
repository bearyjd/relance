"""Bounded correction records accepted by extraction providers."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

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
