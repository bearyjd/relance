"""Deterministic, offline stand-in for the extraction provider."""

from datetime import date, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from relance.knowledge.dispatch import Deferred, PendingResponse, SubmissionPermit

from .output import MAX_ITEMS, MAX_KNOWLEDGE, MAX_RESOLUTIONS
from .provider import ExtractionInput, Message, OpenItem


def item_for(
    message: Message, request: ExtractionInput, authors: dict[str, str], today: date
) -> dict[str, object] | None:
    text = message["text"].strip()
    sender = message["from"]
    own_message = sender == "me"
    lowered = text.casefold()
    if lowered.startswith(("could you ", "can you ")):
        kind = "waiting_on_them" if own_message else "ask"
    elif lowered.startswith("i'll ") and own_message:
        kind = "commitment"
    elif (
        lowered.startswith(("when ", "where ", "which ")) and text.endswith("?") and not own_message
    ):
        kind = "question"
    else:
        return None
    direct = request["conversation"]["type"] == "direct"
    quote_author = authors.get(message.get("quote", ""))
    directed = own_message or direct or message.get("mentions_me", False) or quote_author == "me"
    who = sender
    if own_message:
        who = (
            next((party for party in request["participants"] if party != "me"), "")
            if direct
            else (quote_author or "")
        )
        if not who or who == "me":
            return None
    due = None
    due_hint = None
    if lowered.rstrip("?.!").endswith(" by tomorrow"):
        due = (today + timedelta(days=1)).isoformat()
        due_hint = "tomorrow"
    elif lowered.rstrip("?.!").endswith(" tonight"):
        due = today.isoformat()
        due_hint = "tonight"
    return {
        "kind": kind,
        "who": who,
        "summary": text[:160],
        "sources": [message["mid"]],
        "confidence": 0.95,
        "directed_at_me": directed,
        "due_date": due,
        "due_hint": due_hint,
        "same_as": None,
    }


def resolution_for(message: Message, item: OpenItem) -> dict[str, object] | None:
    text = message["text"].strip().rstrip(".").casefold()
    subject = item["summary"].strip().casefold()
    if item["kind"] == "waiting_on_them" and message["from"] == item["who"]:
        if (
            subject.startswith("could you send ")
            and text == f"i sent {subject.removeprefix('could you send ').rstrip('?')}"
        ):
            return {
                "ref": item["ref"],
                "outcome": "done",
                "sources": [message["mid"]],
                "confidence": 0.95,
            }
    return None


class FakeLLM:
    """Only interprets a small set of ordinary phrases and has no external side effects."""

    async def submit(self, request: ExtractionInput, permit: SubmissionPermit) -> PendingResponse:
        permit.send(lambda: None)
        return Deferred(partial(self.extract, request))

    async def draft(self, kind: str, texts: list[str]) -> object:
        """Suggest the owner's next message about the newest of these messages."""
        text = texts[-1].strip()
        if kind == "waiting_on_them":
            return f"Just following up on this: {text}"
        if kind == "commitment":
            return f"I have not forgotten this: {text}"
        if text.casefold().startswith(("could you ", "can you ")):
            return f"Yes, I can {text.split(None, 2)[2].rstrip('?.! ')}."
        return "Thanks, let me check and get back to you."

    async def suggest(self, facts: dict[str, object]) -> object:
        """A message that shows which situation it was asked about."""
        return {
            "reply_owed": "Sorry for the slow reply. I will get back to you properly soon.",
            "check_in": "It has been a while. How are you doing?",
            "follow_up": "I was thinking of our chat. How are things?",
        }[str(facts["situation"])]

    async def extract(self, request: ExtractionInput) -> object:
        now = datetime.fromisoformat(request["now"])
        if now.utcoffset() is None:
            raise ValueError("Extraction time must include a UTC offset")
        today = now.astimezone(ZoneInfo(request["timezone"])).date()
        context_and_new = request["context"] + request["new"]
        ids = {message["mid"] for message in context_and_new}
        if len(ids) != len(context_and_new):
            raise ValueError("Extraction message identifiers must be unique")
        authors = {message["mid"]: message["from"] for message in request["context"]}
        items: list[dict[str, object]] = []
        knowledge: list[dict[str, object]] = []
        resolutions: dict[int, dict[str, object]] = {}
        for message in request["new"]:
            item = item_for(message, request, authors, today)
            authors[message["mid"]] = message["from"]
            if item is not None:
                items.append(item)
            text = message["text"].strip()
            if request["conversation"]["knowledge"]:
                lowered = text.casefold()
                kind = None
                if lowered.startswith("we decided to "):
                    kind = "decision"
                elif lowered.startswith("for future reference, "):
                    kind = "reference"
                if kind is not None:
                    knowledge.append(
                        {
                            "kind": kind,
                            "subject": "Conversation",
                            "text": text[:500],
                            "sources": [message["mid"]],
                            "confidence": 0.95,
                        }
                    )
            for open_item in request["open_items"]:
                if open_item["ref"] not in resolutions:
                    resolution = resolution_for(message, open_item)
                    if resolution is not None:
                        resolutions[open_item["ref"]] = resolution
        return {
            "items": items[:MAX_ITEMS],
            "knowledge": knowledge[:MAX_KNOWLEDGE],
            "resolutions": list(resolutions.values())[:MAX_RESOLUTIONS],
        }
