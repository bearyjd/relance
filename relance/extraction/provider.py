"""Provider boundary for untrusted model output."""

from typing import Literal, NotRequired, Protocol, TypedDict

Message = TypedDict(
    "Message",
    {
        "mid": str,
        "from": str,
        "ts": str,
        "text": str,
        "quote": NotRequired[str],
        "mentions_me": NotRequired[bool],
    },
)


class Conversation(TypedDict):
    type: Literal["direct", "group"]
    knowledge: bool


class OpenItem(TypedDict):
    ref: int
    kind: str
    who: str
    summary: str


class ExtractionInput(TypedDict):
    now: str
    timezone: str
    conversation: Conversation
    participants: list[str]
    open_items: list[OpenItem]
    examples: list[dict[str, object]]
    context: list[Message]
    new: list[Message]
    crm_enabled: NotRequired[bool]


class LLMProvider(Protocol):
    async def extract(self, request: ExtractionInput) -> object:
        """Return candidate data for validation before it is used."""
