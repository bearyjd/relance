"""Structure and display fields for extraction results from external providers."""

from datetime import date
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from .provider import ExtractionInput
from .redaction import Redactions

MAX_ITEMS = 10
MAX_KNOWLEDGE = 10
MAX_RESOLUTIONS = 20


class InvalidProviderOutput(ValueError):
    """The provider response failed a protocol or output validation check."""


class InvalidProviderProtocol(InvalidProviderOutput):
    """A session failed an event or capability check and cannot be retried."""


def storable(value: object) -> object:
    """Drop NUL and unpaired surrogates, which a message can contain and Postgres cannot store."""
    if not isinstance(value, str):
        return value
    return value.replace("\0", "").encode("utf-8", "ignore").decode("utf-8")


# Rejecting these would fail every retry of a batch whose sender included one.
Display = Annotated[str, BeforeValidator(storable)]


def representable(value: float) -> float:
    """Treat a vanishing confidence as zero, because a Postgres real column cannot hold it."""
    return value if value >= 1e-6 else 0.0


class StrictOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CitedOutput(StrictOutput):
    sources: Annotated[list[str], Field(min_length=1)]
    confidence: Annotated[float, Field(ge=0, le=1), AfterValidator(representable)]

    @field_validator("sources")
    @classmethod
    def unique_sources(cls, sources: list[str]) -> list[str]:
        if len(set(sources)) != len(sources):
            raise ValueError("Duplicate extraction source")
        return sources


class Item(CitedOutput):
    kind: Literal["ask", "commitment", "question", "waiting_on_them", "fyi"]
    who: str
    summary: Annotated[Display, Field(max_length=160)]
    directed_at_me: bool
    due_date: str | None
    due_hint: Annotated[Display, Field(max_length=60)] | None
    same_as: int | None

    @field_validator("due_date")
    @classmethod
    def iso_date(cls, value: str | None) -> str | None:
        if value is not None and date.fromisoformat(value).isoformat() != value:
            raise ValueError("Expected a calendar date in YYYY-MM-DD format")
        return value


class Knowledge(CitedOutput):
    kind: Literal["person_fact", "decision", "recommendation", "link", "reference"]
    subject: Annotated[Display, Field(max_length=80)]
    text: Annotated[Display, Field(max_length=500)]


class Resolution(CitedOutput):
    ref: int
    outcome: Literal["done", "withdrawn"]


class ExtractionOutput(StrictOutput):
    items: Annotated[list[Item], Field(max_length=MAX_ITEMS)]
    knowledge: Annotated[list[Knowledge], Field(max_length=MAX_KNOWLEDGE)]
    resolutions: Annotated[list[Resolution], Field(max_length=MAX_RESOLUTIONS)]

    @property
    def at_limit(self) -> bool:
        """Whether a list is full, so the provider may have left something out."""
        return (
            len(self.items) >= MAX_ITEMS
            or len(self.knowledge) >= MAX_KNOWLEDGE
            or len(self.resolutions) >= MAX_RESOLUTIONS
        )


class OutputSections(StrictOutput):
    items: object
    knowledge: object
    resolutions: object


def validate_output(
    value: object, request: ExtractionInput, *, crm_enabled: bool = True
) -> ExtractionOutput:
    try:
        sections = OutputSections.model_validate(value)
        result = ExtractionOutput.model_validate(
            {
                "items": sections.items if crm_enabled else [],
                "resolutions": sections.resolutions if crm_enabled else [],
                "knowledge": sections.knowledge if request["conversation"]["knowledge"] else [],
            }
        )
    except ValidationError:
        raise InvalidProviderOutput(
            "Invalid extraction output structure or display length"
        ) from None

    new = {row["mid"] for row in request["new"]}
    messages = new | {row["mid"] for row in request["context"]}
    open_refs = {item["ref"] for item in request["open_items"]}
    for entry in (*result.items, *result.knowledge, *result.resolutions):
        if not messages.issuperset(entry.sources) or not new.intersection(entry.sources):
            raise InvalidProviderOutput("An extraction result must cite new and in-window sources")
    if any(
        item.who not in request["participants"]
        or (item.same_as is not None and item.same_as not in open_refs)
        for item in result.items
    ) or any(row.ref not in open_refs for row in result.resolutions):
        raise InvalidProviderOutput("An extraction reference was not supplied")
    return result


def restore_output(
    value: object, request: ExtractionInput, redactions: Redactions, *, crm_enabled: bool = True
) -> dict[str, object]:
    """Restore only checked display fields and validate the resulting lengths."""
    result = validate_output(value, request, crm_enabled=crm_enabled)
    try:
        for item in result.items:
            item.summary = redactions.restore_text("summary", item.summary)
            if item.due_hint is not None:
                item.due_hint = redactions.restore_text("due_hint", item.due_hint)
        for note in result.knowledge:
            note.subject = redactions.restore_text("subject", note.subject)
            note.text = redactions.restore_text("text", note.text)
        return ExtractionOutput.model_validate(result.model_dump()).model_dump()
    except ValidationError:
        raise InvalidProviderOutput(
            "Invalid extraction output structure or display length"
        ) from None
