"""Request-scoped redaction before sending extraction data to an external provider."""

import re
import secrets
from collections.abc import Mapping
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from .examples import MAX_EXAMPLES, CorrectionExample
from .provider import ExtractionInput, Message, OpenItem

# Match URLs before email and account numbers so one placeholder covers a whole URL.
# Numeric runs are intentionally broad to cover formatted phones and card numbers.
DATE = r"\d{4}-\d{2}-\d{2}"
SENSITIVE = re.compile(
    r"(?:[a-z][a-z0-9+.-]{0,23}://|www\.)[^\s<>\"']+"
    r"|(?<![\w.!#$%&'*+/=?^`{|}~-])[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)+"
    r"|(?<!\w)[\w-]+(?:\.[\w-]+)*\.[a-z]{2,63}/[^\s<>\"']*"
    r"|(?<!\w)[a-z]{2}\d{2}(?:[a-z0-9]{11,30}|(?:[ \u00a0\u202f][a-z0-9]{4}){2,7}"
    r"(?:[ \u00a0\u202f][a-z0-9]{1,3})?)(?!\w)"
    rf"|(?<!\w)(?P<date>{DATE})(?!\w)"
    rf"|(?<!\w)[+(]?\d(?:[ .()\u00a0\u202f\u2010-\u2015-]*(?!{DATE}(?!\d))\d){{6,}}(?!\w)",
    re.IGNORECASE,
)
PARTICIPANT = re.compile(r"(?:me|p[1-9][0-9]{0,3})")
MESSAGE_ID = re.compile(r"m[1-9][0-9]{0,5}")
ITEM_KINDS = frozenset({"ask", "commitment", "question", "waiting_on_them", "fyi"})
DISPLAY_FIELDS = frozenset({"summary", "due_hint", "subject", "text"})


def alias(value: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError("Cloud extraction requires request-local aliases")
    return value


def timestamp(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("Invalid extraction timestamp") from None
    if parsed.utcoffset() is None:
        raise ValueError("Extraction timestamps require a UTC offset")
    return parsed.isoformat()


class Redactions:
    """Restore placeholders in validated human-readable fields of a single result."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = dict(values)
        self._pattern = re.compile("|".join(map(re.escape, values))) if values else None

    def restore_text(self, field: str, value: str) -> str:
        if field not in DISPLAY_FIELDS:
            raise ValueError("Redactions can only be restored in extraction display fields")
        if self._pattern is None:
            return value
        return self._pattern.sub(lambda match: self._values[match[0]], value)


def redact(request: ExtractionInput) -> tuple[ExtractionInput, Redactions]:
    """Copy the request with detectable identifiers replaced. Keep the map local."""
    if len(request["examples"]) > MAX_EXAMPLES:
        raise ValueError("Cloud extraction has too many correction examples")
    try:
        examples = [CorrectionExample.model_validate(row) for row in request["examples"]]
    except ValidationError:
        raise ValueError("Cloud extraction examples require a redaction schema") from None
    try:
        timezone = ZoneInfo(request["timezone"]).key
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise ValueError("Invalid extraction timezone") from None
    if timezone is None:
        raise ValueError("Invalid extraction timezone")
    conversation = request["conversation"]
    if (
        conversation["type"] not in ("direct", "group")
        or type(conversation["knowledge"]) is not bool
    ):
        raise ValueError("Invalid extraction conversation")
    prefix = f"[[relance-{secrets.token_hex(16)}-"
    tokens: dict[str, str] = {}

    def replace(match: re.Match[str]) -> str:
        original = match[0]
        if match["date"] is not None:
            return original
        if original not in tokens:
            tokens[original] = f"{prefix}{len(tokens)}]]"
        return tokens[original]

    def message(row: Message) -> Message:
        result: Message = {
            "mid": alias(row["mid"], MESSAGE_ID),
            "from": alias(row["from"], PARTICIPANT),
            "ts": timestamp(row["ts"]),
            "text": SENSITIVE.sub(replace, row["text"]),
        }
        if "quote" in row:
            result["quote"] = alias(row["quote"], MESSAGE_ID)
        if "mentions_me" in row:
            if type(row["mentions_me"]) is not bool:
                raise ValueError("Invalid extraction mention flag")
            result["mentions_me"] = row["mentions_me"]
        return result

    def open_item(item: OpenItem) -> OpenItem:
        reference = item["ref"]
        if (
            type(reference) is not int
            or not 1 <= reference <= 100_000
            or item["kind"] not in ITEM_KINDS
        ):
            raise ValueError("Invalid open item reference or kind")
        return {
            "ref": reference,
            "kind": item["kind"],
            "who": alias(item["who"], PARTICIPANT),
            "summary": SENSITIVE.sub(replace, item["summary"]),
        }

    def example_replacement(match: re.Match[str]) -> str:
        return match[0] if match["date"] is not None else "[redacted example value]"

    result: ExtractionInput = {
        "now": timestamp(request["now"]),
        "timezone": timezone,
        "conversation": {"type": conversation["type"], "knowledge": conversation["knowledge"]},
        "participants": [alias(value, PARTICIPANT) for value in request["participants"]],
        "open_items": [open_item(item) for item in request["open_items"]],
        "examples": [
            {
                "action": example.action,
                "excerpt": SENSITIVE.sub(example_replacement, example.excerpt),
                "previous": SENSITIVE.sub(example_replacement, example.previous),
                "corrected": SENSITIVE.sub(example_replacement, example.corrected),
            }
            for example in examples
        ],
        "context": [message(row) for row in request["context"]],
        "new": [message(row) for row in request["new"]],
    }
    return result, Redactions({token: value for value, token in tokens.items()})
